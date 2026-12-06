-- Project Heatwave: ClickHouse Silver Views & Result Tables
-- Fixes applied in post-hackathon refactor:
--   1. Use JSONExtract(..., 'Nullable(Float64)') everywhere instead of JSONExtractFloat()
--      so missing JSON values stay NULL instead of turning into 0.0 (which halved demand
--      averages when :15 and :45 rows of eco2mix-national-cons-def were null).
--   2. Deduplicate real-time eco2mix snapshots using argMax(..., ingested_at).
--   3. Keep consolidated eco2mix demand, real-time eco2mix demand, and Energy-Charts Load
--      in SEPARATE columns so series with different level definitions are never mixed.
--   4. Rename wind_speed_10m output column from wind_ms to wind_kmh (Open-Meteo unit is km/h).
--   5. Always tag open_meteo_previous_runs non-forecast fields clearly as near-observations
--      so callers never leak them past as_of_utc.

-- 1. Versioned Timestral probabilistic forecasts
CREATE TABLE IF NOT EXISTS timestral_forecasts (
    forecast_id String,
    created_at DateTime64(3, 'UTC'),
    model_size LowCardinality(String),
    plant_key LowCardinality(String),
    target_name LowCardinality(String),
    series_key String,
    origin_at DateTime64(3, 'UTC'),
    horizon_h UInt16,
    target_at DateTime64(3, 'UTC'),
    q10 Float64,
    q25 Float64,
    q50 Float64,
    q75 Float64,
    q90 Float64,
    actual_value Nullable(Float64),
    latency_ms Float32
)
ENGINE = ReplacingMergeTree(created_at)
ORDER BY (plant_key, target_name, model_size, origin_at, horizon_h, forecast_id);

-- 2. Multi-agent prescriptions, Critic checks, HITL approvals & Langfuse traces
CREATE TABLE IF NOT EXISTS agent_decisions (
    decision_id String,
    created_at DateTime64(3, 'UTC'),
    langfuse_trace_id String,
    plant_key LowCardinality(String),
    scenario_at DateTime64(3, 'UTC'),
    model_size LowCardinality(String),
    mode LowCardinality(String), -- NOMINAL | WATCH | ALERT | CRITICAL | RAMP_UP | UNDER_DEROGATION
    recommended_power_pct Float32,
    lead_hours UInt16,
    is_day_ahead UInt8,
    max_t_down_q50_c Float32,
    max_t_down_q90_c Float32,
    asn_risk_pct UInt8,
    estimated_cost_eur Float64,
    intraday_penalty_eur Float64,
    orchestrator_plan String,
    critic_notes String,
    prescription_text String,
    hitl_status LowCardinality(String), -- PENDING | APPROVED | REJECTED | REVOKED | OVERRIDDEN
    hitl_operator_note String,
    total_latency_ms Float32,
    estimated_llm_cost_usd Float64
)
ENGINE = ReplacingMergeTree(created_at)
ORDER BY (plant_key, scenario_at, decision_id);

-- 3. Append-only HITL operator decision event log
CREATE TABLE IF NOT EXISTS hitl_decision_events (
    event_id String,
    recorded_at DateTime64(3, 'UTC'),
    request_id String,
    run_id String,
    as_of_utc DateTime64(3, 'UTC'),
    plant_key LowCardinality(String),
    decision LowCardinality(String), -- approved | rejected | revoked
    operator String,
    note String,
    langfuse_trace_id String,
    from_utc Nullable(DateTime64(3, 'UTC')),
    until_utc Nullable(DateTime64(3, 'UTC')),
    recoverable_mw_peak Float32
)
ENGINE = MergeTree
ORDER BY (request_id, recorded_at, event_id);

-- 4. Silver View: River Temperature (hourly, Hub'Eau)
CREATE OR REPLACE VIEW v_river_temperature AS
SELECT
    series_key AS station_id,
    observed_at,
    argMax(JSONExtractString(payload, 'libelle_station'), ingested_at) AS station_name,
    argMax(JSONExtractString(payload, 'libelle_cours_eau'), ingested_at) AS river_name,
    argMax(JSONExtract(payload, 'resultat', 'Nullable(Float64)'), ingested_at) AS water_temp_c
FROM source_records FINAL
WHERE source = 'hubeau_river_temperature'
  AND observed_at IS NOT NULL
GROUP BY station_id, observed_at
HAVING water_temp_c IS NOT NULL AND water_temp_c BETWEEN 0.0 AND 45.0;

-- 5. Silver View: River Flow Q in m3/s (Hub'Eau daily obs_elab & live 5-min observations_tr)
CREATE OR REPLACE VIEW v_river_flow AS
SELECT
    series_key AS station_id,
    observed_at,
    source,
    argMax(
        if(
            source = 'hubeau_river_flow',
            JSONExtract(payload, 'resultat_obs_elab', 'Nullable(Float64)') / 1000.0,
            JSONExtract(payload, 'resultat_obs', 'Nullable(Float64)') / 1000.0
        ),
        ingested_at
    ) AS flow_m3s
FROM source_records FINAL
WHERE source IN ('hubeau_river_flow', 'hubeau_river_flow_live')
  AND observed_at IS NOT NULL
GROUP BY station_id, observed_at, source
HAVING flow_m3s IS NOT NULL AND flow_m3s > 0.0;

-- 6. Silver View: Weather (Open-Meteo Previous Runs / Single Runs Archive / Live)
-- IMPORTANT: For open_meteo_previous_runs, only air_temp_fcst_d1_c is a day-ahead forecast.
-- All plain fields (air_temp_c, solar_wm2, rain_mm, wind_kmh) are near-observations and MUST
-- NOT be used past as_of_utc. For causal multi-day forecasts, filter source='open_meteo_archived'
-- AND issued_at <= as_of_utc - INTERVAL 6 HOUR.
CREATE OR REPLACE VIEW v_weather_hourly AS
SELECT
    series_key AS location_key,
    source,
    observed_at,
    issued_at,
    argMax(JSONExtract(payload, 'temperature_2m', 'Nullable(Float64)'), ingested_at) AS air_temp_c,
    argMax(JSONExtract(payload, 'temperature_2m_previous_day1', 'Nullable(Float64)'), ingested_at) AS air_temp_fcst_d1_c,
    argMax(JSONExtract(payload, 'shortwave_radiation', 'Nullable(Float64)'), ingested_at) AS solar_wm2,
    argMax(JSONExtract(payload, 'precipitation', 'Nullable(Float64)'), ingested_at) AS rain_mm,
    argMax(JSONExtract(payload, 'relative_humidity_2m', 'Nullable(Float64)'), ingested_at) AS rel_humidity_pct,
    argMax(JSONExtract(payload, 'wind_speed_10m', 'Nullable(Float64)'), ingested_at) AS wind_kmh
FROM source_records FINAL
WHERE source IN ('open_meteo_previous_runs', 'open_meteo_archived', 'open_meteo_live')
  AND observed_at IS NOT NULL
GROUP BY location_key, source, observed_at, issued_at;

-- 7. Silver View: National Electricity Demand, Generation & EPEX SPOT Prices
-- Keeps eco2mix consolidated demand, eco2mix real-time demand, and Energy-Charts Load distinct
-- (cons-def averages ~1.9% / ~900 MW above Energy-Charts Load).
CREATE OR REPLACE VIEW v_grid_hourly AS
WITH dedup AS (
    SELECT
        source,
        observed_at,
        argMax(JSONExtract(payload, 'consommation', 'Nullable(Float64)'), ingested_at) AS conso,
        argMax(JSONExtract(payload, 'prevision_j1', 'Nullable(Float64)'), ingested_at) AS prev_j1,
        argMax(JSONExtract(payload, 'nucleaire', 'Nullable(Float64)'), ingested_at) AS nuc,
        argMax(JSONExtract(payload, 'solaire', 'Nullable(Float64)'), ingested_at) AS sol,
        argMax(JSONExtract(payload, 'eolien', 'Nullable(Float64)'), ingested_at) AS wind,
        argMax(JSONExtract(payload, 'Load', 'Nullable(Float64)'), ingested_at) AS ec_load,
        argMax(JSONExtract(payload, 'Nuclear', 'Nullable(Float64)'), ingested_at) AS ec_nuc,
        argMax(JSONExtract(payload, 'price', 'Nullable(Float64)'), ingested_at) AS ec_price
    FROM source_records FINAL
    WHERE source IN (
        'eco2mix-national-cons-def',
        'eco2mix-national-tr',
        'energy_charts_public_power',
        'energy_charts_price'
    )
      AND observed_at IS NOT NULL
    GROUP BY source, observed_at
)
SELECT
    toStartOfHour(observed_at) AS hour_utc,
    avgIf(ec_load, source = 'energy_charts_public_power' AND ec_load IS NOT NULL AND ec_load > 1000) AS load_mw,
    avgIf(conso, source = 'eco2mix-national-cons-def' AND conso IS NOT NULL AND conso > 1000) AS demand_cons_def_mw,
    avgIf(conso, source = 'eco2mix-national-tr' AND conso IS NOT NULL AND conso > 1000) AS demand_tr_mw,
    avgIf(prev_j1, source IN ('eco2mix-national-cons-def', 'eco2mix-national-tr') AND prev_j1 IS NOT NULL AND prev_j1 > 1000) AS rte_prevision_j1_mw,
    coalesce(
        avgIf(nuc, source = 'eco2mix-national-cons-def' AND nuc IS NOT NULL AND nuc >= 0),
        avgIf(nuc, source = 'eco2mix-national-tr' AND nuc IS NOT NULL AND nuc >= 0),
        avgIf(ec_nuc, source = 'energy_charts_public_power' AND ec_nuc IS NOT NULL AND ec_nuc >= 0)
    ) AS nuclear_mw,
    coalesce(
        avgIf(sol, source = 'eco2mix-national-cons-def' AND sol IS NOT NULL AND sol >= 0),
        avgIf(sol, source = 'eco2mix-national-tr' AND sol IS NOT NULL AND sol >= 0)
    ) AS solar_mw,
    coalesce(
        avgIf(wind, source = 'eco2mix-national-cons-def' AND wind IS NOT NULL AND wind >= 0),
        avgIf(wind, source = 'eco2mix-national-tr' AND wind IS NOT NULL AND wind >= 0)
    ) AS wind_mw,
    avgIf(ec_price, source = 'energy_charts_price' AND ec_price IS NOT NULL) AS epex_spot_eur_mwh
FROM dedup
GROUP BY hour_utc;

-- 8. Silver View: Regional Electricity Balance (éCO2mix)
CREATE OR REPLACE VIEW v_regional_grid_hourly AS
WITH dedup AS (
    SELECT
        source,
        series_key AS region_code,
        observed_at,
        argMax(JSONExtract(payload, 'consommation', 'Nullable(Float64)'), ingested_at) AS conso,
        argMax(JSONExtract(payload, 'nucleaire', 'Nullable(Float64)'), ingested_at) AS nuc,
        argMax(JSONExtract(payload, 'hydraulique', 'Nullable(Float64)'), ingested_at) AS hydro,
        argMax(JSONExtract(payload, 'solaire', 'Nullable(Float64)'), ingested_at) AS sol,
        argMax(JSONExtract(payload, 'eolien', 'Nullable(Float64)'), ingested_at) AS wind,
        argMax(JSONExtract(payload, 'thermique', 'Nullable(Float64)'), ingested_at) AS therm,
        argMax(JSONExtract(payload, 'bioenergies', 'Nullable(Float64)'), ingested_at) AS bio
    FROM source_records FINAL
    WHERE source IN ('eco2mix-regional-cons-def', 'eco2mix-regional-tr')
      AND observed_at IS NOT NULL
    GROUP BY source, region_code, observed_at
)
SELECT
    region_code,
    toStartOfHour(observed_at) AS hour_utc,
    coalesce(
        avgIf(conso, source = 'eco2mix-regional-cons-def' AND conso IS NOT NULL),
        avgIf(conso, source = 'eco2mix-regional-tr' AND conso IS NOT NULL)
    ) AS demand_mw,
    coalesce(
        avgIf(nuc, source = 'eco2mix-regional-cons-def' AND nuc IS NOT NULL),
        avgIf(nuc, source = 'eco2mix-regional-tr' AND nuc IS NOT NULL)
    ) AS nuclear_mw,
    coalesce(
        avgIf(ifNull(nuc, 0) + ifNull(hydro, 0) + ifNull(sol, 0) + ifNull(wind, 0) + ifNull(therm, 0) + ifNull(bio, 0),
              source = 'eco2mix-regional-cons-def' AND conso IS NOT NULL),
        avgIf(ifNull(nuc, 0) + ifNull(hydro, 0) + ifNull(sol, 0) + ifNull(wind, 0) + ifNull(therm, 0) + ifNull(bio, 0),
              source = 'eco2mix-regional-tr' AND conso IS NOT NULL)
    ) AS production_mw
FROM dedup
GROUP BY region_code, hour_utc;

-- 9. Silver View: EDF Official Thermal Limits (all 51 ASN/EDF rules)
CREATE OR REPLACE VIEW v_edf_thermal_limits AS
SELECT
    JSONExtractString(payload, 'centrale') AS plant_name,
    JSONExtractString(payload, 'tranche') AS unit_scope,
    JSONExtractString(payload, 'fleuve_riviere') AS river_name,
    JSONExtractString(payload, 'periode_de_lannee') AS period,
    JSONExtractString(payload, 'debut_de_periode') AS period_start,
    JSONExtractString(payload, 'fin_de_periode') AS period_end,
    JSONExtractString(payload, 'conditions_particulieres') AS special_conditions,
    JSONExtractString(payload, 't_amont_c_temperature_du_fleuve_mesuree_a_la_station_amont') AS upstream_temp_condition_c,
    JSONExtractString(payload, 't_amont_moy_ou_max_temperature_moyenne_ou_maximum') AS upstream_temp_stat,
    JSONExtractString(payload, 'q_fleuve_m3s_debit_moyen_journalier_mesure_du_fleuve') AS flow_condition_m3s,
    JSONExtractString(payload, 't_aval_c_temperature_du_fleuve_mesuree_a_la_station_aval') AS max_t_down_rule,
    JSONExtractString(payload, 't_aval_moy_ou_max_temperature_moyenne_ou_maximum') AS max_t_down_stat,
    JSONExtractString(payload, 't_rejet_c_temperature_du_rejet_mesuree_a_la_station_rejets') AS max_t_discharge_rule,
    JSONExtractString(payload, 't_rejet_moy_ou_max_temperature_moyenne_ou_maximum') AS max_t_discharge_stat,
    JSONExtractString(payload, 'difference_de_temperature_autorisee_c_echauffement_journalier_du_fleuve_autorise') AS max_delta_t_rule,
    JSONExtractString(payload, 'difference_t_moy_ou_max_temperature_moyenne_ou_maximum') AS max_delta_t_stat
FROM source_records FINAL
WHERE source = 'edf_thermal_limits';

-- 10. Silver View: EDF Nuclear Fleet Unit Catalog (57 units)
CREATE OR REPLACE VIEW v_edf_nuclear_fleet AS
SELECT
    JSONExtractString(payload, 'centrale') AS plant_name,
    JSONExtractString(payload, 'tranche') AS unit_name,
    JSONExtractString(payload, 'sous_filiere') AS reactor_type,
    JSONExtract(payload, 'puissance_installee', 'Nullable(Float64)') AS installed_mw,
    JSONExtract(payload, 'puissance_minimum_de_conception', 'Nullable(Float64)') AS min_design_mw,
    JSONExtract(payload, '_reserves_secondaires-par-tranche.reserve_secondaire_maximale', 'Nullable(Float64)') AS max_secondary_reserve_mw,
    JSONExtractString(payload, '_geopoint') AS geopoint
FROM source_records FINAL
WHERE source = 'edf_nuclear_fleet';

-- 11. Silver View: Causal EDF REMIT Nuclear Outage Notices (filter issued_at <= as_of_utc!)
CREATE OR REPLACE VIEW v_edf_nuclear_notices AS
SELECT
    series_key AS notice_id,
    JSONExtractString(payload, 'identifiant') AS remit_id,
    JSONExtractInt(payload, 'numero_de_version') AS version_num,
    JSONExtractString(payload, 'status') AS status,
    JSONExtractString(payload, 'type') AS notice_type,
    issued_at,
    observed_at AS start_at,
    parseDateTime64BestEffortOrNull(JSONExtractString(payload, 'date_de_fin'), 3, 'UTC') AS end_at,
    JSONExtractString(payload, 'nom') AS unit_name,
    JSONExtractString(payload, 'cause') AS cause,
    JSONExtract(payload, 'puissance_maximale_mw', 'Nullable(Float64)') AS max_mw,
    JSONExtract(payload, 'puissance_disponible_mw', 'Nullable(Float64)') AS available_mw,
    JSONExtractString(payload, 'information_complementaire') AS details
FROM source_records FINAL
WHERE source IN ('edf_remit_history', 'edf_remit_live')
  AND JSONExtractString(payload, 'filiere') = 'Nucléaire';

-- 12. SQL Backtest Metrics View
CREATE OR REPLACE VIEW v_backtest_summary AS
SELECT
    plant_key,
    target_name,
    model_size,
    count() AS n_points,
    round(avg(abs(actual_value - q50)), 3) AS mae,
    round(sqrt(avg(pow(actual_value - q50, 2))), 3) AS rmse,
    round(100.0 * avg(actual_value >= q10 AND actual_value <= q90), 1) AS coverage_q10_q90_pct,
    round(100.0 * avg(actual_value > q90), 1) AS exceed_q90_pct,
    round(avg(latency_ms), 1) AS avg_latency_ms
FROM timestral_forecasts FINAL
WHERE actual_value IS NOT NULL
GROUP BY plant_key, target_name, model_size;

-- Project Heatwave: ClickHouse Silver Views & Result Tables
-- Builds typed analytical views over the Bronze `source_records` table populated by
-- `scripts/ingest.py`, plus persistence tables for versioned Timestral forecasts
-- and Mistral Large 4 multi-agent prescriptions (with Langfuse trace links & HITL status).

-- 1. Versioned Timestral probabilistic forecasts (required: timestamp, model_size, quantiles)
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
    mode LowCardinality(String), -- NOMINAL | WARNING | CRITICAL | RAMP_UP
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
    hitl_status LowCardinality(String), -- PENDING | APPROVED | REJECTED | OVERRIDDEN
    hitl_operator_note String,
    total_latency_ms Float32,
    estimated_llm_cost_usd Float64
)
ENGINE = ReplacingMergeTree(created_at)
ORDER BY (plant_key, scenario_at, decision_id);

-- 3. Silver View: River Temperature (hourly, Hub'Eau)
CREATE OR REPLACE VIEW v_river_temperature AS
SELECT
    series_key AS station_id,
    observed_at,
    JSONExtractString(payload, 'libelle_station') AS station_name,
    JSONExtractString(payload, 'libelle_cours_eau') AS river_name,
    JSONExtractFloat(payload, 'resultat') AS water_temp_c
FROM source_records FINAL
WHERE source = 'hubeau_river_temperature'
  AND observed_at IS NOT NULL;

-- 4. Silver View: River Flow Q in m3/s (Hub'Eau daily obs_elab & live 5-min observations_tr)
CREATE OR REPLACE VIEW v_river_flow AS
SELECT
    series_key AS station_id,
    observed_at,
    source,
    if(
        source = 'hubeau_river_flow',
        JSONExtractFloat(payload, 'resultat_obs_elab') / 1000.0,
        JSONExtractFloat(payload, 'resultat_obs') / 1000.0
    ) AS flow_m3s
FROM source_records FINAL
WHERE source IN ('hubeau_river_flow', 'hubeau_river_flow_live')
  AND observed_at IS NOT NULL;

-- 5. Silver View: Causal Weather Forecasts (Open-Meteo Previous Runs / Single Runs / Live)
CREATE OR REPLACE VIEW v_weather_hourly AS
SELECT
    series_key AS location_key,
    source,
    observed_at,
    issued_at,
    JSONExtractFloat(payload, 'temperature_2m') AS air_temp_c,
    JSONExtractFloat(payload, 'temperature_2m_previous_day1') AS air_temp_fcst_d1_c,
    JSONExtractFloat(payload, 'shortwave_radiation') AS solar_wm2,
    JSONExtractFloat(payload, 'precipitation') AS rain_mm,
    JSONExtractFloat(payload, 'wind_speed_10m') AS wind_ms
FROM source_records FINAL
WHERE source IN ('open_meteo_previous_runs', 'open_meteo_archived', 'open_meteo_live')
  AND observed_at IS NOT NULL;

-- 6. Silver View: National Electricity Demand & EPEX SPOT Prices
CREATE OR REPLACE VIEW v_grid_hourly AS
SELECT
    toStartOfHour(observed_at) AS hour_utc,
    avgIf(JSONExtractFloat(payload, 'consommation'), source IN ('eco2mix-national-cons-def', 'eco2mix-national-tr')) AS demand_mw,
    avgIf(JSONExtractFloat(payload, 'nucleaire'), source IN ('eco2mix-national-cons-def', 'eco2mix-national-tr')) AS nuclear_mw,
    avgIf(JSONExtractFloat(payload, 'solaire'), source IN ('eco2mix-national-cons-def', 'eco2mix-national-tr')) AS solar_mw,
    avgIf(JSONExtractFloat(payload, 'eolien'), source IN ('eco2mix-national-cons-def', 'eco2mix-national-tr')) AS wind_mw,
    avgIf(JSONExtractFloat(payload, 'price'), source = 'energy_charts_price') AS epex_spot_eur_mwh
FROM source_records FINAL
WHERE source IN ('eco2mix-national-cons-def', 'eco2mix-national-tr', 'energy_charts_price')
  AND observed_at IS NOT NULL
GROUP BY hour_utc;

-- 7. Silver View: EDF Official Thermal Limits (all 51 ASN/EDF rules with seasonal, upstream & metric columns)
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

-- 7b. Silver View: EDF Nuclear Fleet Unit Catalog (57 units: P_inst, P_min, secondary reserve)
CREATE OR REPLACE VIEW v_edf_nuclear_fleet AS
SELECT
    JSONExtractString(payload, 'centrale') AS plant_name,
    JSONExtractString(payload, 'tranche') AS unit_name,
    JSONExtractString(payload, 'sous_filiere') AS reactor_type,
    JSONExtractFloat(payload, 'puissance_installee') AS installed_mw,
    JSONExtractFloat(payload, 'puissance_minimum_de_conception') AS min_design_mw,
    JSONExtractFloat(payload, '_reserves_secondaires-par-tranche.reserve_secondaire_maximale') AS max_secondary_reserve_mw,
    JSONExtractString(payload, '_geopoint') AS geopoint
FROM source_records FINAL
WHERE source = 'edf_nuclear_fleet';

-- 8. Silver View: Causal EDF REMIT Nuclear Outage Notices (filter by issued_at <= replay_time!)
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
    JSONExtractFloat(payload, 'puissance_maximale_mw') AS max_mw,
    JSONExtractFloat(payload, 'puissance_disponible_mw') AS available_mw,
    JSONExtractString(payload, 'information_complementaire') AS details
FROM source_records FINAL
WHERE source IN ('edf_remit_history', 'edf_remit_live')
  AND JSONExtractString(payload, 'filiere') = 'Nucléaire';

-- 8b. Latest-version Active EDF REMIT notices (for causal replay, filter issued_at <= as_of_utc BEFORE argMax)
CREATE OR REPLACE VIEW v_edf_nuclear_notices_active AS
SELECT
    remit_id,
    max(version_num) AS latest_version,
    argMax(status, (version_num, issued_at)) AS status,
    argMax(notice_type, (version_num, issued_at)) AS notice_type,
    argMax(issued_at, (version_num, issued_at)) AS issued_at,
    argMax(start_at, (version_num, issued_at)) AS start_at,
    argMax(end_at, (version_num, issued_at)) AS end_at,
    argMax(unit_name, (version_num, issued_at)) AS unit_name,
    argMax(cause, (version_num, issued_at)) AS cause,
    argMax(max_mw, (version_num, issued_at)) AS max_mw,
    argMax(available_mw, (version_num, issued_at)) AS available_mw,
    argMax(details, (version_num, issued_at)) AS details
FROM v_edf_nuclear_notices
GROUP BY remit_id
HAVING status = 'Active';

-- 9. SQL Backtest Metrics View (MAE, RMSE, [q10, q90] empirical coverage per plant/target/model)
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

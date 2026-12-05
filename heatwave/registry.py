"""Canonical Plant <-> ClickHouse Data Mapping Registry (Single Source of Truth).

Eliminates LLM SQL/column guessing by explicitly defining, for every French river-cooled
nuclear power plant (CNPE), which ClickHouse `source`, `series_key`, JSON payload field,
unit conversion, causal timestamp filter, and station fallback to use at any `as_of_utc`.

Used identically by:
  - Mistral Large 4 function-calling tools (`heatwave/tools.py`)
  - MCP Server (`heatwave/mcp_server.py`)
  - Control Room UI Server (`ui/server.py`)
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any


@dataclass(frozen=True)
class TempStationBinding:
    station_id: str
    label: str
    river: str
    kind: str  # "main_river" | "tributary_proxy"
    valid_from: str  # YYYY-MM-DD
    valid_to: str  # YYYY-MM-DD


@dataclass(frozen=True)
class PlantDataBinding:
    plant_key: str
    tier: int  # 1 = main-river calibrated physics, 2 = tributary proxy
    plant_name: str
    edf_centrale_pattern: str  # case-insensitive LIKE pattern for edf_thermal_limits & REMIT
    river: str
    cooling_type: str  # "closed_tower" | "open_circuit"
    weather_series_key: str  # source = 'open_meteo_previous_runs'
    flow_station_id: str  # source IN ('hubeau_river_flow', 'hubeau_river_flow_live')
    temp_stations: tuple[TempStationBinding, ...]  # ordered by priority
    physics_calibrated: bool


# Exact ClickHouse Bronze JSON extraction rules (prevents null-as-0 averaging & future leakage!)
CLICKHOUSE_FIELD_SPEC: dict[str, dict[str, Any]] = {
    "river_temperature": {
        "table": "source_records",
        "sources": ("hubeau_river_temperature",),
        "series_key_meaning": "Hub'Eau station_id (e.g. '05152000')",
        "value_expr": "JSONExtractFloat(payload, 'resultat')",
        "unit": "degC",
        "validity_filter": "JSONExtractFloat(payload, 'resultat') BETWEEN 5.0 AND 40.0",
        "causal_column": "observed_at",
    },
    "river_flow_daily": {
        "table": "source_records",
        "sources": ("hubeau_river_flow",),
        "series_key_meaning": "Hub'Eau hydrometry station_id (e.g. 'O614001001')",
        "value_expr": "JSONExtractFloat(payload, 'resultat_obs_elab') / 1000.0",
        "unit": "m3/s (raw L/s divided by 1000)",
        "validity_filter": "JSONExtractFloat(payload, 'resultat_obs_elab') > 1000.0",
        "causal_column": "observed_at",
    },
    "river_flow_live": {
        "table": "source_records",
        "sources": ("hubeau_river_flow_live",),
        "series_key_meaning": "Hub'Eau hydrometry station_id",
        "value_expr": "JSONExtractFloat(payload, 'resultat_obs') / 1000.0",
        "unit": "m3/s (raw L/s divided by 1000)",
        "validity_filter": "JSONExtractFloat(payload, 'resultat_obs') > 1000.0",
        "causal_column": "observed_at",
    },
    "weather_hourly": {
        "table": "source_records",
        "sources": ("open_meteo_previous_runs", "open_meteo_archived", "open_meteo_live"),
        "series_key_meaning": "Site weather key (e.g. 'edf_golfech')",
        "fields": {
            "air_temp_obs_c": "JSONExtractFloat(payload, 'temperature_2m')",
            "air_temp_fcst_d1_c": "JSONExtractFloat(payload, 'temperature_2m_previous_day1')",
            "solar_wm2": "JSONExtractFloat(payload, 'shortwave_radiation')",
            "precip_mm": "JSONExtractFloat(payload, 'precipitation')",
            "wind_kmh": "JSONExtractFloat(payload, 'wind_speed_10m')",
            "humidity_pct": "JSONExtractFloat(payload, 'relative_humidity_2m')",
        },
        "causal_rule": "Use temperature_2m for t <= as_of_utc; use temperature_2m_previous_day1 for t > as_of_utc",
    },
    "national_grid": {
        "table": "source_records",
        "sources": ("eco2mix-national-cons-def", "eco2mix-national-tr"),
        "series_key_meaning": "'FR'",
        "fields": {
            "demand_mw": "JSONExtractFloat(payload, 'consommation')",
            "nuclear_mw": "JSONExtractFloat(payload, 'nucleaire')",
            "solar_mw": "JSONExtractFloat(payload, 'solaire')",
            "wind_mw": "JSONExtractFloat(payload, 'eolien')",
            "rte_prevision_j1_mw": "JSONExtractFloat(payload, 'prevision_j1')",
        },
        "validity_filter": "IMPORTANT: 15-min rows have null odd quarters -> MUST filter > 1000 MW before averaging",
        "causal_column": "observed_at",
    },
    "epex_spot_price": {
        "table": "source_records",
        "sources": ("energy_charts_price",),
        "series_key_meaning": "'FR'",
        "value_expr": "JSONExtractFloat(payload, 'price')",
        "unit": "EUR/MWh",
        "validity_filter": "JSONExtractRaw(payload, 'price') != 'null'",
        "causal_column": "observed_at",
    },
    "edf_thermal_limits": {
        "table": "source_records",
        "sources": ("edf_thermal_limits",),
        "fields": {
            "centrale": "JSONExtractString(payload, 'centrale')",
            "river": "JSONExtractString(payload, 'fleuve_riviere')",
            "period": "JSONExtractString(payload, 'periode_de_lannee')",
            "flow_rule": "JSONExtractString(payload, 'q_fleuve_m3s_debit_moyen_journalier_mesure_du_fleuve')",
            "max_t_down_rule": "JSONExtractString(payload, 't_aval_c_temperature_du_fleuve_mesuree_a_la_station_aval')",
            "max_delta_t_rule": "JSONExtractString(payload, 'difference_de_temperature_autorisee_c_echauffement_journalier_du_fleuve_autorise')",
        },
    },
    "edf_remit_notices": {
        "table": "source_records",
        "sources": ("edf_remit_history", "edf_remit_live"),
        "fields": {
            "notice_id": "series_key",
            "unit_name": "JSONExtractString(payload, 'nom')",
            "cause": "JSONExtractString(payload, 'cause')",
            "max_mw": "JSONExtractFloat(payload, 'puissance_maximale_mw')",
            "available_mw": "JSONExtractFloat(payload, 'puissance_disponible_mw')",
            "start_at": "observed_at",
            "end_at": "JSONExtractString(payload, 'date_de_fin')",
        },
        "causal_column": "issued_at <= as_of_utc (NEVER filter only on observed_at!)",
    },
}


PLANT_REGISTRY: dict[str, PlantDataBinding] = {
    "golfech": PlantDataBinding(
        plant_key="golfech",
        tier=1,
        plant_name="CNPE Golfech",
        edf_centrale_pattern="golfech",
        river="Garonne",
        cooling_type="closed_tower",
        weather_series_key="edf_golfech",
        flow_station_id="O614001001",
        temp_stations=(
            TempStationBinding("05152000", "La Garonne à St-Aignan", "Garonne", "main_river", "2022-01-01", "2024-03-16"),
            TempStationBinding("05154250", "La Garonne à Bourret", "Garonne", "main_river", "2022-01-01", "2023-11-19"),
            TempStationBinding("05174000", "La Garonne amont Ariège", "Garonne", "main_river", "2022-01-01", "2025-08-21"),
        ),
        physics_calibrated=True,
    ),
    "saint_laurent": PlantDataBinding(
        plant_key="saint_laurent",
        tier=1,
        plant_name="CNPE Saint-Laurent-des-Eaux",
        edf_centrale_pattern="laurent",
        river="Loire",
        cooling_type="closed_tower",
        weather_series_key="edf_st_laurent_des_eaux_b",
        flow_station_id="K435001010",
        temp_stations=(
            TempStationBinding("04051850", "Loire à Muides-sur-Loire", "Loire", "main_river", "2022-01-01", "2026-10-16"),
        ),
        physics_calibrated=True,
    ),
    "tricastin": PlantDataBinding(
        plant_key="tricastin",
        tier=1,
        plant_name="CNPE Tricastin",
        edf_centrale_pattern="tricastin",
        river="Rhône (Canal de Donzère-Mondragon)",
        cooling_type="open_circuit",
        weather_series_key="edf_tricastin_le",
        flow_station_id="V453001002",
        temp_stations=(
            TempStationBinding("06121500", "Rhône à Roquemaure", "Rhône", "main_river", "2023-01-24", "2026-03-26"),
            TempStationBinding("06115700", "Ardèche à St-Julien-de-Peyrolas", "Ardèche", "tributary_proxy", "2022-01-01", "2026-04-15"),
        ),
        physics_calibrated=True,
    ),
    # Tier-2 river-cooled sites already present in ClickHouse (tributary temperature proxies)
    "bugey": PlantDataBinding(
        plant_key="bugey",
        tier=2,
        plant_name="CNPE Bugey",
        edf_centrale_pattern="bugey",
        river="Rhône",
        cooling_type="open_circuit",
        weather_series_key="edf_bugey_le",
        flow_station_id="V163002002",
        temp_stations=(
            TempStationBinding("06092000", "Ain à St-Maurice-de-Gourdans", "Ain", "tributary_proxy", "2022-01-01", "2026-03-24"),
            TempStationBinding("06800000", "Pisseur à La-Tranclière", "Pisseur", "tributary_proxy", "2022-01-01", "2026-09-10"),
        ),
        physics_calibrated=True,
    ),
    "cruas": PlantDataBinding(
        plant_key="cruas",
        tier=2,
        plant_name="CNPE Cruas-Meysse",
        edf_centrale_pattern="cruas",
        river="Rhône",
        cooling_type="closed_tower",
        weather_series_key="edf_cruas",
        flow_station_id="V401001002",
        temp_stations=(
            TempStationBinding("06580437", "Drôme à Chabrillan", "Drôme", "tributary_proxy", "2022-03-30", "2024-08-03"),
            TempStationBinding("06117220", "Lez à Taulignan", "Lez", "tributary_proxy", "2023-01-24", "2026-10-02"),
        ),
        physics_calibrated=True,
    ),
    "dampierre": PlantDataBinding(
        plant_key="dampierre",
        tier=2,
        plant_name="CNPE Dampierre-en-Burly",
        edf_centrale_pattern="dampierre",
        river="Loire",
        cooling_type="closed_tower",
        weather_series_key="edf_dampierre_en_burly",
        flow_station_id="K418001010",
        temp_stations=(
            TempStationBinding("04049625", "Bec d'Able à Sully-sur-Loire", "Bec d'Able", "tributary_proxy", "2022-01-01", "2026-09-26"),
        ),
        physics_calibrated=True,
    ),
    "belleville": PlantDataBinding(
        plant_key="belleville",
        tier=2,
        plant_name="CNPE Belleville",
        edf_centrale_pattern="belleville",
        river="Loire",
        cooling_type="closed_tower",
        weather_series_key="edf_belleville",
        flow_station_id="K408001001",
        temp_stations=(
            TempStationBinding("04068550", "Petite Sauldre à Ménétréol", "Petite Sauldre", "tributary_proxy", "2022-01-01", "2026-09-22"),
        ),
        physics_calibrated=True,
    ),
    "chinon": PlantDataBinding(
        plant_key="chinon",
        tier=2,
        plant_name="CNPE Chinon B",
        edf_centrale_pattern="chinon",
        river="Loire",
        cooling_type="closed_tower",
        weather_series_key="edf_chinon_b",
        flow_station_id="K683002001",
        temp_stations=(
            TempStationBinding("04072150", "La Roumer à Langeais", "La Roumer", "tributary_proxy", "2022-01-01", "2026-09-30"),
        ),
        physics_calibrated=True,
    ),
    "civaux": PlantDataBinding(
        plant_key="civaux",
        tier=2,
        plant_name="CNPE Civaux",
        edf_centrale_pattern="civaux",
        river="Vienne",
        cooling_type="closed_tower",
        weather_series_key="edf_civaux",
        flow_station_id="L140061001",
        temp_stations=(
            TempStationBinding("04096430", "Anglin à Mauvières", "Anglin", "tributary_proxy", "2022-05-17", "2026-09-24"),
        ),
        physics_calibrated=True,
    ),
}


def resolve_temp_station(plant_key: str, as_of_utc: str) -> TempStationBinding:
    """Pick the highest-priority Hub'Eau temperature station with coverage at `as_of_utc`."""
    if plant_key not in PLANT_REGISTRY:
        raise ValueError(f"Unknown plant_key={plant_key!r}; choose from {list(PLANT_REGISTRY)}")
    binding = PLANT_REGISTRY[plant_key]
    date_s = as_of_utc[:10]
    for st in binding.temp_stations:
        if st.valid_from <= date_s <= st.valid_to:
            return st
    # Fallback to first configured station if date is outside archived bounds
    return binding.temp_stations[0]


def get_registry_summary() -> dict[str, Any]:
    return {
        "plants": {k: asdict(v) for k, v in PLANT_REGISTRY.items()},
        "clickhouse_field_spec": CLICKHOUSE_FIELD_SPEC,
    }


def check_french_holidays(as_of_utc: str, horizon_h: int = 48) -> list[dict[str, str]]:
    """Return any French national public holidays (fixed + moveable) intersecting [as_of_utc, +horizon_h]."""
    from datetime import timedelta
    from heatwave.rules import PARIS_TZ, french_holiday_name

    start_dt = datetime.fromisoformat(as_of_utc.replace("Z", "+00:00"))
    seen: set[str] = set()
    hits: list[dict[str, str]] = []
    for h in range(0, horizon_h + 1, 6):
        cur_date = (start_dt + timedelta(hours=h)).astimezone(PARIS_TZ).date()
        d_s = cur_date.isoformat()
        name = french_holiday_name(cur_date)
        if name and d_s not in seen:
            seen.add(d_s)
            hits.append({"date": d_s, "name": name})
    return hits

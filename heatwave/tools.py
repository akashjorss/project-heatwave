"""Deterministic, strictly causal tools for Mistral Large 4 agents (and MCP).

Every tool enforces:
  1. Canonical ClickHouse mapping via `heatwave.registry` (no LLM SQL/column guessing).
  2. Strict causality (`observed_at <= as_of_utc` and `issued_at <= as_of_utc`).
  3. Zero hallucinated forecasts or thermodynamics (delegated to Timestral & `heatwave.physics`).

Usage with Mistral Large 4 native function calling:
    from heatwave.tools import MISTRAL_TOOL_SCHEMAS, dispatch_tool
    resp = client.chat.complete(model="mistral-large-4", messages=..., tools=MISTRAL_TOOL_SCHEMAS)
"""

from __future__ import annotations

import base64
from datetime import datetime, timedelta
import json
import math
import os
from pathlib import Path
import time
import urllib.parse
import urllib.request
from typing import Any

import numpy as np

from heatwave.physics import (
    PLANTS,
    ForecastStep,
    PowerOrder,
    compute_carnot_max_pct,
    evaluate_scheduled_plan,
    find_optimal_schedule,
    merge_order_into_schedule,
)
from heatwave.registry import (
    PLANT_REGISTRY,
    check_french_holidays,
    get_registry_summary,
    resolve_temp_station,
)
from heatwave.rules import (
    PARIS_TZ,
    PLANT_KEY_TO_EDF_CENTRALE,
    check_cce_eligibility,
    deduplicate_remit_notices,
    is_epex_day_ahead,
    is_french_holiday,
    resolve_plant_rules,
    validate_site_commitment,
)

ROOT = Path(__file__).resolve().parents[1]
_TIMESTRAL_CACHE: dict[str, Any] = {}


def _load_dotenv() -> None:
    env_path = ROOT / ".env"
    if not env_path.exists():
        return
    for raw in env_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if k and k not in os.environ:
            os.environ[k] = v


def _ch_query(sql: str, timeout: int = 25) -> tuple[list[dict[str, Any]], float]:
    _load_dotenv()
    host = os.getenv("CLICKHOUSE_HOST", "").strip()
    if not host:
        raise RuntimeError("CLICKHOUSE_HOST not configured in .env")
    port = os.getenv("CLICKHOUSE_PORT", "8443").strip()
    db = os.getenv("CLICKHOUSE_DATABASE", "project_heatwave").strip()
    user = os.getenv("CLICKHOUSE_USER", "default").strip()
    pwd = os.getenv("CLICKHOUSE_PASSWORD", "").strip()
    scheme = "https" if os.getenv("CLICKHOUSE_SECURE", "true").lower() != "false" else "http"
    qs = urllib.parse.urlencode({"database": db, "default_format": "JSON"})
    url = f"{scheme}://{host}:{port}/?{qs}"
    auth = base64.b64encode(f"{user}:{pwd}".encode("utf-8")).decode("ascii")
    req = urllib.request.Request(
        url,
        data=sql.encode("utf-8"),
        headers={"Authorization": f"Basic {auth}", "Content-Type": "text/plain; charset=utf-8"},
        method="POST",
    )
    t0 = time.perf_counter()
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8")).get("data", [])
    return data, round((time.perf_counter() - t0) * 1000.0, 1)


def _parse_utc(iso_str: str) -> datetime:
    return datetime.fromisoformat(iso_str.replace("Z", "+00:00"))


def _ffill_bfill(vals: list[float | None], fallback: float) -> list[float]:
    out = list(vals)
    last = None
    for i, v in enumerate(out):
        if v is not None and math.isfinite(v):
            last = float(v)
        elif last is not None:
            out[i] = last
    nxt = None
    for i in range(len(out) - 1, -1, -1):
        v = out[i]
        if v is not None and math.isfinite(v):
            nxt = float(v)
        elif nxt is not None:
            out[i] = nxt
        else:
            out[i] = fallback
    return [float(x) for x in out]


# ===== TOOL 1: LIST MONITORED PLANTS & SCHEMA CONTRACT =====
def list_monitored_plants() -> dict[str, Any]:
    """Return all configured CNPEs, their exact ClickHouse station/weather keys, and ASN limits."""
    summary = get_registry_summary()
    for pk, pdict in summary["plants"].items():
        if pk in PLANTS:
            sp = PLANTS[pk]
            pdict["physics_spec"] = {
                "units": sp.units,
                "max_power_mw": sp.max_power_mw,
                "min_unit_pct": sp.min_unit_pct,
                "max_downstream_temp_c": sp.max_downstream_temp_c,
                "max_delta_t_c": sp.max_delta_t_c,
                "vigilance_flow_m3s": sp.vigilance_flow_m3s,
            }
    return summary


# ===== TOOL 2: STRICTLY CAUSAL PLANT CONTEXT FROM CLICKHOUSE =====
def get_plant_clickhouse_context(
    plant_key: str,
    as_of_utc: str,
    lookback_hours: int = 72,
) -> dict[str, Any]:
    """Fetch strictly causal river temp, flow, weather, EDF ASN limits & REMIT notices for one plant."""
    if plant_key not in PLANT_REGISTRY:
        raise ValueError(f"Unknown plant_key={plant_key!r}")
    binding = PLANT_REGISTRY[plant_key]
    station = resolve_temp_station(plant_key, as_of_utc)
    t_end = _parse_utc(as_of_utc)
    t_start = t_end - timedelta(hours=max(24, min(336, int(lookback_hours))))
    s0 = t_start.strftime("%Y-%m-%d %H:%M:%S")
    s1 = t_end.strftime("%Y-%m-%d %H:%M:%S")

    # River temp (observed_at <= as_of_utc)
    t_rows, lat_t = _ch_query(
        f"""
        SELECT formatDateTime(toStartOfHour(observed_at), '%Y-%m-%dT%H:00:00Z') AS ts,
               round(avg(JSONExtractFloat(payload, 'resultat')), 2) AS water_temp_c
        FROM source_records
        WHERE source = 'hubeau_river_temperature'
          AND series_key = '{station.station_id}'
          AND observed_at BETWEEN toDateTime64('{s0}', 3, 'UTC') AND toDateTime64('{s1}', 3, 'UTC')
          AND JSONExtractFloat(payload, 'resultat') BETWEEN 5.0 AND 40.0
        GROUP BY ts ORDER BY ts
        """
    )

    # River flow (daily QmnJ or live 5-min, observed_at <= as_of_utc)
    s0_flow = (t_start - timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S")
    q_rows, lat_q = _ch_query(
        f"""
        SELECT formatDateTime(toStartOfDay(observed_at), '%Y-%m-%d') AS day,
               round(avg(JSONExtractFloat(payload, 'resultat_obs_elab')) / 1000.0, 1) AS flow_m3s
        FROM source_records
        WHERE source = 'hubeau_river_flow'
          AND series_key = '{binding.flow_station_id}'
          AND observed_at BETWEEN toDateTime64('{s0_flow}', 3, 'UTC') AND toDateTime64('{s1}', 3, 'UTC')
          AND JSONExtractFloat(payload, 'resultat_obs_elab') > 1000.0
        GROUP BY day ORDER BY day
        """
    )

    # Weather (observed up to as_of_utc)
    w_rows, lat_w = _ch_query(
        f"""
        SELECT formatDateTime(toStartOfHour(observed_at), '%Y-%m-%dT%H:00:00Z') AS ts,
               round(avg(JSONExtractFloat(payload, 'temperature_2m')), 1) AS air_temp_c,
               round(avg(JSONExtractFloat(payload, 'shortwave_radiation')), 0) AS solar_wm2
        FROM source_records
        WHERE source = 'open_meteo_previous_runs'
          AND series_key = '{binding.weather_series_key}'
          AND observed_at BETWEEN toDateTime64('{s0}', 3, 'UTC') AND toDateTime64('{s1}', 3, 'UTC')
        GROUP BY ts ORDER BY ts
        """
    )

    # Official EDF ASN thermal limits
    lim_rows, lat_l = _ch_query(
        f"""
        SELECT DISTINCT
            JSONExtractString(payload, 'centrale') AS centrale,
            JSONExtractString(payload, 'fleuve_riviere') AS river,
            JSONExtractString(payload, 'periode_de_lannee') AS period,
            JSONExtractString(payload, 't_aval_c_temperature_du_fleuve_mesuree_a_la_station_aval') AS max_t_down_rule,
            JSONExtractString(payload, 'difference_de_temperature_autorisee_c_echauffement_journalier_du_fleuve_autorise') AS max_delta_t_rule
        FROM source_records
        WHERE source = 'edf_thermal_limits'
          AND lower(JSONExtractString(payload, 'centrale')) LIKE '%{binding.edf_centrale_pattern}%'
        LIMIT 10
        """
    )

    # Causal REMIT notices (strictly issued_at <= as_of_utc, deduplicated by identifiant/version)
    remit_rows_raw, lat_r = _ch_query(
        f"""
        SELECT series_key AS notice_id,
               JSONExtractString(payload, 'identifiant') AS remit_id,
               JSONExtractInt(payload, 'numero_de_version') AS version_num,
               JSONExtractString(payload, 'status') AS status,
               ifNull(formatDateTime(issued_at, '%Y-%m-%dT%H:%M:%SZ'), '') AS issued_at_utc,
               ifNull(formatDateTime(observed_at, '%Y-%m-%dT%H:%M:%SZ'), '') AS start_at_utc,
               JSONExtractString(payload, 'date_de_fin') AS end_at_utc,
               JSONExtractString(payload, 'nom') AS unit_name,
               JSONExtractString(payload, 'cause') AS cause,
               JSONExtractFloat(payload, 'puissance_maximale_mw') AS max_mw,
               JSONExtractFloat(payload, 'puissance_disponible_mw') AS available_mw,
               round(JSONExtractFloat(payload, 'puissance_maximale_mw') - JSONExtractFloat(payload, 'puissance_disponible_mw')) AS lost_mw
        FROM source_records
        WHERE source IN ('edf_remit_history', 'edf_remit_live')
          AND JSONExtractString(payload, 'filiere') = 'Nucléaire'
          AND lower(JSONExtractString(payload, 'nom')) LIKE '%{binding.edf_centrale_pattern}%'
          AND (issued_at IS NULL OR issued_at <= toDateTime64('{s1}', 3, 'UTC'))
          AND observed_at BETWEEN toDateTime64('{s0_flow}', 3, 'UTC') AND toDateTime64('{(t_end + timedelta(days=3)).strftime('%Y-%m-%d %H:%M:%S')}', 3, 'UTC')
        ORDER BY observed_at DESC
        LIMIT 40
        """
    )
    remit_rows = deduplicate_remit_notices(remit_rows_raw, as_of_utc)[:10]

    latest_temp = t_rows[-1] if t_rows else None
    latest_flow = q_rows[-1] if q_rows else None
    latest_air = w_rows[-1] if w_rows else None
    return {
        "plant_key": plant_key,
        "plant_name": binding.plant_name,
        "cooling_type": binding.cooling_type,
        "as_of_utc": as_of_utc,
        "resolved_bindings": {
            "temp_station_id": station.station_id,
            "temp_station_kind": station.kind,
            "temp_station_label": station.label,
            "flow_station_id": binding.flow_station_id,
            "weather_series_key": binding.weather_series_key,
        },
        "latest_observation": {
            "water_temp_c": latest_temp["water_temp_c"] if latest_temp else None,
            "water_temp_ts": latest_temp["ts"] if latest_temp else None,
            "flow_m3s": latest_flow["flow_m3s"] if latest_flow else None,
            "flow_day": latest_flow["day"] if latest_flow else None,
            "air_temp_c": latest_air["air_temp_c"] if latest_air else None,
        },
        "data_quality": {
            "river_temp_points": len(t_rows),
            "expected_hours": int(lookback_hours),
            "flow_days": len(q_rows),
            "stale_warning": len(t_rows) < int(lookback_hours * 0.7),
        },
        "edf_thermal_limits": lim_rows,
        "causal_remit_notices": remit_rows,
        "recent_river_temp_24h": t_rows[-24:],
        "clickhouse_latency_ms": round(lat_t + lat_q + lat_w + lat_l + lat_r, 1),
    }


# ===== TOOL 3: STRICTLY CAUSAL NATIONAL GRID CONTEXT =====
def get_national_grid_context(as_of_utc: str, lookback_hours: int = 72) -> dict[str, Any]:
    """Fetch national RTE demand, nuclear output, EPEX SPOT prices, REMIT fleet outages & French holidays."""
    t_end = _parse_utc(as_of_utc)
    t_start = t_end - timedelta(hours=max(24, min(336, int(lookback_hours))))
    s0 = t_start.strftime("%Y-%m-%d %H:%M:%S")
    s1 = t_end.strftime("%Y-%m-%d %H:%M:%S")

    rows, lat = _ch_query(
        f"""
        SELECT formatDateTime(toStartOfHour(observed_at), '%Y-%m-%dT%H:00:00Z') AS ts,
               round(avgIf(JSONExtractFloat(payload, 'consommation'),
                     source IN ('eco2mix-national-cons-def', 'eco2mix-national-tr')
                     AND JSONExtractFloat(payload, 'consommation') > 1000)) AS demand_mw,
               round(avgIf(JSONExtractFloat(payload, 'nucleaire'),
                     source IN ('eco2mix-national-cons-def', 'eco2mix-national-tr')
                     AND JSONExtractFloat(payload, 'nucleaire') > 1000)) AS nuclear_mw,
               round(avgIf(JSONExtractFloat(payload, 'price'),
                     source = 'energy_charts_price'
                     AND JSONExtractRaw(payload, 'price') != 'null'), 1) AS epex_spot_eur
        FROM source_records
        WHERE source IN ('eco2mix-national-cons-def', 'eco2mix-national-tr', 'energy_charts_price')
          AND observed_at BETWEEN toDateTime64('{s0}', 3, 'UTC') AND toDateTime64('{s1}', 3, 'UTC')
        GROUP BY ts ORDER BY ts
        """
    )

    latest = rows[-1] if rows else {}
    nuc_mw = float(latest.get("nuclear_mw") or 33000.0)
    holidays = check_french_holidays(as_of_utc, horizon_h=48)
    return {
        "as_of_utc": as_of_utc,
        "latest": {
            "ts": latest.get("ts"),
            "demand_mw": latest.get("demand_mw"),
            "nuclear_mw": latest.get("nuclear_mw"),
            "estimated_offline_nuclear_mw": max(0, round(61370.0 - nuc_mw)),
            "epex_spot_eur_mwh": latest.get("epex_spot_eur"),
        },
        "french_public_holidays_next_48h": holidays,
        "is_weekend": t_end.weekday() >= 5,
        "recent_24h": rows[-24:],
        "clickhouse_latency_ms": lat,
    }


# ===== TOOL 4: CAUSAL TIMESTRAL PROBABILISTIC FORECAST =====
def forecast_plant_and_grid_timestral(
    plant_key: str,
    as_of_utc: str,
    horizon_h: int = 24,
    model_size: str = "28M",
) -> dict[str, Any]:
    """Run strictly causal Timestral (q10/q50/q90) on ClickHouse river_temp, demand_mw & epex_spot."""
    from timestral import TimestralForecaster

    if plant_key not in PLANT_REGISTRY:
        raise ValueError(f"Unknown plant_key={plant_key!r}")
    repo_map = {
        "5M": "mistralai/Timestral-5M",
        "28M": "mistralai/Timestral-28M",
        "123M": "mistralai/Timestral-123M",
        "209M": "mistralai/Timestral-209M",
    }
    if model_size not in repo_map:
        raise ValueError(f"Unknown model_size={model_size!r}")

    binding = PLANT_REGISTRY[plant_key]
    station = resolve_temp_station(plant_key, as_of_utc)
    context_h = 336
    horizon = max(6, min(48, int(horizon_h)))

    t_origin = _parse_utc(as_of_utc)
    t_ctx0 = t_origin - timedelta(hours=context_h - 1)
    t_fut1 = t_origin + timedelta(hours=horizon)
    grid_all = [t_ctx0 + timedelta(hours=i) for i in range(context_h + horizon)]
    ts_idx = {dt.strftime("%Y-%m-%d %H:00:00"): i for i, dt in enumerate(grid_all)}

    s0 = t_ctx0.strftime("%Y-%m-%d %H:%M:%S")
    s_orig = t_origin.strftime("%Y-%m-%d %H:%M:%S")
    s_fut = t_fut1.strftime("%Y-%m-%d %H:%M:%S")

    # Strictly causal past targets (<= as_of_utc)
    t_rows, _ = _ch_query(
        f"""
        SELECT formatDateTime(toStartOfHour(observed_at), '%Y-%m-%d %H:00:00') AS hr,
               avg(JSONExtractFloat(payload, 'resultat')) AS v
        FROM source_records
        WHERE source = 'hubeau_river_temperature' AND series_key = '{station.station_id}'
          AND observed_at BETWEEN toDateTime64('{s0}', 3, 'UTC') AND toDateTime64('{s_orig}', 3, 'UTC')
          AND JSONExtractFloat(payload, 'resultat') BETWEEN 5.0 AND 40.0
        GROUP BY hr
        """
    )
    g_rows, _ = _ch_query(
        f"""
        SELECT formatDateTime(toStartOfHour(observed_at), '%Y-%m-%d %H:00:00') AS hr,
               avgIf(JSONExtractFloat(payload, 'consommation'),
                     source IN ('eco2mix-national-cons-def', 'eco2mix-national-tr')
                     AND JSONExtractFloat(payload, 'consommation') > 1000) AS demand_mw,
               avgIf(JSONExtractFloat(payload, 'price'),
                     source = 'energy_charts_price'
                     AND JSONExtractRaw(payload, 'price') != 'null') AS epex_eur
        FROM source_records
        WHERE source IN ('eco2mix-national-cons-def', 'eco2mix-national-tr', 'energy_charts_price')
          AND observed_at BETWEEN toDateTime64('{s0}', 3, 'UTC') AND toDateTime64('{s_orig}', 3, 'UTC')
        GROUP BY hr
        """
    )
    # Latest observed flow Q (<= as_of_utc)
    q_rows, _ = _ch_query(
        f"""
        SELECT avg(JSONExtractFloat(payload, 'resultat_obs_elab')) / 1000.0 AS flow_m3s
        FROM source_records
        WHERE source = 'hubeau_river_flow' AND series_key = '{binding.flow_station_id}'
          AND observed_at BETWEEN toDateTime64('{(t_origin - timedelta(days=5)).strftime('%Y-%m-%d %H:%M:%S')}', 3, 'UTC')
                              AND toDateTime64('{s_orig}', 3, 'UTC')
          AND JSONExtractFloat(payload, 'resultat_obs_elab') > 1000.0
        """
    )
    cur_flow = float(q_rows[0]["flow_m3s"]) if (q_rows and q_rows[0].get("flow_m3s")) else (
        PLANTS[plant_key].vigilance_flow_m3s if plant_key in PLANTS else 100.0
    )

    # Causal weather covariates over [ctx0 .. fut1] (previous_day1 forecast for future steps)
    w_rows, _ = _ch_query(
        f"""
        SELECT formatDateTime(toStartOfHour(observed_at), '%Y-%m-%d %H:00:00') AS hr,
               avg(JSONExtractFloat(payload, 'temperature_2m')) AS air_obs,
               avg(JSONExtractFloat(payload, 'temperature_2m_previous_day1')) AS air_d1,
               avg(JSONExtractFloat(payload, 'shortwave_radiation')) AS solar
        FROM source_records
        WHERE source = 'open_meteo_previous_runs' AND series_key = '{binding.weather_series_key}'
          AND observed_at BETWEEN toDateTime64('{s0}', 3, 'UTC') AND toDateTime64('{s_fut}', 3, 'UTC')
        GROUP BY hr
        """
    )

    riv_arr: list[float | None] = [None] * context_h
    dem_arr: list[float | None] = [None] * context_h
    epx_arr: list[float | None] = [None] * context_h
    air_all: list[float | None] = [None] * (context_h + horizon)
    sol_all: list[float | None] = [None] * (context_h + horizon)

    for r in t_rows:
        i = ts_idx.get(r["hr"])
        if i is not None and i < context_h:
            riv_arr[i] = float(r["v"])
    for r in g_rows:
        i = ts_idx.get(r["hr"])
        if i is not None and i < context_h:
            if r.get("demand_mw") and float(r["demand_mw"]) > 1000:
                dem_arr[i] = float(r["demand_mw"])
            if r.get("epex_eur") is not None and math.isfinite(float(r["epex_eur"])):
                epx_arr[i] = float(r["epex_eur"])
    for r in w_rows:
        i = ts_idx.get(r["hr"])
        if i is not None:
            d1 = r.get("air_d1")
            obs = r.get("air_obs")
            val = float(d1) if (i >= context_h and d1 is not None and math.isfinite(float(d1)) and float(d1) != 0.0) else float(obs)
            air_all[i] = val
            if r.get("solar") is not None and math.isfinite(float(r["solar"])):
                sol_all[i] = float(r["solar"])

    riv_ctx = np.array(_ffill_bfill(riv_arr, 24.0), dtype=np.float32)
    dem_ctx = np.array(_ffill_bfill(dem_arr, 48000.0), dtype=np.float32)
    epx_ctx = np.array(_ffill_bfill(epx_arr, 180.0), dtype=np.float32)
    air_vec = np.array(_ffill_bfill(air_all, 30.0), dtype=np.float32)
    sol_vec = np.array(_ffill_bfill(sol_all, 300.0), dtype=np.float32)

    hod = np.array([dt.hour for dt in grid_all], dtype=np.float32)
    cal = np.vstack([
        np.sin(2.0 * np.pi * hod / 24.0),
        np.cos(2.0 * np.pi * hod / 24.0),
        np.array([1.0 if dt.weekday() >= 5 else 0.0 for dt in grid_all], dtype=np.float32),
        np.array([1.0 if is_french_holiday(dt.astimezone(PARIS_TZ).date()) else 0.0 for dt in grid_all], dtype=np.float32),
    ])

    if model_size not in _TIMESTRAL_CACHE:
        _TIMESTRAL_CACHE[model_size] = TimestralForecaster.from_pretrained(
            repo_map[model_size], device="cpu", local_files_only=True
        )
    fc = _TIMESTRAL_CACHE[model_size]

    def _run(ctx: np.ndarray, covs: list[np.ndarray], clip_nn: bool) -> tuple[dict[str, list[float]], float]:
        kc = np.vstack([cal] + [c[None, :] for c in covs])[None, :, :] if fc.supports_known_covariates else None
        t0 = time.perf_counter()
        out = fc.forecast(context=ctx, prediction_length=horizon, known_covariates=kc, symmetric_averaging=True, clip_nonnegative=clip_nn)
        ms = round((time.perf_counter() - t0) * 1000.0, 1)
        return {
            "q10": [round(float(x), 2) for x in out.quantile(0.1).squeeze().cpu().numpy()],
            "q50": [round(float(x), 2) for x in out.median.squeeze().cpu().numpy()],
            "q90": [round(float(x), 2) for x in out.quantile(0.9).squeeze().cpu().numpy()],
        }, ms

    riv_q, lat_r = _run(riv_ctx, [air_vec, sol_vec], True)
    dem_q, lat_d = _run(dem_ctx, [air_vec], True)
    epx_q, lat_p = _run(epx_ctx, [air_vec, sol_vec], False)

    min_clamp = PLANTS[plant_key].min_flow_clamp_m3s if plant_key in PLANTS else 35.0
    steps = []
    for k in range(horizon):
        ts = grid_all[context_h + k].strftime("%Y-%m-%dT%H:%M:%SZ")
        steps.append({
            "step": k + 1,
            "h": k + 1,
            "timestamp": ts,
            "temp_q10": riv_q["q10"][k],
            "temp_q50": riv_q["q50"][k],
            "temp_q90": riv_q["q90"][k],
            "flow_q10": round(max(min_clamp, cur_flow * 0.90), 1),
            "flow_q50": round(cur_flow, 1),
            "flow_q90": round(cur_flow * 1.10, 1),
            "demand_q10": round(dem_q["q10"][k]),
            "demand_q50": round(dem_q["q50"][k]),
            "demand_q90": round(dem_q["q90"][k]),
            "price_q10": epx_q["q10"][k],
            "price_q50": epx_q["q50"][k],
            "price_q90": epx_q["q90"][k],
            "air_temp_c": round(float(air_vec[context_h + k]), 1),
        })

    return {
        "plant_key": plant_key,
        "model": f"Timestral-{model_size}",
        "as_of_utc": as_of_utc,
        "temp_station_used": station.station_id,
        "horizon_h": horizon,
        "inference_latency_ms": {"river_temp": lat_r, "demand": lat_d, "epex_spot": lat_p},
        "summary": {
            "peak_t_up_q50_c": max(riv_q["q50"]),
            "peak_t_up_q90_c": max(riv_q["q90"]),
            "peak_demand_q50_mw": round(max(dem_q["q50"])),
            "peak_demand_q90_mw": round(max(dem_q["q90"])),
            "peak_epex_q50_eur": max(epx_q["q50"]),
            "peak_epex_spread_eur": round(max(a - b for a, b in zip(epx_q["q90"], epx_q["q10"])), 1),
        },
        "forecast_steps": steps,
    }


# ===== TOOL 5: DETERMINISTIC PHYSICS ENGINE SIMULATION =====
def simulate_plant_physics(
    plant_key: str,
    forecast_steps: list[dict[str, Any]],
    cur_elec_pct: float | None = None,
    cur_therm_pct: float | None = None,
    cur_target_pct: float = 100.0,
    candidate_target_pct: float | None = None,
    candidate_lead_hours: int = 12,
) -> dict[str, Any]:
    """Run `heatwave.physics` deterministically to get T_down cones, ASN risk, and Day-Ahead costs."""
    if plant_key not in PLANTS:
        raise ValueError(f"Physics engine calibrated for Tier-1 plants {list(PLANTS)}, got {plant_key!r}")
    plant = PLANTS[plant_key]
    steps = [
        ForecastStep(
            step=int(s.get("step", i + 1)),
            h=int(s.get("h", i + 1)),
            temp_q10=float(s["temp_q10"]),
            temp_q50=float(s["temp_q50"]),
            temp_q90=float(s["temp_q90"]),
            flow_q10=float(s["flow_q10"]),
            flow_q50=float(s["flow_q50"]),
            flow_q90=float(s["flow_q90"]),
            price_q50=float(s.get("price_q50", 250.0)),
            air_temp_c=float(s.get("air_temp_c", 32.0)),
            timestamp=s.get("timestamp"),
        )
        for i, s in enumerate(forecast_steps)
    ]
    cap0 = compute_carnot_max_pct(steps[0].temp_q50, steps[0].air_temp_c)
    p_elec = cap0 if cur_elec_pct is None else float(cur_elec_pct)
    p_therm = cap0 if cur_therm_pct is None else float(cur_therm_pct)

    res = find_optimal_schedule(
        cur_idx=0,
        forecast=steps,
        cur_elec_pct=p_elec,
        cur_therm_pct=p_therm,
        cur_delay_h=0,
        cur_target_pct=float(cur_target_pct),
        scheduled_orders=[],
        plant=plant,
    )
    # Keep tool output compact for LLM context (omit verbose hourly trajectory unless needed)
    out = {k: v for k, v in res.items() if k != "recommended_trajectory"}

    if candidate_target_pct is not None:
        ord_cand = PowerOrder(exec_h=int(candidate_lead_hours), target_pct=float(candidate_target_pct), booked_at_h=0, source="Agent")
        ev = evaluate_scheduled_plan(
            cur_idx=0,
            forecast=steps,
            cur_elec_pct=p_elec,
            cur_therm_pct=p_therm,
            cur_delay_h=0,
            cur_target_pct=float(cur_target_pct),
            orders=merge_order_into_schedule([], ord_cand),
            plant=plant,
            label=f"Candidate {candidate_target_pct}% at H+{candidate_lead_hours}h",
            power_pct=float(candidate_target_pct),
            lead_hours=int(candidate_lead_hours),
        )
        out["candidate_evaluation"] = ev.to_summary_dict()
    return out


# ===== TOOL 6: DETERMINISTIC ASN / PWR / EPEX / CCE REGULATORY COMPLIANCE =====
def evaluate_regulatory_compliance(
    plant_key: str,
    as_of_utc: str,
    delivery_utc: str | None = None,
    t_up_c: float | None = None,
    flow_m3s: float | None = None,
    target_mw: float | None = None,
    available_site_mw: float | None = None,
    breach_normal_q90: bool = False,
    breach_cce_q50: bool = False,
    offline_nuclear_gw: float = 0.0,
    peak_epex_eur: float = 0.0,
) -> dict[str, Any]:
    """Deterministically resolve official ASN rules (all 18 CNPEs), PWR P_min bands, EPEX gate & CCE eligibility."""
    resolved = resolve_plant_rules(plant_key, as_of_utc, t_up_c=t_up_c, flow_m3s=flow_m3s)
    epex_da = is_epex_day_ahead(as_of_utc, delivery_utc) if delivery_utc else None
    commitment = (
        validate_site_commitment(plant_key, float(target_mw), available_site_mw=available_site_mw)
        if target_mw is not None
        else None
    )
    cce_ok, cce_reason = check_cce_eligibility(
        has_cce_rule=(resolved.cce is not None),
        breach_normal_q90=breach_normal_q90,
        breach_cce_q50=breach_cce_q50,
        offline_nuclear_gw=offline_nuclear_gw,
        peak_epex_eur=peak_epex_eur,
    )
    return {
        "rules": resolved.to_dict(),
        "is_epex_day_ahead": epex_da,
        "unit_commitment": commitment,
        "cce_eligible": cce_ok,
        "cce_reason": cce_reason,
    }


# ===== MISTRAL LARGE 4 NATIVE TOOL SCHEMAS =====
MISTRAL_TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "list_monitored_plants",
            "description": "List all monitored French nuclear plants (CNPEs), their exact ClickHouse station/weather keys, ASN limits, and physics calibration status.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_plant_clickhouse_context",
            "description": "Query ClickHouse strictly causally (<= as_of_utc) for a specific nuclear plant's upstream river temperature, river flow Q, weather, official ASN thermal limits, and active REMIT notices.",
            "parameters": {
                "type": "object",
                "properties": {
                    "plant_key": {"type": "string", "enum": list(PLANT_REGISTRY.keys())},
                    "as_of_utc": {"type": "string", "description": "ISO-8601 UTC timestamp (e.g. '2022-07-16T14:00:00Z')"},
                    "lookback_hours": {"type": "integer", "default": 72},
                },
                "required": ["plant_key", "as_of_utc"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_national_grid_context",
            "description": "Query ClickHouse strictly causally for France national electricity demand (MW), nuclear output, offline fleet estimate, EPEX SPOT price, and French public holidays in the next 48h.",
            "parameters": {
                "type": "object",
                "properties": {
                    "as_of_utc": {"type": "string", "description": "ISO-8601 UTC timestamp"},
                    "lookback_hours": {"type": "integer", "default": 72},
                },
                "required": ["as_of_utc"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "forecast_plant_and_grid_timestral",
            "description": "Run Timestral probabilistic forecasting (q10/q50/q90) on ClickHouse data for a plant's upstream river temperature and national demand & EPEX SPOT prices.",
            "parameters": {
                "type": "object",
                "properties": {
                    "plant_key": {"type": "string", "enum": list(PLANT_REGISTRY.keys())},
                    "as_of_utc": {"type": "string"},
                    "horizon_h": {"type": "integer", "default": 24},
                    "model_size": {"type": "string", "enum": ["5M", "28M", "123M", "209M"], "default": "28M"},
                },
                "required": ["plant_key", "as_of_utc"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "simulate_plant_physics",
            "description": "Run the deterministic nuclear/river physics engine (heatwave/physics.py) on Timestral forecast_steps to compute downstream T_down quantile cones, ASN breach probability, PWR ramp/Xenon constraints, and Day-Ahead vs Intraday EUR cost.",
            "parameters": {
                "type": "object",
                "properties": {
                    "plant_key": {"type": "string", "enum": list(PLANTS.keys())},
                    "forecast_steps": {"type": "array", "items": {"type": "object"}},
                    "cur_elec_pct": {"type": "number"},
                    "cur_therm_pct": {"type": "number"},
                    "cur_target_pct": {"type": "number", "default": 100.0},
                    "candidate_target_pct": {"type": "number"},
                    "candidate_lead_hours": {"type": "integer", "default": 12},
                },
                "required": ["plant_key", "forecast_steps"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "evaluate_regulatory_compliance",
            "description": "Resolve official ASN thermal discharge limits (all 18 French nuclear plants, NORMAL & CCE), validate PWR unit-commitment P_min/Xenon bands, check the 12:00 Paris J-1 EPEX Day-Ahead gate, and verify CCE derogation eligibility.",
            "parameters": {
                "type": "object",
                "properties": {
                    "plant_key": {"type": "string", "enum": sorted(PLANT_KEY_TO_EDF_CENTRALE.keys())},
                    "as_of_utc": {"type": "string"},
                    "delivery_utc": {"type": "string"},
                    "t_up_c": {"type": "number"},
                    "flow_m3s": {"type": "number"},
                    "target_mw": {"type": "number"},
                    "available_site_mw": {"type": "number"},
                    "breach_normal_q90": {"type": "boolean", "default": False},
                    "breach_cce_q50": {"type": "boolean", "default": False},
                    "offline_nuclear_gw": {"type": "number", "default": 0.0},
                    "peak_epex_eur": {"type": "number", "default": 0.0},
                },
                "required": ["plant_key", "as_of_utc"],
            },
        },
    },
]

_TOOL_DISPATCH = {
    "list_monitored_plants": list_monitored_plants,
    "get_plant_clickhouse_context": get_plant_clickhouse_context,
    "get_national_grid_context": get_national_grid_context,
    "forecast_plant_and_grid_timestral": forecast_plant_and_grid_timestral,
    "simulate_plant_physics": simulate_plant_physics,
    "evaluate_regulatory_compliance": evaluate_regulatory_compliance,
}


def dispatch_tool(name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    if name not in _TOOL_DISPATCH:
        raise ValueError(f"Unknown tool: {name!r}")
    return _TOOL_DISPATCH[name](**(arguments or {}))

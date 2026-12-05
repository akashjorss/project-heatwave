"""Project Heatwave — Control Room UI Server (ClickHouse Cloud + Physics Engine).

Serves the interactive 3D cockpit frontend and exposes REST endpoints backed by:
  1. Live ClickHouse Cloud (`project_heatwave.source_records` — 3.5M+ real observations)
  2. Deterministic `heatwave.physics` engine (downstream T_down cones, REP ramps, market costs)

Usage:
    python3 ui/server.py --port 8080
"""

from __future__ import annotations

import argparse
import base64
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
import json
import math
import os
from pathlib import Path
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from flask import Flask, jsonify, request, send_from_directory

ROOT = Path(__file__).resolve().parents[1]
UI_DIR = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from heatwave.physics import (  # noqa: E402
    PLANTS,
    ForecastStep,
    PowerOrder,
    compute_carnot_max_pct,
    compute_delta_t,
    evaluate_scheduled_plan,
    find_optimal_schedule,
    merge_order_into_schedule,
)

app = Flask(__name__, static_folder=str(UI_DIR), static_url_path="")

_SESSION_DECISIONS: list[dict[str, Any]] = []
_SCENARIO_CACHE: dict[str, dict[str, Any]] = {}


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


_load_dotenv()


# ===== CLICKHOUSE HTTPS CLIENT (zero external driver required) =====
def _ch_config() -> dict[str, str] | None:
    host = os.getenv("CLICKHOUSE_HOST", "").strip()
    if not host:
        return None
    return {
        "host": host,
        "port": os.getenv("CLICKHOUSE_PORT", "8443").strip(),
        "database": os.getenv("CLICKHOUSE_DATABASE", "project_heatwave").strip(),
        "user": os.getenv("CLICKHOUSE_USER", "default").strip(),
        "password": os.getenv("CLICKHOUSE_PASSWORD", "").strip(),
        "secure": os.getenv("CLICKHOUSE_SECURE", "true").strip().lower(),
    }


def ch_query(sql: str, timeout: int = 25) -> tuple[list[dict[str, Any]], float]:
    """Execute a ClickHouse SQL query over HTTPS and return (rows, latency_ms)."""
    cfg = _ch_config()
    if not cfg:
        raise RuntimeError("ClickHouse not configured in .env")
    scheme = "https" if cfg["secure"] != "false" else "http"
    qs = urllib.parse.urlencode({"database": cfg["database"], "default_format": "JSON"})
    url = f"{scheme}://{cfg['host']}:{cfg['port']}/?{qs}"
    auth = base64.b64encode(f"{cfg['user']}:{cfg['password']}".encode("utf-8")).decode("ascii")
    req = urllib.request.Request(
        url,
        data=sql.encode("utf-8"),
        headers={"Authorization": f"Basic {auth}", "Content-Type": "text/plain; charset=utf-8"},
        method="POST",
    )
    t0 = time.perf_counter()
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    latency_ms = round((time.perf_counter() - t0) * 1000.0, 1)
    return payload.get("data", []), latency_ms


# ===== SCENARIO DEFINITIONS MAPPED TO REAL CLICKHOUSE STATIONS =====
SCENARIO_DEFS: dict[str, dict[str, Any]] = {
    "jul_2022": {
        "id": "jul_2022",
        "label": "Juillet 2022 — Canicule Historique (ClickHouse Live)",
        "start_iso": "2022-07-11T00:00:00Z",
        "hours": 240,  # 11..20 Jul 2022 (+48h buffer fetched for causal forecast horizon)
        "default_hour": 134,  # 16 Jul 2022 14:00 UTC
        "default_plant": "golfech",
        "stations": {
            "golfech": {"temp": "05152000", "flow": "O614001001", "weather": "edf_golfech"},
            "saint_laurent": {"temp": "04051850", "flow": "K435001010", "weather": "edf_st_laurent_des_eaux_b"},
            "tricastin": {"temp": "06115700", "flow": "V453001002", "weather": "edf_tricastin_le"},
        },
        "landmarks": [
            {"h": 84, "label": "14 Juil. (Férié)", "kind": "info", "desc": "Fête Nationale réelle RTE : chute demande -9.8 GW (test Critic)"},
            {"h": 134, "label": "Fenêtre J-1 (16 Juil.)", "kind": "warn", "desc": "Alerte J-1 avant pic historique Garonne/Loire"},
            {"h": 182, "label": "Pic Canicule 18 Juil.", "kind": "crit", "desc": "41.1 °C à Golfech (Open-Meteo réel) · Pic EPEX & Garonne"},
            {"h": 216, "label": "Décrue 20 Juil.", "kind": "info", "desc": "Baisse des températures : rampe de remontée IPG +6.5%/h"},
        ],
    },
    "jul_2025": {
        "id": "jul_2025",
        "label": "Juillet 2025 — Canicule Rhône (ClickHouse Live)",
        "start_iso": "2025-06-27T00:00:00Z",
        "hours": 216,
        "default_hour": 106,
        "default_plant": "tricastin",
        "stations": {
            "golfech": {"temp": "05174000", "flow": "O614001001", "weather": "edf_golfech"},
            "saint_laurent": {"temp": "04051850", "flow": "K435001010", "weather": "edf_st_laurent_des_eaux_b"},
            "tricastin": {"temp": "06121500", "flow": "V453001002", "weather": "edf_tricastin_le"},
        },
        "landmarks": [
            {"h": 60, "label": "Montée Rhône", "kind": "warn", "desc": "Réchauffement progressif du Rhône à Roquemaure (06121500)"},
            {"h": 106, "label": "Pic Roquemaure", "kind": "crit", "desc": "Pic caniculaire Juillet 2025 sur Tricastin (circuit ouvert)"},
            {"h": 168, "label": "Détente", "kind": "info", "desc": "Refroidissement et remontée de charge IPG"},
        ],
    },
    "jul_2026": {
        "id": "jul_2026",
        "label": "Juillet 2026 — Étiage Loire (ClickHouse Live)",
        "start_iso": "2026-07-12T00:00:00Z",
        "hours": 216,
        "default_hour": 108,
        "default_plant": "saint_laurent",
        "stations": {
            "golfech": {"temp": "04051850", "flow": "O614001001", "weather": "edf_golfech"},
            "saint_laurent": {"temp": "04051850", "flow": "K435001010", "weather": "edf_st_laurent_des_eaux_b"},
            "tricastin": {"temp": "06800000", "flow": "V453001002", "weather": "edf_tricastin_le"},
        },
        "landmarks": [
            {"h": 72, "label": "Vigilance Loire", "kind": "warn", "desc": "Baisse du débit Loire à Muides-sur-Loire (K435001010)"},
            {"h": 108, "label": "Pic Loire 2026", "kind": "crit", "desc": "Température Loire réelle (04051850) vers le seuil ASN"},
            {"h": 168, "label": "Retour Nominal", "kind": "info", "desc": "Retour sous seuil · Rampe IPG"},
        ],
    },
}


def _format_fr(dt: datetime, short: bool = False) -> str:
    months = ["Jan", "Fév", "Mar", "Avr", "Mai", "Juin", "Juil", "Août", "Sep", "Oct", "Nov", "Déc"]
    if short:
        return f"{dt.day:02d}/{dt.hour:02d}h"
    return f"{dt.day:02d} {months[dt.month - 1]}. {dt.year} • {dt.hour:02d}:00 UTC"


def _ffill_bfill(arr: list[float | None], fallback: float) -> list[float]:
    out = list(arr)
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


def fetch_scenario_from_clickhouse(scenario_id: str) -> dict[str, Any]:
    """Query real hourly observations from ClickHouse `source_records` for all 3 Tier-1 CNPEs."""
    if scenario_id in _SCENARIO_CACHE:
        return _SCENARIO_CACHE[scenario_id]

    sc = SCENARIO_DEFS[scenario_id]
    start_dt = datetime.fromisoformat(sc["start_iso"].replace("Z", "+00:00"))
    total_n = sc["hours"] + 48  # +48h buffer for strictly causal +36h forecast comparison
    end_dt = start_dt + timedelta(hours=total_n)
    t0_s = start_dt.strftime("%Y-%m-%d %H:%M:%S")
    t1_s = end_dt.strftime("%Y-%m-%d %H:%M:%S")

    # Build hourly grid index
    grid_dts = [start_dt + timedelta(hours=h) for h in range(total_n)]
    ts_to_idx = {dt.strftime("%Y-%m-%d %H:00:00"): h for h, dt in enumerate(grid_dts)}

    t_start = time.perf_counter()

    # 1. National Grid Demand, Nuclear & EPEX SPOT Prices
    # Note: eco2mix 15-min rows leave odd quarter-hours null -> filter > 1000 MW to avoid averaging zeros!
    grid_sql = f"""
    SELECT
        formatDateTime(toStartOfHour(observed_at), '%Y-%m-%d %H:00:00') AS hr,
        avgIf(
            JSONExtractFloat(payload, 'consommation'),
            source IN ('eco2mix-national-cons-def', 'eco2mix-national-tr')
            AND JSONExtractFloat(payload, 'consommation') > 1000
        ) AS demand_mw,
        avgIf(
            JSONExtractFloat(payload, 'nucleaire'),
            source IN ('eco2mix-national-cons-def', 'eco2mix-national-tr')
            AND JSONExtractFloat(payload, 'nucleaire') > 1000
        ) AS nuclear_mw,
        avgIf(
            JSONExtractFloat(payload, 'solaire'),
            source IN ('eco2mix-national-cons-def', 'eco2mix-national-tr')
            AND JSONExtractRaw(payload, 'solaire') != 'null'
        ) AS solar_mw,
        avgIf(
            JSONExtractFloat(payload, 'price'),
            source = 'energy_charts_price'
            AND JSONExtractRaw(payload, 'price') != 'null'
        ) AS epex_eur
    FROM source_records
    WHERE source IN ('eco2mix-national-cons-def', 'eco2mix-national-tr', 'energy_charts_price')
      AND observed_at >= toDateTime64('{t0_s}', 3, 'UTC')
      AND observed_at < toDateTime64('{t1_s}', 3, 'UTC')
    GROUP BY hr
    ORDER BY hr
    """
    grid_rows, q1_ms = ch_query(grid_sql)
    dem_raw: list[float | None] = [None] * total_n
    nuc_raw: list[float | None] = [None] * total_n
    pr_raw: list[float | None] = [None] * total_n
    for r in grid_rows:
        idx = ts_to_idx.get(r["hr"])
        if idx is None:
            continue
        if r.get("demand_mw") and math.isfinite(float(r["demand_mw"])) and float(r["demand_mw"]) > 1000:
            dem_raw[idx] = float(r["demand_mw"])
        if r.get("nuclear_mw") and math.isfinite(float(r["nuclear_mw"])) and float(r["nuclear_mw"]) > 1000:
            nuc_raw[idx] = float(r["nuclear_mw"])
        if r.get("epex_eur") is not None and math.isfinite(float(r["epex_eur"])):
            pr_raw[idx] = float(r["epex_eur"])

    dem_vals = _ffill_bfill(dem_raw, 48000.0)
    nuc_vals = _ffill_bfill(nuc_raw, 33000.0)
    pr_vals = _ffill_bfill(pr_raw, 180.0)

    # 2. River Temperatures for the 3 stations
    temp_keys = sorted({v["temp"] for v in sc["stations"].values()})
    in_temp = ", ".join(f"'{k}'" for k in temp_keys)
    temp_sql = f"""
    SELECT
        series_key,
        formatDateTime(toStartOfHour(observed_at), '%Y-%m-%d %H:00:00') AS hr,
        avg(JSONExtractFloat(payload, 'resultat')) AS temp_c
    FROM source_records
    WHERE source = 'hubeau_river_temperature'
      AND series_key IN ({in_temp})
      AND observed_at >= toDateTime64('{t0_s}', 3, 'UTC')
      AND observed_at < toDateTime64('{t1_s}', 3, 'UTC')
    GROUP BY series_key, hr
    ORDER BY series_key, hr
    """
    temp_rows, q2_ms = ch_query(temp_sql)
    temp_by_station: dict[str, list[float | None]] = {k: [None] * total_n for k in temp_keys}
    for r in temp_rows:
        idx = ts_to_idx.get(r["hr"])
        if idx is not None and r["series_key"] in temp_by_station:
            val = float(r["temp_c"])
            if 5.0 <= val <= 40.0:
                temp_by_station[r["series_key"]][idx] = val

    # 3. River Flows (daily QmnJ -> hourly forward fill)
    flow_keys = sorted({v["flow"] for v in sc["stations"].values()})
    in_flow = ", ".join(f"'{k}'" for k in flow_keys)
    t0_flow = (start_dt - timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S")
    flow_sql = f"""
    SELECT
        series_key,
        formatDateTime(toStartOfDay(observed_at), '%Y-%m-%d') AS day_s,
        avg(JSONExtractFloat(payload, 'resultat_obs_elab')) / 1000.0 AS flow_m3s
    FROM source_records
    WHERE source = 'hubeau_river_flow'
      AND series_key IN ({in_flow})
      AND observed_at >= toDateTime64('{t0_flow}', 3, 'UTC')
      AND observed_at < toDateTime64('{t1_s}', 3, 'UTC')
    GROUP BY series_key, day_s
    ORDER BY series_key, day_s
    """
    flow_rows, q3_ms = ch_query(flow_sql)
    flow_day_map: dict[str, dict[str, float]] = {k: {} for k in flow_keys}
    for r in flow_rows:
        val = float(r["flow_m3s"])
        if math.isfinite(val) and val > 1.0:
            flow_day_map[r["series_key"]][r["day_s"]] = val

    # 4. Weather (Open-Meteo Previous Runs: observed air temp + causal D-1 forecast)
    weather_keys = sorted({v["weather"] for v in sc["stations"].values()})
    in_w = ", ".join(f"'{k}'" for k in weather_keys)
    weather_sql = f"""
    SELECT
        series_key,
        formatDateTime(toStartOfHour(observed_at), '%Y-%m-%d %H:00:00') AS hr,
        avg(JSONExtractFloat(payload, 'temperature_2m')) AS air_c,
        avg(JSONExtractFloat(payload, 'temperature_2m_previous_day1')) AS air_fcst_d1_c
    FROM source_records
    WHERE source = 'open_meteo_previous_runs'
      AND series_key IN ({in_w})
      AND observed_at >= toDateTime64('{t0_s}', 3, 'UTC')
      AND observed_at < toDateTime64('{t1_s}', 3, 'UTC')
    GROUP BY series_key, hr
    ORDER BY series_key, hr
    """
    weather_rows, q4_ms = ch_query(weather_sql)
    air_by_loc: dict[str, list[float | None]] = {k: [None] * total_n for k in weather_keys}
    air_fcst_by_loc: dict[str, list[float | None]] = {k: [None] * total_n for k in weather_keys}
    for r in weather_rows:
        idx = ts_to_idx.get(r["hr"])
        sk = r["series_key"]
        if idx is not None and sk in air_by_loc:
            if r.get("air_c") is not None and math.isfinite(float(r["air_c"])):
                air_by_loc[sk][idx] = float(r["air_c"])
            if r.get("air_fcst_d1_c") is not None and math.isfinite(float(r["air_fcst_d1_c"])):
                air_fcst_by_loc[sk][idx] = float(r["air_fcst_d1_c"])

    # 5. Real REMIT nuclear notices & official EDF thermal limits from ClickHouse
    remit_sql = f"""
    SELECT
        series_key AS notice_id,
        ifNull(formatDateTime(issued_at, '%Y-%m-%dT%H:%i:%SZ'), '') AS issued_at_utc,
        ifNull(formatDateTime(observed_at, '%Y-%m-%dT%H:%i:%SZ'), '') AS start_at_utc,
        JSONExtractString(payload, 'nom') AS unit_name,
        JSONExtractString(payload, 'cause') AS cause,
        JSONExtractFloat(payload, 'puissance_maximale_mw') AS max_mw,
        JSONExtractFloat(payload, 'puissance_disponible_mw') AS avail_mw
    FROM source_records
    WHERE source = 'edf_remit_history'
      AND JSONExtractString(payload, 'filiere') = 'Nucléaire'
      AND observed_at >= toDateTime64('{t0_s}', 3, 'UTC')
      AND observed_at < toDateTime64('{t1_s}', 3, 'UTC')
      AND (
        lower(JSONExtractString(payload, 'nom')) LIKE '%golfech%'
        OR lower(JSONExtractString(payload, 'nom')) LIKE '%laurent%'
        OR lower(JSONExtractString(payload, 'nom')) LIKE '%tricastin%'
      )
    ORDER BY observed_at DESC
    LIMIT 24
    """
    remit_rows, q5_ms = ch_query(remit_sql)

    limits_sql = """
    SELECT DISTINCT
        JSONExtractString(payload, 'centrale') AS centrale,
        JSONExtractString(payload, 'fleuve_riviere') AS fleuve,
        JSONExtractString(payload, 't_aval_c_temperature_du_fleuve_mesuree_a_la_station_aval') AS max_t_down,
        JSONExtractString(payload, 'difference_de_temperature_autorisee_c_echauffement_journalier_du_fleuve_autorise') AS max_dt
    FROM source_records
    WHERE source = 'edf_thermal_limits'
      AND (
        lower(JSONExtractString(payload, 'centrale')) LIKE '%golfech%'
        OR lower(JSONExtractString(payload, 'centrale')) LIKE '%laurent%'
        OR lower(JSONExtractString(payload, 'centrale')) LIKE '%tricastin%'
      )
    LIMIT 15
    """
    limits_rows, q6_ms = ch_query(limits_sql)

    # Assemble clean scenario structure matching frontend `scenarioData`
    hours_out = []
    # French installed nuclear capacity ~ 61.37 GW -> offline estimate = max(6 GW, 61370 - actual_nuclear_mw)
    for h, dt in enumerate(grid_dts):
        is_wknd = dt.weekday() >= 5
        is_jul14 = dt.month == 7 and dt.day == 14
        offline_mw = max(6000, round(61370.0 - nuc_vals[h]))
        hours_out.append(
            {
                "h": h,
                "iso": dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "label": _format_fr(dt, False),
                "shortLabel": _format_fr(dt, True),
                "hourOfDay": dt.hour,
                "isWeekend": is_wknd,
                "isJuly14": is_jul14,
                "demandMw": round(dem_vals[h]),
                "nuclearMw": round(nuc_vals[h]),
                "priceEur": round(pr_vals[h], 1),
                "offlineNuclearMw": offline_mw,
            }
        )

    plants_out: dict[str, list[dict[str, float]]] = {}
    for pk, st in sc["stations"].items():
        spec = PLANTS[pk]
        t_filled = _ffill_bfill(temp_by_station[st["temp"]], 25.0)
        a_filled = _ffill_bfill(air_by_loc[st["weather"]], 30.0)
        af_filled = _ffill_bfill(air_fcst_by_loc[st["weather"]], 30.0)
        fmap = flow_day_map[st["flow"]]
        f_raw: list[float | None] = [fmap.get(dt.strftime("%Y-%m-%d")) for dt in grid_dts]
        f_filled = _ffill_bfill(f_raw, spec.vigilance_flow_m3s)

        plants_out[pk] = [
            {
                "airTempC": round(a_filled[h], 1),
                "airFcstD1C": round(af_filled[h], 1),
                "tUp": round(t_filled[h], 2),
                "flowM3s": round(f_filled[h], 1),
            }
            for h in range(total_n)
        ]

    total_ms = round((time.perf_counter() - t_start) * 1000.0, 1)
    result = {
        "source": "clickhouse_live",
        "query_latency_ms": total_ms,
        "query_breakdown_ms": {
            "grid_epex": q1_ms,
            "river_temp": q2_ms,
            "river_flow": q3_ms,
            "open_meteo": q4_ms,
            "remit": q5_ms,
            "edf_limits": q6_ms,
        },
        "meta": {
            "id": sc["id"],
            "label": sc["label"],
            "startIso": sc["start_iso"],
            "totalHours": sc["hours"],
            "defaultHour": sc["default_hour"],
            "defaultPlant": sc["default_plant"],
            "landmarks": sc["landmarks"],
            "stations": sc["stations"],
        },
        "hours": hours_out,
        "plants": plants_out,
        "remit_notices": remit_rows,
        "edf_thermal_limits": limits_rows,
    }
    _SCENARIO_CACHE[scenario_id] = result
    return result


def _parse_forecast_steps(raw_steps: list[dict[str, Any]]) -> list[ForecastStep]:
    return [
        ForecastStep(
            step=int(item.get("step", i + 1)),
            h=int(item.get("h", i + 1)),
            temp_q10=float(item["temp_q10"]),
            temp_q50=float(item["temp_q50"]),
            temp_q90=float(item["temp_q90"]),
            flow_q10=float(item["flow_q10"]),
            flow_q50=float(item["flow_q50"]),
            flow_q90=float(item["flow_q90"]),
            price_q50=float(item.get("price_q50", 280.0)),
            air_temp_c=float(item.get("air_temp_c", 32.0)),
            price_q10=float(item["price_q10"]) if item.get("price_q10") is not None else None,
            price_q90=float(item["price_q90"]) if item.get("price_q90") is not None else None,
            timestamp=item.get("timestamp"),
        )
        for i, item in enumerate(raw_steps)
    ]


def _parse_orders(raw_orders: list[dict[str, Any]]) -> list[PowerOrder]:
    return [
        PowerOrder(
            exec_h=int(o["exec_h"]),
            target_pct=float(o["target_pct"]),
            booked_at_h=int(o["booked_at_h"]),
            source=str(o.get("source", "Operator")),
        )
        for o in raw_orders
    ]


# ===== ROUTES =====
@app.route("/")
def index() -> Any:
    return send_from_directory(UI_DIR, "index.html")


@app.route("/api/health")
def api_health() -> Any:
    ch_ok = False
    ch_rows = 0
    ch_latency_ms = None
    ch_error = None
    cfg = _ch_config()
    if cfg:
        try:
            rows, ch_latency_ms = ch_query(
                "SELECT sum(total_rows) AS total_rows FROM system.tables WHERE database = currentDatabase()",
                timeout=8,
            )
            ch_ok = True
            ch_rows = int(rows[0]["total_rows"]) if rows else 0
        except Exception as err:
            ch_error = str(err)

    return jsonify(
        {
            "status": "ok",
            "engine": "heatwave.physics",
            "plants_loaded": list(PLANTS.keys()),
            "clickhouse": {
                "configured": bool(cfg),
                "connected": ch_ok,
                "host": cfg["host"] if cfg else None,
                "database": cfg["database"] if cfg else None,
                "total_rows": ch_rows,
                "latency_ms": ch_latency_ms,
                "error": ch_error,
            },
            "integrations": {
                "clickhouse_configured": bool(cfg),
                "mistral_configured": bool(os.getenv("MISTRAL_API_KEY")),
                "langfuse_configured": bool(os.getenv("LANGFUSE_SECRET_KEY")),
            },
            "server_time_utc": datetime.now(UTC).isoformat(),
        }
    )


@app.route("/api/plants")
def api_plants() -> Any:
    payload = {}
    for key, spec in PLANTS.items():
        d = asdict(spec)
        d["min_site_continuous_pct"] = spec.min_site_continuous_pct
        payload[key] = d
    return jsonify(payload)


@app.route("/api/scenario/<scenario_id>")
def api_scenario(scenario_id: str) -> Any:
    if scenario_id not in SCENARIO_DEFS:
        return jsonify({"error": f"Unknown scenario: {scenario_id}"}), 404
    try:
        data = fetch_scenario_from_clickhouse(scenario_id)
        return jsonify(data)
    except Exception as err:
        return jsonify({"error": str(err), "source": "clickhouse_error"}), 502


@app.route("/api/clickhouse/stats")
def api_ch_stats() -> Any:
    try:
        tables, lat1 = ch_query(
            "SELECT name, engine, total_rows FROM system.tables WHERE database = currentDatabase() ORDER BY total_rows DESC"
        )
        sources, lat2 = ch_query(
            "SELECT source, count() AS rows, min(observed_at) AS min_at, max(observed_at) AS max_at "
            "FROM source_records GROUP BY source ORDER BY rows DESC"
        )
        return jsonify({"tables": tables, "sources": sources, "latency_ms": round(lat1 + lat2, 1)})
    except Exception as err:
        return jsonify({"error": str(err)}), 502


@app.route("/api/sql", methods=["POST"])
def api_sql() -> Any:
    """Execute a safe read-only SELECT query against ClickHouse Cloud for the SQL Inspector."""
    body = request.get_json(force=True)
    sql = str(body.get("sql", "")).strip()
    if not sql:
        return jsonify({"error": "Empty SQL query"}), 400
    head = sql.lstrip("(\n\r\t ").upper()
    if not (head.startswith("SELECT") or head.startswith("WITH")):
        return jsonify({"error": "Only read-only SELECT/WITH queries are allowed"}), 403
    try:
        rows, latency_ms = ch_query(sql, timeout=20)
        return jsonify({"rows": rows[:50], "row_count": len(rows), "latency_ms": latency_ms})
    except Exception as err:
        return jsonify({"error": str(err)}), 400


@app.route("/api/evaluate", methods=["POST"])
def api_evaluate() -> Any:
    """Run deterministic `heatwave.physics` optimization & optional counterfactual evaluation."""
    data = request.get_json(force=True)
    plant_key = str(data.get("plant_key", "golfech"))
    if plant_key not in PLANTS:
        return jsonify({"error": f"Unknown plant_key: {plant_key}"}), 400

    plant = PLANTS[plant_key]
    cur_idx = int(data.get("cur_idx", 0))
    cur_elec_pct = float(data.get("cur_elec_pct", 95.0))
    cur_therm_pct = float(data.get("cur_therm_pct", 95.0))
    cur_delay_h = int(data.get("cur_delay_h", 0))
    cur_target_pct = float(data.get("cur_target_pct", 100.0))
    orders = _parse_orders(data.get("scheduled_orders", []))
    forecast = _parse_forecast_steps(data.get("forecast", []))

    if not forecast:
        return jsonify({"error": "Empty forecast array"}), 400

    opt = find_optimal_schedule(
        cur_idx=cur_idx,
        forecast=forecast,
        cur_elec_pct=cur_elec_pct,
        cur_therm_pct=cur_therm_pct,
        cur_delay_h=cur_delay_h,
        cur_target_pct=cur_target_pct,
        scheduled_orders=orders,
        plant=plant,
        max_acceptable_risk_pct=int(data.get("max_acceptable_risk_pct", 22)),
    )

    active_orders = [o for o in orders if o.exec_h >= cur_idx]
    eval_cur = evaluate_scheduled_plan(
        cur_idx=cur_idx,
        forecast=forecast,
        cur_elec_pct=cur_elec_pct,
        cur_therm_pct=cur_therm_pct,
        cur_delay_h=cur_delay_h,
        cur_target_pct=cur_target_pct,
        orders=active_orders,
        plant=plant,
        label="Plan actuel",
        power_pct=cur_target_pct,
        lead_hours=0,
    )
    opt["current_trajectory"] = [asdict(pt) for pt in eval_cur.trajectory]
    for rec_pt, cur_pt in zip(opt.get("recommended_trajectory", []), opt["current_trajectory"]):
        rec_pt.setdefault("max_cap_pct", cur_pt["max_cap_pct"])

    custom_order = data.get("custom_order")
    if custom_order is not None:
        lead_h = int(custom_order.get("lead_hours", 12))
        target_pct = float(custom_order.get("target_pct", 70.0))
        ord_new = PowerOrder(
            exec_h=cur_idx + lead_h,
            target_pct=target_pct,
            booked_at_h=cur_idx,
            source="Operator",
        )
        ev_custom = evaluate_scheduled_plan(
            cur_idx=cur_idx,
            forecast=forecast,
            cur_elec_pct=cur_elec_pct,
            cur_therm_pct=cur_therm_pct,
            cur_delay_h=cur_delay_h,
            cur_target_pct=cur_target_pct,
            orders=merge_order_into_schedule(active_orders, ord_new),
            plant=plant,
            label=f"Manuel {int(target_pct)}% à H+{lead_h}h",
            power_pct=target_pct,
            lead_hours=lead_h,
        )
        opt["custom_evaluation"] = {
            "summary": ev_custom.to_summary_dict(),
            "trajectory": [asdict(pt) for pt in ev_custom.trajectory],
        }

    water_t = float(data.get("cur_water_temp_c", forecast[0].temp_q50))
    air_t = float(data.get("cur_air_temp_c", forecast[0].air_temp_c))
    flow_q = float(data.get("cur_flow_m3s", forecast[0].flow_q50))
    opt["instant"] = {
        "carnot_max_pct": compute_carnot_max_pct(water_t, air_t),
        "delta_t_c": round(compute_delta_t(cur_therm_pct, flow_q, air_t, plant), 2),
        "max_delta_t_c": plant.max_delta_t_for_flow(flow_q),
    }
    return jsonify(opt)


@app.route("/api/decisions", methods=["GET", "POST"])
def api_decisions() -> Any:
    if request.method == "GET":
        return jsonify({"decisions": _SESSION_DECISIONS})

    entry = request.get_json(force=True)
    entry.setdefault("created_at", datetime.now(UTC).isoformat())
    _SESSION_DECISIONS.insert(0, entry)
    return jsonify({"status": "saved", "count": len(_SESSION_DECISIONS), "decision": entry}), 201


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the Project Heatwave Control Room UI server.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    args = parser.parse_args()
    print(f"Project Heatwave Control Room -> http://{args.host}:{args.port}", flush=True)
    app.run(host=args.host, port=args.port, debug=False)


if __name__ == "__main__":
    main()

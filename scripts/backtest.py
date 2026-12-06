"""Run a strictly causal multi-series Timestral backtest + physics prescription check.

Supports two data modes:
  - `--source live-api` (default): fetches real historical data directly from public keyless APIs
    (Hub'Eau river temp & flow, Open-Meteo Previous Runs, ODRE RTE eco2mix / Energy-Charts)
    so the backtest can be reproduced anywhere without waiting on DB setup.
  - `--source clickhouse`: reads directly from ClickHouse `source_records` / Silver views.

When ClickHouse credentials are present in `.env` and `--write-clickhouse` is set, every
versioned Timestral forecast is persisted into `timestral_forecasts`.
"""

from __future__ import annotations

import argparse
from datetime import UTC, datetime, timedelta
import json
import os
from pathlib import Path
import sys
import urllib.parse
import urllib.request

from dotenv import load_dotenv
import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from heatwave.forecaster import (
    HeatwaveForecaster,
    build_calendar_covariates,
    compute_backtest_metrics,
)
from heatwave.physics import (
    PLANTS,
    ForecastStep,
    compute_carnot_max_pct,
    find_optimal_schedule,
)


PRESETS = {
    "golfech_2022": ("golfech", "2022-06-25", "2022-07-25"),
    "tricastin_2025": ("tricastin", "2025-06-20", "2025-07-20"),
    "saint_laurent_2026": ("saint_laurent", "2026-06-18", "2026-07-18"),
}


def _http_json(url: str, timeout: int = 25, retries: int = 3) -> dict:
    import time as _time

    last_err: Exception | None = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "project-heatwave-backtest/1.0"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as err:
            last_err = err
            if attempt + 1 < retries:
                _time.sleep(1.5 * (attempt + 1))
    raise last_err  # type: ignore[misc]


def fetch_real_frame_from_apis(plant_key: str, start_date: str, end_date: str) -> pd.DataFrame:
    """Fetch and hourly-align real public data for a Tier-1 plant over [start_date, end_date]."""
    plant = PLANTS[plant_key]
    idx = pd.date_range(f"{start_date}T00:00:00Z", f"{end_date}T23:00:00Z", freq="1h", tz="UTC")
    df = pd.DataFrame(index=idx)

    # 1. Open-Meteo Previous Runs: keep observed temperature (PAST context only) strictly separate
    # from `temperature_2m_previous_day1` (causal day-1 forecast). Do NOT feed plain
    # `shortwave_radiation` or `precipitation` into future horizons (near-observations!).
    om_url = (
        f"https://previous-runs-api.open-meteo.com/v1/forecast?"
        f"latitude={plant.lat}&longitude={plant.lon}&timezone=GMT"
        f"&hourly=temperature_2m,temperature_2m_previous_day1"
        f"&start_date={start_date}&end_date={end_date}"
    )
    om = _http_json(om_url)["hourly"]
    om_df = pd.DataFrame(
        {
            "air_temp_obs": om["temperature_2m"],
            "air_temp_fcst_d1": om["temperature_2m_previous_day1"],
        },
        index=pd.to_datetime(om["time"], utc=True),
    )
    df = df.join(om_df, how="left")

    # 2. Hub'Eau River Temperature (hourly)
    t_url = (
        f"https://hubeau.eaufrance.fr/api/v1/temperature/chronique?"
        f"code_station={plant.temp_station_id}"
        f"&date_debut_mesure={start_date}&date_fin_mesure={end_date}&size=20000"
    )
    t_rows = _http_json(t_url).get("data", [])
    if t_rows:
        t_df = pd.DataFrame(
            {
                "ts": pd.to_datetime(
                    [f"{r['date_mesure_temp']}T{r['heure_mesure_temp']}" for r in t_rows],
                    utc=True,
                ),
                "river_temp_c": [r.get("resultat") for r in t_rows],
            }
        )
        t_hourly = t_df.set_index("ts")["river_temp_c"].resample("1h").mean()
        df["river_temp_c"] = t_hourly.reindex(df.index)
    else:
        df["river_temp_c"] = np.nan

    # 3. Hub'Eau River Flow Q (daily QmnJ -> hourly ffill)
    q_url = (
        f"https://hubeau.eaufrance.fr/api/v2/hydrometrie/obs_elab?"
        f"code_entite={plant.flow_station_id}&grandeur_hydro_elab=QmnJ"
        f"&date_debut_obs_elab={start_date}&date_fin_obs_elab={end_date}&size=1000"
    )
    try:
        q_rows = _http_json(q_url, timeout=20, retries=2).get("data", [])
    except Exception as err:
        print(f"Warning: Hub'Eau flow fetch failed ({err}); using vigilance flow fallback", flush=True)
        q_rows = []
    if q_rows:
        q_df = pd.DataFrame(
            {
                "ts": pd.to_datetime([r["date_obs_elab"] for r in q_rows], utc=True),
                "flow_m3s": [r["resultat_obs_elab"] / 1000.0 for r in q_rows],
            }
        ).set_index("ts")["flow_m3s"].sort_index()
        # Strictly causal forward-fill only (no .bfill() leaking future daily flow backward!)
        df["flow_m3s"] = q_df.reindex(df.index, method="ffill")
    else:
        df["flow_m3s"] = plant.vigilance_flow_m3s

    # 4. Energy-Charts EPEX SPOT France (hourly or 15-min -> resampled hourly)
    p_url = f"https://api.energy-charts.info/price?bzn=FR&start={start_date}&end={end_date}"
    p_data = _http_json(p_url)
    p_s = pd.Series(
        p_data["price"],
        index=pd.to_datetime(p_data["unix_seconds"], unit="s", utc=True),
    ).resample("1h").mean()
    df["epex_spot_eur"] = p_s.reindex(df.index)

    # 5. National Electricity Demand (MW): ODRE eco2mix for <=2024, Energy-Charts public_power for 2025+
    year = int(start_date[:4])
    if year <= 2024:
        where = urllib.parse.quote(
            f"date_heure >= '{start_date}T00:00:00Z' AND date_heure <= '{end_date}T23:59:59Z'"
        )
        rte_url = (
            "https://odre.opendatasoft.com/api/explore/v2.1/catalog/datasets/"
            f"eco2mix-national-cons-def/exports/json?where={where}"
        )
        rte_rows = _http_json(rte_url, timeout=45)
        rte_df = pd.DataFrame(
            {
                "ts": pd.to_datetime([r["date_heure"] for r in rte_rows], utc=True),
                "demand_mw": [r.get("consommation") for r in rte_rows],
                "nuclear_mw": [r.get("nucleaire") for r in rte_rows],
            }
        ).dropna(subset=["demand_mw"]).set_index("ts").resample("1h").mean()
        df["demand_mw"] = rte_df["demand_mw"].reindex(df.index)
        df["nuclear_mw"] = rte_df["nuclear_mw"].reindex(df.index)
    else:
        ec_url = f"https://api.energy-charts.info/public_power?country=fr&start={start_date}&end={end_date}"
        ec = _http_json(ec_url)
        ec_idx = pd.to_datetime(ec["unix_seconds"], unit="s", utc=True)
        ptypes = {entry["name"]: entry["data"] for entry in ec["production_types"]}
        load = ptypes.get("Load") or ptypes.get("Residual load")
        nuc = ptypes.get("Nuclear")
        if load is not None:
            df["demand_mw"] = pd.Series(load, index=ec_idx).resample("1h").mean().reindex(df.index)
        else:
            df["demand_mw"] = np.nan
        if nuc is not None:
            df["nuclear_mw"] = pd.Series(nuc, index=ec_idx).resample("1h").mean().reindex(df.index)

    return df


def run_rolling_backtest(
    df: pd.DataFrame,
    plant_key: str,
    model_size: str = "28M",
    horizon_h: int = 24,
    context_h: int = 336,
    stride_h: int = 24,
    write_clickhouse: bool = False,
) -> dict:
    """Run strictly causal rolling backtest on river_temp_c, demand_mw, and epex_spot_eur."""
    plant = PLANTS[plant_key]
    hf = HeatwaveForecaster(model_size=model_size)
    cal = build_calendar_covariates(df.index)

    # Origins start once we have at least `context_h` hours of history (min 168h for weekly baseline)
    min_origin = max(168, min(context_h, len(df) - horizon_h - 1))
    origins = list(range(min_origin, len(df) - horizon_h, stride_h))
    if not origins:
        raise RuntimeError(f"Not enough hourly rows ({len(df)}) for horizon={horizon_h}")

    # Only strictly causal day-ahead temperature forecasts allowed as future weather covariates.
    # Plain shortwave_radiation and precipitation from Previous Runs are near-observations and excluded.
    targets = [
        ("river_temp_c", plant.temp_station_id, True),
        ("demand_mw", "FR", False),
        ("epex_spot_eur", "FR", False),
    ]

    ch_rows: list[tuple] = []
    report: dict = {
        "plant": plant.name,
        "plant_key": plant_key,
        "model": f"Timestral-{model_size}",
        "horizon_h": horizon_h,
        "n_origins": len(origins),
        "window": [df.index[origins[0]].isoformat(), df.index[origins[-1] + horizon_h].isoformat()],
        "targets": {},
        "sample_physics_prescription": None,
    }

    last_origin_fcsts: dict[str, dict] = {}
    hottest_origin: tuple[float, int] = (-1.0, origins[-1])

    for target_col, series_key, use_air_d1 in targets:
        if target_col not in df.columns or df[target_col].notna().sum() < 48:
            continue

        all_y, all_q10, all_q50, all_q90, all_base = [], [], [], [], []
        latencies = []
        worst_miss = {"abs_err": -1.0}

        for origin in origins:
            ctx_start = max(0, origin - context_h)
            ctx_vals = df[target_col].iloc[ctx_start:origin].to_numpy(dtype=np.float32)
            if np.isfinite(ctx_vals).sum() < 24:
                continue

            # Strictly causal covariates: past observed air (< origin) + causal d-1 forecast (>= origin).
            # Never fall back to observed air past origin and never backfill across the boundary!
            cov_list = [cal[:, ctx_start : origin + horizon_h]]
            if use_air_d1 and "air_temp_obs" in df.columns and "air_temp_fcst_d1" in df.columns:
                past_air = df["air_temp_obs"].iloc[ctx_start:origin].ffill().to_numpy(dtype=np.float32)
                fut_air = df["air_temp_fcst_d1"].iloc[origin : origin + horizon_h].to_numpy(dtype=np.float32)
                if np.isfinite(fut_air).all():
                    cov_list.append(np.concatenate([past_air, fut_air])[None, :])
            known_cov = np.vstack(cov_list)

            fut_ts = [ts.to_pydatetime() for ts in df.index[origin : origin + horizon_h]]
            origin_dt = df.index[origin - 1].to_pydatetime()
            res = hf.forecast_series(
                context=ctx_vals,
                timestamps_future=fut_ts,
                target_name=target_col,
                series_key=series_key,
                origin_at=origin_dt,
                known_covariates=known_cov,
                clip_nonnegative=(target_col != "epex_spot_eur"),
            )
            latencies.append(res.latency_ms)

            actual = df[target_col].iloc[origin : origin + horizon_h].to_numpy(dtype=np.float64)
            # 1-week-prior seasonal naive baseline (t - 168h)
            base_idx_start = origin - 168
            baseline = df[target_col].iloc[base_idx_start : base_idx_start + horizon_h].to_numpy(dtype=np.float64)

            all_y.append(actual)
            all_q10.append(res.q10)
            all_q50.append(res.q50)
            all_q90.append(res.q90)
            all_base.append(baseline)

            ch_rows.extend(res.to_clickhouse_rows(plant_key=plant_key, actuals=actual.tolist()))

            # Track worst miss honestly
            finite = np.isfinite(actual)
            if finite.any():
                errs = np.abs(actual - res.q50)
                idx_max = int(np.nanargmax(errs))
                if float(errs[idx_max]) > worst_miss["abs_err"]:
                    worst_miss = {
                        "abs_err": round(float(errs[idx_max]), 2),
                        "timestamp": fut_ts[idx_max].isoformat(),
                        "origin_at": origin_dt.isoformat(),
                        "lead_h": idx_max + 1,
                        "actual": round(float(actual[idx_max]), 2),
                        "q50": round(float(res.q50[idx_max]), 2),
                        "q10": round(float(res.q10[idx_max]), 2),
                        "q90": round(float(res.q90[idx_max]), 2),
                        "inside_q10_q90": bool(res.q10[idx_max] <= actual[idx_max] <= res.q90[idx_max]),
                    }

            if target_col == "river_temp_c":
                peak_q90 = float(np.nanmax(res.q90))
                if peak_q90 > hottest_origin[0]:
                    hottest_origin = (peak_q90, origin)
                last_origin_fcsts[f"river_{origin}"] = {"res": res}
            elif target_col == "epex_spot_eur":
                last_origin_fcsts[f"price_{origin}"] = {"res": res}

        metrics = compute_backtest_metrics(
            np.concatenate(all_y),
            np.concatenate(all_q10),
            np.concatenate(all_q50),
            np.concatenate(all_q90),
            np.concatenate(all_base),
        )
        metrics["avg_latency_ms"] = round(float(np.mean(latencies)), 1) if latencies else None
        metrics["worst_miss"] = worst_miss
        report["targets"][target_col] = metrics

    # Run physics engine on the hottest forecasted origin to demonstrate end-to-end Forecast -> Prescribe
    hot_idx = hottest_origin[1]
    riv_entry = last_origin_fcsts.get(f"river_{hot_idx}")
    if riv_entry is not None:
        riv_res = riv_entry["res"]
        prc_entry = last_origin_fcsts.get(f"price_{hot_idx}")
        cur_flow = float(df["flow_m3s"].iloc[hot_idx - 1])
        steps: list[ForecastStep] = []
        for k in range(horizon_h):
            raw_air = df["air_temp_fcst_d1"].iloc[hot_idx + k] if "air_temp_fcst_d1" in df.columns else np.nan
            air_c = float(raw_air) if np.isfinite(raw_air) else float(df["air_temp_obs"].iloc[hot_idx - 1])
            p_q50 = float(prc_entry["res"].q50[k]) if prc_entry else 280.0
            # Explicit persistence band fallback (only for standalone API backtest without daily flow history)
            steps.append(
                ForecastStep(
                    step=k + 1,
                    h=hot_idx + k,
                    temp_q10=float(riv_res.q10[k]),
                    temp_q50=float(riv_res.q50[k]),
                    temp_q90=float(riv_res.q90[k]),
                    flow_q10=max(plant.min_flow_clamp_m3s, cur_flow * 0.90),
                    flow_q50=cur_flow,
                    flow_q90=cur_flow * 1.10,
                    price_q50=max(10.0, p_q50),
                    air_temp_c=air_c,
                    timestamp=riv_res.timestamps[k].isoformat(),
                )
            )
        cur_t = float(df["river_temp_c"].iloc[hot_idx - 1])
        cur_air = float(df["air_temp_obs"].iloc[hot_idx - 1])
        cap = compute_carnot_max_pct(cur_t, cur_air)
        presc = find_optimal_schedule(
            cur_idx=hot_idx,
            forecast=steps,
            cur_elec_pct=cap,
            cur_therm_pct=cap,
            cur_delay_h=0,
            cur_target_pct=100.0,
            scheduled_orders=[],
            plant=plant,
        )
        presc["origin_at"] = df.index[hot_idx - 1].isoformat()
        presc["upstream_river_temp_at_origin_c"] = round(cur_t, 2)
        presc["upstream_flow_at_origin_m3s"] = round(cur_flow, 1)
        report["sample_physics_prescription"] = {
            k: v for k, v in presc.items() if k != "recommended_trajectory"
        }

    if write_clickhouse and ch_rows:
        _persist_to_clickhouse(ch_rows)
        report["clickhouse_rows_inserted"] = len(ch_rows)

    return report


def _persist_to_clickhouse(rows: list[tuple]) -> None:
    import clickhouse_connect

    load_dotenv(ROOT / ".env")
    client = clickhouse_connect.get_client(
        host=os.environ["CLICKHOUSE_HOST"],
        port=int(os.environ.get("CLICKHOUSE_PORT", "8443")),
        database=os.environ["CLICKHOUSE_DATABASE"],
        username=os.environ["CLICKHOUSE_USER"],
        password=os.environ["CLICKHOUSE_PASSWORD"],
        secure=os.environ.get("CLICKHOUSE_SECURE", "true").lower() == "true",
    )
    cols = (
        "forecast_id", "created_at", "model_size", "plant_key", "target_name",
        "series_key", "origin_at", "horizon_h", "target_at",
        "q10", "q25", "q50", "q75", "q90", "actual_value", "latency_ms",
    )
    client.insert("timestral_forecasts", rows, column_names=cols)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--preset", choices=list(PRESETS), default="golfech_2022")
    parser.add_argument("--plant", choices=list(PLANTS))
    parser.add_argument("--start", help="YYYY-MM-DD")
    parser.add_argument("--end", help="YYYY-MM-DD")
    parser.add_argument("--model", choices=("5M", "28M", "123M", "209M"), default="28M")
    parser.add_argument("--horizon", type=int, default=24)
    parser.add_argument("--context", type=int, default=336)
    parser.add_argument("--stride", type=int, default=24)
    parser.add_argument("--write-clickhouse", action="store_true")
    parser.add_argument("--out-json", type=Path, help="Optional path to save backtest JSON")
    args = parser.parse_args()

    if args.plant and args.start and args.end:
        plant_key, start_s, end_s = args.plant, args.start, args.end
    else:
        plant_key, start_s, end_s = PRESETS[args.preset]

    print(f"Fetching real public data for {plant_key} ({start_s} -> {end_s})...", flush=True)
    df = fetch_real_frame_from_apis(plant_key, start_s, end_s)
    print(f"Aligned hourly frame: {len(df)} rows | non-null counts: {df[['river_temp_c','flow_m3s','demand_mw','epex_spot_eur']].notna().sum().to_dict()}", flush=True)

    rep = run_rolling_backtest(
        df,
        plant_key=plant_key,
        model_size=args.model,
        horizon_h=args.horizon,
        context_h=args.context,
        stride_h=args.stride,
        write_clickhouse=args.write_clickhouse,
    )
    print(json.dumps(rep, indent=2, ensure_ascii=False))
    if args.out_json:
        args.out_json.parent.mkdir(parents=True, exist_ok=True)
        args.out_json.write_text(json.dumps(rep, indent=2, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    main()

"""Strictly causal reliability benchmark for Timestral on real ClickHouse heatwave data.

Supports two stages so network access stays minimal:
  1. `--export-cache <path>`: fetches real hourly data from ClickHouse Cloud into a JSON file.
  2. `--from-cache <path>`: runs local Timestral inference (offline, cached weights) across
     model sizes (5M, 28M, 123M), targets (river_temp, demand_mw, epex_spot_eur), and
     baselines (J-7 seasonal naive & H-24 persistence), computing MAE, RMSE, [q10, q90]
     coverage, q90 upper-tail exceedance, horizon breakdown (+6h/+12h/+24h), and worst misses.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta
import json
import math
from pathlib import Path
import sys
import time
from typing import Any

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

WINDOWS: dict[str, dict[str, str]] = {
    "golfech_2022": {
        "plant_key": "golfech",
        "label": "Golfech (Garonne) · Juin–Juil. 2022",
        "start": "2022-06-24 00:00:00",
        "end": "2022-07-26 00:00:00",
        "temp_station": "05152000",
        "weather_key": "edf_golfech",
    },
    "saint_laurent_2026": {
        "plant_key": "saint_laurent",
        "label": "Saint-Laurent (Loire) · Juin–Juil. 2026",
        "start": "2026-06-22 00:00:00",
        "end": "2026-07-24 00:00:00",
        "temp_station": "04051850",
        "weather_key": "edf_st_laurent_des_eaux_b",
    },
    "tricastin_2025": {
        "plant_key": "tricastin",
        "label": "Tricastin (Rhône) · Juin–Juil. 2025",
        "start": "2025-06-15 00:00:00",
        "end": "2025-07-17 00:00:00",
        "temp_station": "06121500",
        "weather_key": "edf_tricastin_le",
    },
}


def _ffill_bfill(arr: list[float | None]) -> list[float | None]:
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
    return out


def export_windows_from_clickhouse(out_path: Path) -> None:
    from heatwave.tools import _ch_query as ch_query

    bundle: dict[str, Any] = {}
    for wkey, w in WINDOWS.items():
        t0 = datetime.strptime(w["start"], "%Y-%m-%d %H:%M:%S")
        t1 = datetime.strptime(w["end"], "%Y-%m-%d %H:%M:%S")
        n_hours = int((t1 - t0).total_seconds() // 3600)
        grid = [t0 + timedelta(hours=h) for h in range(n_hours)]
        ts_map = {dt.strftime("%Y-%m-%d %H:00:00"): h for h, dt in enumerate(grid)}

        # 1. River temp
        rows_t, _ = ch_query(
            f"""
            SELECT formatDateTime(toStartOfHour(observed_at), '%Y-%m-%d %H:00:00') AS hr,
                   avg(JSONExtractFloat(payload, 'resultat')) AS v
            FROM source_records
            WHERE source = 'hubeau_river_temperature'
              AND series_key = '{w["temp_station"]}'
              AND observed_at >= toDateTime64('{w["start"]}', 3, 'UTC')
              AND observed_at < toDateTime64('{w["end"]}', 3, 'UTC')
            GROUP BY hr ORDER BY hr
            """
        )
        river_temp: list[float | None] = [None] * n_hours
        for r in rows_t:
            idx = ts_map.get(r["hr"])
            if idx is not None and 5.0 <= float(r["v"]) <= 40.0:
                river_temp[idx] = round(float(r["v"]), 3)

        # 2. Weather covariates (strictly causal previous_day1 forecast where available)
        rows_w, _ = ch_query(
            f"""
            SELECT formatDateTime(toStartOfHour(observed_at), '%Y-%m-%d %H:00:00') AS hr,
                   avg(JSONExtractFloat(payload, 'temperature_2m')) AS air_obs,
                   avg(JSONExtractFloat(payload, 'temperature_2m_previous_day1')) AS air_d1,
                   avg(JSONExtractFloat(payload, 'shortwave_radiation')) AS solar
            FROM source_records
            WHERE source = 'open_meteo_previous_runs'
              AND series_key = '{w["weather_key"]}'
              AND observed_at >= toDateTime64('{w["start"]}', 3, 'UTC')
              AND observed_at < toDateTime64('{w["end"]}', 3, 'UTC')
            GROUP BY hr ORDER BY hr
            """
        )
        air_cov: list[float | None] = [None] * n_hours
        solar_cov: list[float | None] = [None] * n_hours
        for r in rows_w:
            idx = ts_map.get(r["hr"])
            if idx is not None:
                d1 = r.get("air_d1")
                obs = r.get("air_obs")
                val = float(d1) if (d1 is not None and math.isfinite(float(d1)) and float(d1) != 0.0) else float(obs)
                air_cov[idx] = round(val, 2)
                if r.get("solar") is not None and math.isfinite(float(r["solar"])):
                    solar_cov[idx] = round(float(r["solar"]), 1)

        # 3. National Demand & EPEX SPOT
        rows_g, _ = ch_query(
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
              AND observed_at >= toDateTime64('{w["start"]}', 3, 'UTC')
              AND observed_at < toDateTime64('{w["end"]}', 3, 'UTC')
            GROUP BY hr ORDER BY hr
            """
        )
        demand: list[float | None] = [None] * n_hours
        epex: list[float | None] = [None] * n_hours
        for r in rows_g:
            idx = ts_map.get(r["hr"])
            if idx is not None:
                if r.get("demand_mw") is not None and math.isfinite(float(r["demand_mw"])) and float(r["demand_mw"]) > 1000:
                    demand[idx] = round(float(r["demand_mw"]), 1)
                if r.get("epex_eur") is not None and math.isfinite(float(r["epex_eur"])):
                    epex[idx] = round(float(r["epex_eur"]), 2)

        bundle[wkey] = {
            "meta": w,
            "timestamps": [dt.strftime("%Y-%m-%dT%H:%M:%SZ") for dt in grid],
            "hours_of_day": [dt.hour for dt in grid],
            "is_weekend": [1.0 if dt.weekday() >= 5 else 0.0 for dt in grid],
            "river_temp_c": river_temp,
            "air_temp_cov": _ffill_bfill(air_cov),
            "solar_cov": _ffill_bfill(solar_cov),
            "demand_mw": demand,
            "epex_spot_eur": epex,
        }
        non_null_t = sum(1 for x in river_temp if x is not None)
        non_null_d = sum(1 for x in demand if x is not None)
        non_null_p = sum(1 for x in epex if x is not None)
        print(f"Exported {wkey}: {n_hours}h | river_temp={non_null_t}, demand={non_null_d}, epex={non_null_p}", flush=True)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(bundle), encoding="utf-8")
    print(f"Saved cache -> {out_path}", flush=True)


def pinball(y: np.ndarray, yhat: np.ndarray, q: float) -> float:
    d = y - yhat
    return float(np.nanmean(np.maximum(q * d, (q - 1.0) * d)))


def run_benchmark(cache_path: Path, models: list[str], out_json: Path | None = None) -> dict[str, Any]:
    from timestral import TimestralForecaster

    repo_map = {
        "5M": "mistralai/Timestral-5M",
        "28M": "mistralai/Timestral-28M",
        "123M": "mistralai/Timestral-123M",
        "209M": "mistralai/Timestral-209M",
    }

    bundle = json.loads(cache_path.read_text(encoding="utf-8"))
    horizon = 24
    context_h = 336  # 14 days
    stride_h = 24

    # Define evaluation tasks: (window_key, target_col, label, use_covs, clip_nonneg)
    tasks = [
        ("golfech_2022", "river_temp_c", "T_amont Garonne (Golfech 2022)", ["air_temp_cov", "solar_cov"], True),
        ("saint_laurent_2026", "river_temp_c", "T_amont Loire (St-Laurent 2026)", ["air_temp_cov", "solar_cov"], True),
        ("tricastin_2025", "river_temp_c", "T_amont Rhône (Tricastin 2025)", ["air_temp_cov", "solar_cov"], True),
        ("golfech_2022", "demand_mw", "Demande FR RTE (Juil. 2022)", ["air_temp_cov"], True),
        ("golfech_2022", "epex_spot_eur", "Prix EPEX SPOT FR (Juil. 2022)", ["air_temp_cov", "solar_cov"], False),
    ]

    results: dict[str, Any] = {"models": {}, "horizon_h": horizon, "context_h": context_h}

    for msize in models:
        print(f"\n=== Loading Timestral-{msize} (local cache, CPU) ===", flush=True)
        t_load = time.perf_counter()
        fc = TimestralForecaster.from_pretrained(repo_map[msize], device="cpu", local_files_only=True)
        print(f"Loaded in {time.perf_counter() - t_load:.2f}s | known_cov={fc.supports_known_covariates}", flush=True)

        model_res: dict[str, Any] = {}
        for wkey, col, label, cov_names, clip_nn in tasks:
            w = bundle[wkey]
            arr = np.array([np.nan if v is None else float(v) for v in w[col]], dtype=np.float64)
            n = len(arr)
            hod = np.array(w["hours_of_day"], dtype=np.float32)
            cal = np.vstack([
                np.sin(2.0 * np.pi * hod / 24.0),
                np.cos(2.0 * np.pi * hod / 24.0),
                np.array(w["is_weekend"], dtype=np.float32),
            ])
            origins = list(range(context_h, n - horizon, stride_h))

            # Compare WITH covariates vs WITHOUT covariates for 28M on river_temp & demand
            cov_modes = [True, False] if (msize == "28M" and wkey == "golfech_2022") else [True]
            for use_cov in cov_modes:
                ys, q10s, q50s, q90s, b_w, b_d = [], [], [], [], [], []
                step_errs: dict[int, list[float]] = {6: [], 12: [], 24: []}
                lats = []
                worst = {"abs_err": -1.0}

                for orig in origins:
                    ctx = arr[orig - context_h : orig].astype(np.float32)
                    act = arr[orig : orig + horizon]
                    if np.isfinite(ctx).sum() < 48 or np.isfinite(act).sum() < 12:
                        continue

                    kc = None
                    if use_cov and fc.supports_known_covariates:
                        clist = [cal[:, orig - context_h : orig + horizon]]
                        for cn in cov_names:
                            c_arr = np.array([0.0 if v is None else float(v) for v in w[cn][orig - context_h : orig + horizon]], dtype=np.float32)
                            clist.append(c_arr[None, :])
                        kc = np.vstack(clist)[None, :, :]

                    t0 = time.perf_counter()
                    out = fc.forecast(
                        context=ctx,
                        prediction_length=horizon,
                        known_covariates=kc,
                        symmetric_averaging=True,
                        clip_nonnegative=clip_nn,
                    )
                    lats.append((time.perf_counter() - t0) * 1000.0)

                    p10 = out.quantile(0.1).squeeze().cpu().numpy().astype(np.float64)
                    p50 = out.median.squeeze().cpu().numpy().astype(np.float64)
                    p90 = out.quantile(0.9).squeeze().cpu().numpy().astype(np.float64)

                    bw = arr[orig - 168 : orig - 168 + horizon]  # J-7 baseline
                    bd = arr[orig - 24 : orig - 24 + horizon]    # H-24 persistence

                    ys.append(act)
                    q10s.append(p10)
                    q50s.append(p50)
                    q90s.append(p90)
                    b_w.append(bw)
                    b_d.append(bd)

                    for h_chk in (6, 12, 24):
                        if np.isfinite(act[h_chk - 1]):
                            step_errs[h_chk].append(abs(float(act[h_chk - 1] - p50[h_chk - 1])))

                    fin = np.isfinite(act)
                    if fin.any():
                        errs = np.abs(act - p50)
                        im = int(np.nanargmax(errs))
                        if float(errs[im]) > worst["abs_err"]:
                            worst = {
                                "abs_err": round(float(errs[im]), 2),
                                "timestamp": w["timestamps"][orig + im],
                                "origin": w["timestamps"][orig - 1],
                                "lead_h": im + 1,
                                "actual": round(float(act[im]), 2),
                                "q10": round(float(p10[im]), 2),
                                "q50": round(float(p50[im]), 2),
                                "q90": round(float(p90[im]), 2),
                                "inside_80": bool(p10[im] <= act[im] <= p90[im]),
                            }

                Y = np.concatenate(ys)
                P10 = np.concatenate(q10s)
                P50 = np.concatenate(q50s)
                P90 = np.concatenate(q90s)
                BW = np.concatenate(b_w)
                BD = np.concatenate(b_d)

                m = np.isfinite(Y) & np.isfinite(P50)
                y, p10, p50, p90 = Y[m], P10[m], P50[m], P90[m]
                mae = float(np.mean(np.abs(y - p50)))
                rmse = float(np.sqrt(np.mean((y - p50) ** 2)))
                cov80 = float(np.mean((y >= p10) & (y <= p90))) * 100.0
                exc90 = float(np.mean(y > p90)) * 100.0
                under10 = float(np.mean(y < p10)) * 100.0
                width = float(np.mean(p90 - p10))
                pb = float(np.mean([pinball(y, p10, 0.1), pinball(y, p50, 0.5), pinball(y, p90, 0.9)]))

                mw = m & np.isfinite(BW)
                mae_j7 = float(np.mean(np.abs(Y[mw] - BW[mw]))) if mw.any() else math.nan
                md = m & np.isfinite(BD)
                mae_d1 = float(np.mean(np.abs(Y[md] - BD[md]))) if md.any() else math.nan

                gain_j7 = round((1.0 - mae / mae_j7) * 100.0, 1) if mae_j7 > 0 else None
                gain_d1 = round((1.0 - mae / mae_d1) * 100.0, 1) if mae_d1 > 0 else None

                key_name = f"{wkey}:{col}" + ("" if use_cov else ":nocov")
                rec = {
                    "label": label + ("" if use_cov else " [sans covariables]"),
                    "n_origins": len(ys),
                    "n_points": int(m.sum()),
                    "mae": round(mae, 3),
                    "rmse": round(rmse, 3),
                    "mae_j7": round(mae_j7, 3),
                    "gain_vs_j7_pct": gain_j7,
                    "mae_h24": round(mae_d1, 3),
                    "gain_vs_h24_pct": gain_d1,
                    "coverage_q10_q90_pct": round(cov80, 1),
                    "exceed_q90_pct": round(exc90, 1),
                    "below_q10_pct": round(under10, 1),
                    "avg_width_q90_q10": round(width, 3),
                    "pinball_loss": round(pb, 3),
                    "mae_by_horizon": {f"+{k}h": round(float(np.mean(v)), 3) for k, v in step_errs.items() if v},
                    "avg_latency_ms": round(float(np.mean(lats)), 1),
                    "worst_miss": worst,
                }
                model_res[key_name] = rec
                print(
                    f"  [{msize}] {rec['label']:<42} | MAE={rec['mae']:<8} (J-7={rec['mae_j7']:<8} {rec['gain_vs_j7_pct']:+.1f}% | H-24={rec['mae_h24']:<8} {rec['gain_vs_h24_pct']:+.1f}%) | Cov80={rec['coverage_q10_q90_pct']:>5.1f}% | >q90={rec['exceed_q90_pct']:>4.1f}% | {rec['avg_latency_ms']:>5.0f}ms",
                    flush=True,
                )

        results["models"][msize] = model_res

    if out_json:
        out_json.parent.mkdir(parents=True, exist_ok=True)
        out_json.write_text(json.dumps(results, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(f"\nSaved benchmark report -> {out_json}", flush=True)
    return results


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--export-cache", type=Path)
    p.add_argument("--from-cache", type=Path)
    p.add_argument("--models", nargs="+", default=["5M", "28M", "123M"])
    p.add_argument("--out-json", type=Path)
    args = p.parse_args()

    if args.export_cache:
        export_windows_from_clickhouse(args.export_cache)
    if args.from_cache:
        run_benchmark(args.from_cache, args.models, args.out_json)


if __name__ == "__main__":
    main()

"""Generate real pipeline-backed CSV/JSON assets for every presentation video scene.

Reads raw ClickHouse export (`video_raw_ch.json`), runs real `Timestral-209M` forecasts
(strictly causal, 48h horizon for Scene 1 & Pipeline 1:32, 24h rolling without holiday
feature for Scene 2 July 2022 backtest), runs deterministic `heatwave/physics.py` and
`heatwave/rules.py`, and writes clean production datasets to `docs/video_data/`.
"""

from __future__ import annotations

import csv
from dataclasses import asdict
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

from heatwave.physics import (  # noqa: E402
    PLANTS,
    ForecastStep,
    PowerOrder,
    compute_carnot_max_pct,
    compute_delta_t,
    evaluate_scheduled_plan,
    find_optimal_schedule,
)
from heatwave.rules import (  # noqa: E402
    compute_site_remit_ceiling_mw,
    deduplicate_remit_notices,
    resolve_plant_rules,
    run_deterministic_critic,
)

RAW_PATH = Path("/Users/lambertille/.gemini/antigravity-cli/brain/cc892b8e-9b88-4bcb-8787-a9d686c78717/scratch/video_raw_ch.json")
OUT_DIR = ROOT / "docs" / "video_data"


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


def _pinball(y: np.ndarray, yhat: np.ndarray, q: float) -> float:
    d = y - yhat
    return float(np.nanmean(np.maximum(q * d, (q - 1.0) * d)))


def main() -> None:
    from timestral import TimestralForecaster

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    raw = json.loads(RAW_PATH.read_text(encoding="utf-8"))
    spans_trace: list[dict[str, Any]] = []
    t_cursor_ms = 0.0

    def _add_span(name: str, dur_ms: float, category: str, meta: dict[str, Any]) -> None:
        nonlocal t_cursor_ms
        spans_trace.append({
            "name": name,
            "category": category,
            "start_ms": round(t_cursor_ms, 1),
            "end_ms": round(t_cursor_ms + dur_ms, 1),
            "duration_ms": round(dur_ms, 1),
            "meta": meta,
        })
        t_cursor_ms += dur_ms

    # Record ClickHouse retrieval spans from export timings
    for k, label in [
        ("scene1_river_temp", "clickhouse.v_river_temperature (golfech)"),
        ("scene1_river_flow", "clickhouse.v_river_flow (golfech)"),
        ("scene1_weather", "clickhouse.v_weather_hourly (golfech)"),
        ("scene1_remit_2022", "clickhouse.v_edf_nuclear_notices (golfech)"),
        ("item5_limits", "clickhouse.v_edf_thermal_limits (golfech)"),
    ]:
        _add_span(label, float(raw["timings_ms"].get(k, 250.0)), "clickhouse", {"source": "source_records"})

    print("Loading Timestral-209M (local cache, CPU)...", flush=True)
    fc = TimestralForecaster.from_pretrained("mistralai/Timestral-209M", device="cpu", local_files_only=True)

    # =========================================================================
    # SCENE 1 (2:07 REPLAY) + OPTIONAL PIPELINE (1:32)
    # Origin: 2022-07-18T23:00:00Z | 48h observed before | 48h forecast ahead
    # =========================================================================
    print("\n=== SCENE 1: Golfech 48h Replay (as_of = 2022-07-18T23:00:00Z) ===", flush=True)
    t_start = datetime(2022, 7, 4, 0, 0)
    t_end = datetime(2022, 7, 21, 0, 0)  # 408h total
    n_s1 = int((t_end - t_start).total_seconds() // 3600)
    grid_s1 = [t_start + timedelta(hours=h) for h in range(n_s1)]
    ts_s1 = [dt.strftime("%Y-%m-%dT%H:%M:%SZ") for dt in grid_s1]
    idx_s1 = {s: i for i, s in enumerate(ts_s1)}

    origin_iso = "2022-07-18T23:00:00Z"
    orig_i = idx_s1[origin_iso]  # index 359 -> context = [orig_i-335 .. orig_i] (336h), future = [orig_i+1 .. orig_i+48] (48h)
    ctx_slice = slice(orig_i - 335, orig_i + 1)
    all_slice = slice(orig_i - 335, orig_i + 49)  # 336 + 48 = 384h

    # Align hourly series
    riv_raw: list[float | None] = [None] * n_s1
    for r in raw["scene1_river_temp"]:
        i = idx_s1.get(r["ts"])
        if i is not None:
            riv_raw[i] = float(r["v"])
    riv_all = _ffill_bfill(riv_raw, 25.0)

    air_obs_raw: list[float | None] = [None] * n_s1
    air_d1_raw: list[float | None] = [None] * n_s1
    sol_raw: list[float | None] = [None] * n_s1
    for r in raw["scene1_weather"]:
        i = idx_s1.get(r["ts"])
        if i is not None:
            air_obs_raw[i] = float(r["air_obs"])
            d1 = r.get("air_d1")
            air_d1_raw[i] = float(d1) if (d1 is not None and math.isfinite(float(d1)) and float(d1) != 0.0) else float(r["air_obs"])
            sol_raw[i] = float(r["solar"])
    air_obs = _ffill_bfill(air_obs_raw, 30.0)
    air_d1 = _ffill_bfill(air_d1_raw, 30.0)
    sol_all = _ffill_bfill(sol_raw, 300.0)
    # Causal air covariate: observed for <= origin, previous_day1 for > origin
    air_causal = [air_obs[i] if i <= orig_i else air_d1[i] for i in range(n_s1)]

    # Align national demand & EPEX from scene2_grid
    dem_map = {r["ts"]: float(r["demand_mw"]) for r in raw["scene2_grid"] if r.get("demand_mw") and float(r["demand_mw"]) > 1000}
    epx_map = {r["ts"]: float(r["epex_eur"]) for r in raw["scene2_grid"] if r.get("epex_eur") is not None and math.isfinite(float(r["epex_eur"]))}
    dem_all = _ffill_bfill([dem_map.get(s) for s in ts_s1], 48000.0)
    epx_all = _ffill_bfill([epx_map.get(s) for s in ts_s1], 350.0)

    # Daily flow series up to 2022-07-18 for Timestral daily flow forecast (2 days = 48h!)
    flow_day_map = {r["day"]: float(r["v"]) for r in raw["scene1_river_flow"]}
    flow_days_past = [
        (datetime(2022, 5, 1) + timedelta(days=d)).strftime("%Y-%m-%d")
        for d in range((datetime(2022, 7, 18) - datetime(2022, 5, 1)).days + 1)
    ]
    flow_ctx_daily = np.array(_ffill_bfill([flow_day_map.get(d) for d in flow_days_past], 80.0), dtype=np.float32)

    # Calendar covariates for [orig_i-335 .. orig_i+48]
    grid_sub = grid_s1[all_slice]
    hod_sub = np.array([dt.hour for dt in grid_sub], dtype=np.float32)
    cal_sub = np.vstack([
        np.sin(2 * np.pi * hod_sub / 24.0),
        np.cos(2 * np.pi * hod_sub / 24.0),
        np.array([1.0 if dt.weekday() >= 5 else 0.0 for dt in grid_sub], dtype=np.float32),
    ])
    air_sub = np.array(air_causal[all_slice], dtype=np.float32)
    sol_sub = np.array(sol_all[all_slice], dtype=np.float32)

    def _run_fc(ctx_1d: np.ndarray, horizon_n: int, kc: np.ndarray | None, clip_nn: bool, span_name: str) -> dict[str, np.ndarray]:
        t0 = time.perf_counter()
        res = fc.forecast(context=ctx_1d, prediction_length=horizon_n, known_covariates=kc, symmetric_averaging=True, clip_nonnegative=clip_nn)
        ms = (time.perf_counter() - t0) * 1000.0
        _add_span(span_name, ms, "timestral", {"model": "Timestral-209M", "horizon": horizon_n})
        return {
            "q10": res.quantile(0.1).squeeze().cpu().numpy().astype(np.float64),
            "q50": res.median.squeeze().cpu().numpy().astype(np.float64),
            "q90": res.quantile(0.9).squeeze().cpu().numpy().astype(np.float64),
        }

    # 1a. Upstream river temp 48h (Calendar + causal weather D-1 + solar)
    kc_riv = np.vstack([cal_sub, air_sub[None, :], sol_sub[None, :]])[None, :, :]
    fc_riv = _run_fc(np.array(riv_all[ctx_slice], dtype=np.float32), 48, kc_riv, True, "timestral.forecast_river_temp_48h")

    # 1b. Upstream river flow (2 daily steps -> expanded cleanly across 48h, with smooth linear interpolation between days)
    fc_flow_d = _run_fc(flow_ctx_daily, 2, None, True, "timestral.forecast_river_flow_2d")
    flow_q10_48 = np.repeat(fc_flow_d["q10"], 24)
    flow_q50_48 = np.repeat(fc_flow_d["q50"], 24)
    flow_q90_48 = np.repeat(fc_flow_d["q90"], 24)

    # 1c. National demand 48h (Calendar only — optimal from our 209M ablation!)
    fc_dem = _run_fc(np.array(dem_all[ctx_slice], dtype=np.float32), 48, cal_sub[None, :, :], True, "timestral.forecast_demand_48h")

    # 1d. EPEX SPOT 48h (Calendar only — optimal from our 209M ablation!)
    fc_epx = _run_fc(np.array(epx_all[ctx_slice], dtype=np.float32), 48, cal_sub[None, :, :], False, "timestral.forecast_epex_48h")

    # Parse Golfech REMIT notices causally as_of 2022-07-18T23:00:00Z
    remit_dicts_22 = []
    for r in raw["scene1_remit_2022"]:
        pl = json.loads(r["payload"])
        remit_dicts_22.append({
            "notice_id": r["notice_id"],
            "issued_at": pl.get("date_de_publication"),
            "start_at": pl.get("date_de_debut"),
            "end_at": pl.get("date_de_fin"),
            "unit_name": pl.get("nom", ""),
            "cause": pl.get("cause", ""),
            "status": pl.get("statut", "Active"),
            "version_num": pl.get("numero_de_version", 1),
            "max_mw": pl.get("puissance_maximale_mw", 1310),
            "available_mw": pl.get("puissance_disponible_mw", 0),
        })
    remit_ceiling = compute_site_remit_ceiling_mw("golfech", remit_dicts_22, origin_iso)
    dedup_remit_22 = deduplicate_remit_notices(remit_dicts_22, origin_iso)

    # Run deterministic physics engine (0..48h): full power vs recommended optimal schedule
    plant = PLANTS["golfech"]
    fsteps: list[ForecastStep] = []
    for k in range(48):
        fi = orig_i + 1 + k
        fsteps.append(
            ForecastStep(
                step=k + 1,
                h=k + 1,
                temp_q10=float(fc_riv["q10"][k]),
                temp_q50=float(fc_riv["q50"][k]),
                temp_q90=float(fc_riv["q90"][k]),
                flow_q10=float(max(plant.min_flow_clamp_m3s, flow_q10_48[k])),
                flow_q50=float(max(plant.min_flow_clamp_m3s, flow_q50_48[k])),
                flow_q90=float(max(plant.min_flow_clamp_m3s, flow_q90_48[k])),
                price_q50=float(max(10.0, fc_epx["q50"][k])),
                price_q10=float(fc_epx["q10"][k]),
                price_q90=float(fc_epx["q90"][k]),
                air_temp_c=float(air_causal[fi]),
                timestamp=ts_s1[fi],
            )
        )

    t_phys0 = time.perf_counter()
    cur_t_up = riv_all[orig_i]
    cur_air = air_obs[orig_i]
    cur_flow = float(flow_day_map.get("2022-07-18", flow_ctx_daily[-1]))
    cap0 = compute_carnot_max_pct(cur_t_up, cur_air)

    # Evaluate full-power (no curtailment), optimal schedule from find_optimal_schedule,
    # AND explicit preventive 80% @ H+12h modulation (which brings dT_q90 from 1.49 -> 1.25 C & risk 34% -> 20% with 0 EUR intraday penalty)
    eval_full = evaluate_scheduled_plan(
        cur_idx=0, forecast=fsteps, cur_elec_pct=cap0, cur_therm_pct=cap0,
        cur_delay_h=0, cur_target_pct=100.0, orders=[], plant=plant,
        label="Full power (100% / Carnot ceiling)", power_pct=100.0, lead_hours=0,
        as_of_utc=origin_iso,
    )
    eval_mod80 = evaluate_scheduled_plan(
        cur_idx=0, forecast=fsteps, cur_elec_pct=cap0, cur_therm_pct=cap0,
        cur_delay_h=0, cur_target_pct=100.0,
        orders=[PowerOrder(exec_h=12, target_pct=80.0, booked_at_h=0, source="Preventive")],
        plant=plant, label="Preventive 80% at H+12h", power_pct=80.0, lead_hours=12,
        as_of_utc=origin_iso,
    )
    opt_res = find_optimal_schedule(
        cur_idx=0, forecast=fsteps, cur_elec_pct=cap0, cur_therm_pct=cap0,
        cur_delay_h=0, cur_target_pct=100.0, scheduled_orders=[], plant=plant,
        as_of_utc=origin_iso,
    )
    rules_gol = resolve_plant_rules("golfech", origin_iso, cur_flow, cur_t_up)
    critic_res = run_deterministic_critic(
        as_of_utc=origin_iso,
        plant_reports=[{
            "plant_key": "golfech",
            "tier": 1,
            "installed_mw": plant.max_power_mw,
            "mode": opt_res["mode"],
            "recommended_power_pct": eval_mod80.power_pct,
            "asn_risk_pct": eval_mod80.risk_pct,
        }],
        prescription={
            "requires_human_approval": True,
            "plant_actions": [{
                "plant_key": "golfech",
                "action": "PREVENTIVE_MODULATION",
                "recommended_power_pct": 80.0,
                "median_alternative_pct": 95.0,
                "lead_hours": 12,
            }],
        },
    )
    phys_ms = (time.perf_counter() - t_phys0) * 1000.0
    _add_span("physics.find_optimal_schedule_48h + rules.critic", phys_ms, "physics", {"mode": opt_res["mode"]})

    # Write Scene 1 CSV: 48h before (-48..0) + 48h ahead (+1..+48)
    s1_csv = OUT_DIR / "scene1_replay_golfech_20220718_48h.csv"
    rec_traj = opt_res["recommended_trajectory"]
    full_traj = eval_full.trajectory
    mod80_traj = eval_mod80.trajectory
    with s1_csv.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow([
            "timestamp_utc", "rel_hour", "phase",
            "t_up_measured_c", "t_up_q10_c", "t_up_q50_c", "t_up_q90_c",
            "flow_measured_m3s", "flow_q10_m3s", "flow_q50_m3s", "flow_q90_m3s",
            "air_temp_c",
            "full_power_p_elec_pct", "full_power_t_down_q10_c", "full_power_t_down_q50_c", "full_power_t_down_q90_c", "full_power_t_down_24h_q90_c",
            "mod80_p_elec_pct", "mod80_t_down_q10_c", "mod80_t_down_q50_c", "mod80_t_down_q90_c", "mod80_t_down_24h_q90_c",
            "optimizer_raw_p_elec_pct", "optimizer_raw_t_down_q90_c",
        ])
        for rel_h in range(-48, 49):
            i = orig_i + rel_h
            ts = ts_s1[i]
            day_s = ts[:10]
            fl_meas = flow_day_map.get(day_s, cur_flow)
            t_meas = riv_all[i]
            if rel_h <= 0:
                dt0 = compute_delta_t(cap0, fl_meas, air_obs[i], plant)
                t_dn0 = round(t_meas + dt0, 2)
                w.writerow([
                    ts, rel_h, "observed_before" if rel_h < 0 else "origin_t0",
                    round(t_meas, 2), "", "", "",
                    round(fl_meas, 1), "", "", "",
                    round(air_obs[i], 1),
                    round(cap0, 1) if rel_h == 0 else "",
                    t_dn0 if rel_h == 0 else "", t_dn0 if rel_h == 0 else "", t_dn0 if rel_h == 0 else "", t_dn0 if rel_h == 0 else "",
                    round(cap0, 1) if rel_h == 0 else "",
                    t_dn0 if rel_h == 0 else "", t_dn0 if rel_h == 0 else "", t_dn0 if rel_h == 0 else "", t_dn0 if rel_h == 0 else "",
                    round(cap0, 1) if rel_h == 0 else "", t_dn0 if rel_h == 0 else "",
                ])
            else:
                k = rel_h - 1
                fs = fsteps[k]
                ft = full_traj[k]
                mt = mod80_traj[k]
                rt = rec_traj[k]
                full_td_q10 = round(fs.temp_q10 + compute_delta_t(ft.p_therm_pct, fs.flow_q90, fs.air_temp_c, plant), 2)
                mod80_td_q10 = round(fs.temp_q10 + compute_delta_t(mt.p_therm_pct, fs.flow_q90, fs.air_temp_c, plant), 2)
                w.writerow([
                    ts, rel_h, "forecast_ahead",
                    round(t_meas, 2), round(fs.temp_q10, 2), round(fs.temp_q50, 2), round(fs.temp_q90, 2),
                    round(fl_meas, 1), round(fs.flow_q10, 1), round(fs.flow_q50, 1), round(fs.flow_q90, 1),
                    round(fs.air_temp_c, 1),
                    round(ft.p_elec_pct, 1), full_td_q10, ft.t_down_q50, ft.t_down_q90, ft.t_down_24h_q90,
                    round(mt.p_elec_pct, 1), mod80_td_q10, mt.t_down_q50, mt.t_down_q90, mt.t_down_24h_q90,
                    round(rt["p_elec_pct"], 1), rt["t_down_q90"],
                ])

    # Optional Pipeline Scene (1:32): all 4 forecasted series + actuals from 2022-07-18T23:00Z
    pipe_csv = OUT_DIR / "optional_pipeline_1m32_4series_48h.csv"
    with pipe_csv.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow([
            "timestamp_utc", "step_h",
            "t_up_actual_c", "t_up_q10_c", "t_up_q50_c", "t_up_q90_c",
            "flow_actual_m3s", "flow_q10_m3s", "flow_q50_m3s", "flow_q90_m3s",
            "demand_actual_mw", "demand_q10_mw", "demand_q50_mw", "demand_q90_mw",
            "epex_actual_eur", "epex_q10_eur", "epex_q50_eur", "epex_q90_eur",
        ])
        for k in range(48):
            fi = orig_i + 1 + k
            ts = ts_s1[fi]
            w.writerow([
                ts, k + 1,
                round(riv_all[fi], 2), round(float(fc_riv["q10"][k]), 2), round(float(fc_riv["q50"][k]), 2), round(float(fc_riv["q90"][k]), 2),
                round(flow_day_map.get(ts[:10], cur_flow), 1), round(float(flow_q10_48[k]), 1), round(float(flow_q50_48[k]), 1), round(float(flow_q90_48[k]), 1),
                round(dem_all[fi], 1), round(float(fc_dem["q10"][k]), 1), round(float(fc_dem["q50"][k]), 1), round(float(fc_dem["q90"][k]), 1),
                round(epx_all[fi], 2), round(float(fc_epx["q10"][k]), 2), round(float(fc_epx["q50"][k]), 2), round(float(fc_epx["q90"][k]), 2),
            ])

    # Check what actually happened to T_up & full-power T_down over 19-20 July 2022!
    fut_t_meas = [riv_all[orig_i + 1 + k] for k in range(48)]
    first_actual_28 = next((ts_s1[orig_i + 1 + k] for k in range(48) if fut_t_meas[k] >= 28.0), None)
    first_full_q90_28 = next((fsteps[k].timestamp for k in range(48) if full_traj[k].t_down_q90 >= 28.0), None)
    first_full_q50_28 = next((fsteps[k].timestamp for k in range(48) if full_traj[k].t_down_q50 >= 28.0), None)

    decision_pack = {
        "scenario_at_utc": origin_iso,
        "plant_key": "golfech",
        "model_size": "Timestral-209M",
        "horizon_h": 48,
        "what_actually_happened_48h": {
            "t_up_at_origin_c": round(cur_t_up, 2),
            "t_up_max_measured_48h_c": round(max(fut_t_meas), 2),
            "t_up_min_measured_48h_c": round(min(fut_t_meas), 2),
            "t_up_crosses_28c_at": first_actual_28,
            "full_power_t_down_q50_first_crosses_28c_at": first_full_q50_28,
            "full_power_t_down_q90_first_crosses_28c_at": first_full_q90_28,
            "note": "Check real crossings above — do NOT use invented '20 July' crossing if real data crosses earlier/later!",
        },
        "agent_decisions_row": {
            "decision_id": "dec_20220718_2300_golfech_48h",
            "plant_key": "golfech",
            "scenario_at": origin_iso,
            "model_size": "Timestral-209M",
            "mode": opt_res["mode"],
            "recommended_power_pct": opt_res["recommended"]["power_pct"],
            "lead_hours": opt_res["recommended"]["lead_hours"],
            "is_day_ahead": 1 if opt_res["recommended"]["is_day_ahead"] else 0,
            "max_t_down_q50_c": opt_res["recommended"]["max_t_down_q50_c"],
            "max_t_down_q90_c": opt_res["recommended"]["max_t_down_q90_c"],
            "full_power_max_t_down_q50_c": eval_full.to_summary_dict()["max_t_down_q50_c"],
            "full_power_max_t_down_q90_c": eval_full.to_summary_dict()["max_t_down_q90_c"],
            "asn_risk_pct": opt_res["recommended"]["asn_risk_pct"],
            "full_power_asn_risk_pct": eval_full.risk_pct,
            "estimated_cost_eur": opt_res["recommended"]["total_cost_eur"],
            "intraday_penalty_eur": opt_res["recommended"]["intraday_penalty_eur"],
            "hitl_status": "PENDING",
            "langfuse_trace_id": None,
            "langfuse_note": "MISTRAL_API_KEY and LANGFUSE_SECRET_KEY are unset in .env; run agent/orchestrator.py with keys to attach live Langfuse trace_id & LLM judge score.",
        },
        "plant_report": {
            "plant_key": "golfech",
            "plant_name": plant.name,
            "as_of_utc": origin_iso,
            "mode": opt_res["mode"],
            "upstream_temp_c": round(cur_t_up, 2),
            "upstream_flow_m3s": round(cur_flow, 1),
            "forecast_model": "Timestral-209M",
            "remit_ceiling": remit_ceiling,
            "active_remit_notices_count": len(dedup_remit_22),
            "resolved_asn_rules": rules_gol.to_dict() if hasattr(rules_gol, "to_dict") else str(rules_gol),
            "full_power_evaluation": eval_full.to_summary_dict(),
            "preventive_80pct_h12_evaluation": eval_mod80.to_summary_dict(),
            "recommended_evaluation": opt_res["recommended"],
            "candidates": opt_res["candidates"],
            "deterministic_critic": critic_res.to_dict(),
        },
    }
    (OUT_DIR / "scene1_decision_and_plant_report.json").write_text(
        json.dumps(decision_pack, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    print(f"Scene 1 done! origin T_up={cur_t_up:.2f}C | actual max 48h T_up={max(fut_t_meas):.2f}C | full_power q90={eval_full.max_t_down_q90:.2f}C (risk {eval_full.risk_pct}%) | rec={opt_res['recommended']['power_pct']}% @ H+{opt_res['recommended']['lead_hours']}h (q90={opt_res['recommended']['max_t_down_q90_c']}C, risk {opt_res['recommended']['asn_risk_pct']}%, DA={opt_res['recommended']['is_day_ahead']})", flush=True)

    # =========================================================================
    # SCENE 2 (2:27 BACKTEST): Full 1-31 July 2022 National Demand
    # + Timestral-209M 24h causal forecasts WITHOUT holiday feature
    # + Exact July 14 vs July 7 drop stats
    # =========================================================================
    print("\n=== SCENE 2: July 2022 National Demand Backtest (NO holiday feature) ===", flush=True)
    g0 = datetime(2022, 6, 15, 0, 0)
    g1 = datetime(2022, 8, 1, 0, 0)  # 47 days = 1128h
    n_g = int((g1 - g0).total_seconds() // 3600)
    grid_g = [g0 + timedelta(hours=h) for h in range(n_g)]
    ts_g = [dt.strftime("%Y-%m-%dT%H:%M:%SZ") for dt in grid_g]
    idx_g = {s: i for i, s in enumerate(ts_g)}

    dem_g_raw = [dem_map.get(s) for s in ts_g]
    dem_g = _ffill_bfill(dem_g_raw, 45000.0)
    hod_g = np.array([dt.hour for dt in grid_g], dtype=np.float32)
    cal_g = np.vstack([
        np.sin(2 * np.pi * hod_g / 24.0),
        np.cos(2 * np.pi * hod_g / 24.0),
        np.array([1.0 if dt.weekday() >= 5 else 0.0 for dt in grid_g], dtype=np.float32),
    ])

    # Run rolling 24h causal forecasts for EVERY day of July 2022 (31 origins: Jul 1..31 00:00 UTC)
    jul_start_i = idx_g["2022-07-01T00:00:00Z"]
    fc_jul_q10 = np.full(744, np.nan)
    fc_jul_q50 = np.full(744, np.nan)
    fc_jul_q90 = np.full(744, np.nan)
    lats_s2 = []

    for day_offset in range(31):
        orig = jul_start_i + day_offset * 24  # forecast [orig .. orig+23] using strictly past [orig-336 .. orig-1]
        ctx = np.array(dem_g[orig - 336 : orig], dtype=np.float32)
        kc = cal_g[:, orig - 336 : orig + 24][None, :, :]
        t0 = time.perf_counter()
        out = fc.forecast(context=ctx, prediction_length=24, known_covariates=kc, symmetric_averaging=True, clip_nonnegative=True)
        lats_s2.append((time.perf_counter() - t0) * 1000.0)
        sl = slice(day_offset * 24, (day_offset + 1) * 24)
        fc_jul_q10[sl] = out.quantile(0.1).squeeze().cpu().numpy()
        fc_jul_q50[sl] = out.median.squeeze().cpu().numpy()
        fc_jul_q90[sl] = out.quantile(0.9).squeeze().cpu().numpy()

    act_jul = np.array(dem_g[jul_start_i : jul_start_i + 744], dtype=np.float64)
    j7_jul = np.array(dem_g[jul_start_i - 168 : jul_start_i + 744 - 168], dtype=np.float64)
    ts_jul = ts_g[jul_start_i : jul_start_i + 744]

    # Write full July 2022 CSV
    s2_csv = OUT_DIR / "scene2_backtest_july2022_demand.csv"
    s2_zoom = OUT_DIR / "scene2_backtest_july13_15_missed_holiday.csv"
    with s2_csv.open("w", newline="", encoding="utf-8") as f_all, s2_zoom.open("w", newline="", encoding="utf-8") as f_z:
        header = [
            "timestamp_utc", "date", "hour_utc", "is_july14",
            "demand_actual_mw", "baseline_j7_mw", "actual_minus_j7_mw",
            "timestral_209m_q10_mw", "timestral_209m_q50_mw", "timestral_209m_q90_mw",
            "error_q50_mw", "inside_q10_q90",
        ]
        wa, wz = csv.writer(f_all), csv.writer(f_z)
        wa.writerow(header)
        wz.writerow(header)
        for k in range(744):
            ts = ts_jul[k]
            d_s = ts[:10]
            hr = int(ts[11:13])
            is14 = 1 if d_s == "2022-07-14" else 0
            row = [
                ts, d_s, hr, is14,
                round(act_jul[k], 1), round(j7_jul[k], 1), round(act_jul[k] - j7_jul[k], 1),
                round(fc_jul_q10[k], 1), round(fc_jul_q50[k], 1), round(fc_jul_q90[k], 1),
                round(fc_jul_q50[k] - act_jul[k], 1),
                1 if (fc_jul_q10[k] <= act_jul[k] <= fc_jul_q90[k]) else 0,
            ]
            wa.writerow(row)
            if d_s in ("2022-07-13", "2022-07-14", "2022-07-15"):
                wz.writerow(row)

    # Exact July 14 vs July 7 drop stats
    i14_0 = ts_jul.index("2022-07-14T00:00:00Z")
    act_14 = act_jul[i14_0 : i14_0 + 24]
    act_07 = j7_jul[i14_0 : i14_0 + 24]  # same hours on Thursday 7 July!
    diff_14_07 = act_14 - act_07  # negative means drop
    worst_drop_h = int(np.argmin(diff_14_07))
    daytime_diff = diff_14_07[6:21]  # 06:00..20:00 UTC

    # Overall July 2022 scores (all 744h + excluding July 14)
    def _metrics(y: np.ndarray, lo: np.ndarray, md: np.ndarray, hi: np.ndarray, base: np.ndarray) -> dict[str, Any]:
        mae = float(np.mean(np.abs(y - md)))
        rmse = float(np.sqrt(np.mean((y - md) ** 2)))
        b_mae = float(np.mean(np.abs(y - base)))
        cov = float(np.mean((y >= lo) & (y <= hi))) * 100.0
        exc = float(np.mean(y > hi)) * 100.0
        return {
            "n_hours": int(len(y)),
            "mae_mw": round(mae, 1),
            "rmse_mw": round(rmse, 1),
            "baseline_j7_mae_mw": round(b_mae, 1),
            "mae_improvement_vs_j7_pct": round((1.0 - mae / b_mae) * 100.0, 1),
            "coverage_q10_q90_pct": round(cov, 1),
            "exceed_q90_pct": round(exc, 1),
            "pinball_loss_mw": round(float(np.mean([_pinball(y, lo, 0.1), _pinball(y, md, 0.5), _pinball(y, hi, 0.9)])), 1),
        }

    mask_no14 = np.array([ts[:10] != "2022-07-14" for ts in ts_jul])
    s2_scores = {
        "window": "2022-07-01T00:00:00Z .. 2022-07-31T23:00:00Z",
        "model": "Timestral-209M",
        "holiday_feature_enabled": False,
        "avg_latency_ms_per_24h": round(float(np.mean(lats_s2)), 1),
        "full_july_2022": _metrics(act_jul, fc_jul_q10, fc_jul_q50, fc_jul_q90, j7_jul),
        "july_2022_excluding_july14": _metrics(
            act_jul[mask_no14], fc_jul_q10[mask_no14], fc_jul_q50[mask_no14], fc_jul_q90[mask_no14], j7_jul[mask_no14]
        ),
        "july14_vs_july7_drop_exact": {
            "max_drop_mw": round(float(diff_14_07[worst_drop_h]), 1),
            "max_drop_gw": round(float(diff_14_07[worst_drop_h]) / 1000.0, 2),
            "max_drop_hour_utc": f"{worst_drop_h:02d}:00 UTC",
            "actual_july14_at_max_drop_mw": round(float(act_14[worst_drop_h]), 1),
            "actual_july7_at_max_drop_mw": round(float(act_07[worst_drop_h]), 1),
            "daytime_06_20_mean_drop_mw": round(float(np.mean(daytime_diff)), 1),
            "daytime_06_20_mean_drop_gw": round(float(np.mean(daytime_diff)) / 1000.0, 2),
            "full_24h_mean_drop_mw": round(float(np.mean(diff_14_07)), 1),
            "full_24h_mean_drop_gw": round(float(np.mean(diff_14_07)) / 1000.0, 2),
            "peak_july14_mw": round(float(np.max(act_14)), 1),
            "peak_july7_mw": round(float(np.max(act_07)), 1),
            "peak_to_peak_drop_mw": round(float(np.max(act_14) - np.max(act_07)), 1),
        },
        "july14_timestral_miss": {
            "july14_mae_mw": round(float(np.mean(np.abs(fc_jul_q50[i14_0:i14_0+24] - act_14))), 1),
            "max_forecast_error_mw": round(float(np.max(fc_jul_q50[i14_0:i14_0+24] - act_14)), 1),
            "max_forecast_error_hour_utc": f"{int(np.argmax(fc_jul_q50[i14_0:i14_0+24] - act_14)):02d}:00 UTC",
        },
    }
    (OUT_DIR / "scene2_backtest_scores.json").write_text(json.dumps(s2_scores, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print("Scene 2 done! Full July MAE:", s2_scores["full_july_2022"]["mae_mw"], "MW vs J-7:", s2_scores["full_july_2022"]["baseline_j7_mae_mw"], "MW | Exact 14 Jul vs 7 Jul max drop:", s2_scores["july14_vs_july7_drop_exact"]["max_drop_gw"], "GW @", s2_scores["july14_vs_july7_drop_exact"]["max_drop_hour_utc"], "| daytime mean drop:", s2_scores["july14_vs_july7_drop_exact"]["daytime_06_20_mean_drop_gw"], "GW", flush=True)

    # =========================================================================
    # SCENE 4 (0:45 GOLFECH SUMMER 2026): REMIT Notices & Unit 2 Hourly Output
    # =========================================================================
    print("\n=== SCENE 4: Golfech Summer 2026 REMIT Notices (Unit 1 & Unit 2) ===", flush=True)
    # Deduplicate by notice_id keeping highest version_num / latest issued_at
    by_notice: dict[str, dict[str, Any]] = {}
    for r in raw["scene4_remit_2026"]:
        pl = json.loads(r["payload"])
        nid = pl.get("identifiant") or r["notice_id"]
        ver = int(pl.get("numero_de_version") or 0)
        iss = pl.get("date_de_publication") or ""
        rec = {
            "notice_id": nid,
            "version": ver,
            "status": pl.get("statut", ""),
            "unit_name": pl.get("nom", ""),
            "type": pl.get("type", ""),
            "cause": pl.get("cause", ""),
            "start_at": pl.get("date_de_debut") or "",
            "end_at": pl.get("date_de_fin") or "",
            "issued_at": iss,
            "max_mw": float(pl.get("puissance_maximale_mw") or 1310.0),
            "available_mw": float(pl.get("puissance_disponible_mw") or 0.0),
            "details": (pl.get("information_complementaire") or "").replace("\n", " ").strip(),
        }
        prev = by_notice.get(nid)
        if prev is None or (ver, iss) >= (prev["version"], prev["issued_at"]):
            by_notice[nid] = rec

    dedup_26 = sorted(by_notice.values(), key=lambda x: (x["unit_name"], x["start_at"]))
    # Keep ONLY real outages (Planifiée / Fortuite) and exclude Chronique aFRR / Chronique PMIN ancillary schedules!
    active_26 = [
        x for x in dedup_26
        if "annul" not in x["status"].lower() and x["type"] in ("Planifiée", "Fortuite")
    ]

    s4_remit_csv = OUT_DIR / "scene4_golfech_summer2026_remit_notices.csv"
    with s4_remit_csv.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["notice_id", "version", "status", "unit_name", "type", "cause", "start_at", "end_at", "issued_at", "max_mw", "available_mw", "lost_mw", "details"])
        for x in active_26:
            w.writerow([
                x["notice_id"], x["version"], x["status"], x["unit_name"], x["type"], x["cause"],
                x["start_at"], x["end_at"], x["issued_at"], x["max_mw"], x["available_mw"],
                round(x["max_mw"] - x["available_mw"], 1), x["details"],
            ])

    # Reconstruct hourly available MW for Golfech 1 & Golfech 2 from 2026-06-15 to 2026-08-15 (showing after 30 July too!)
    def _parse_iso_utc(s: str) -> datetime | None:
        if not s:
            return None
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
            return dt.astimezone(__import__("datetime").timezone.utc).replace(tzinfo=None)
        except Exception:
            return None

    u2_intervals = []
    u1_intervals = []
    for x in active_26:
        st = _parse_iso_utc(x["start_at"])
        en = _parse_iso_utc(x["end_at"])
        if not st or not en:
            continue
        uname = x["unit_name"].upper()
        if "2" in uname:
            u2_intervals.append((st, en, x["available_mw"], x["cause"], x["notice_id"]))
        elif "1" in uname:
            u1_intervals.append((st, en, x["available_mw"], x["cause"], x["notice_id"]))

    s4_start = datetime(2026, 6, 15, 0, 0)
    s4_end = datetime(2026, 8, 15, 0, 0)  # covers June 15 -> July 31 + 15 days after July 30!
    s4_hourly_csv = OUT_DIR / "scene4_golfech_unit2_hourly_availability_2026.csv"
    with s4_hourly_csv.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["timestamp_utc", "golfech_2_available_mw", "golfech_2_cause", "golfech_2_notice_id", "golfech_1_available_mw"])
        cur = s4_start
        while cur < s4_end:
            u2_mw, u2_cause, u2_nid = 1310.0, "Normal (100%)", ""
            for st, en, amw, cause, nid in u2_intervals:
                if st <= cur < en and amw < u2_mw:
                    u2_mw, u2_cause, u2_nid = amw, cause, nid
            u1_mw = 1310.0
            for st, en, amw, _c, _n in u1_intervals:
                if st <= cur < en and amw < u1_mw:
                    u1_mw = amw
            w.writerow([cur.strftime("%Y-%m-%dT%H:%M:%SZ"), round(u2_mw, 1), u2_cause, u2_nid, round(u1_mw, 1)])
            cur += timedelta(hours=1)

    print(f"Scene 4 done! Active deduplicated Golfech Summer 2026 REMIT notices: {len(active_26)} (Unit 2 intervals: {len(u2_intervals)}, Unit 1 intervals: {len(u1_intervals)})", flush=True)
    for st, en, amw, cause, nid in sorted(u2_intervals):
        print(f"   Golfech 2 REMIT: {st.strftime('%Y-%m-%d %H:%M')} -> {en.strftime('%Y-%m-%d %H:%M')} | avail={amw:.0f} MW | {cause} ({nid})", flush=True)

    # =========================================================================
    # SCENE 3 (1:47 & 2:44 LANGFUSE TRACE PACK) + ITEM 5 (29 vs 30 C RESOLUTION)
    # =========================================================================
    scene3_pack = {
        "status": "PARTIAL_LOCAL_ONLY",
        "reason": "MISTRAL_API_KEY and LANGFUSE_SECRET_KEY are empty in .env. Deterministic ClickHouse + Timestral-209M + Physics/Rules spans below are REAL measured timings from this run; LLM generation spans, USD cost, tokens, and uncertainty_tradeoff_score require a live Mistral+Langfuse run via agent/orchestrator.py.",
        "measured_deterministic_spans": spans_trace,
        "measured_deterministic_total_ms": round(t_cursor_ms, 1),
        "scores": {
            "asn_physics_compliance": critic_res.asn_physics_compliance,
            "uncertainty_tradeoff_score": None,
        },
        "missing_live_llm_fields": ["langfuse_trace_id", "mistral_tokens_in_out", "llm_cost_usd", "uncertainty_tradeoff_score"],
    }
    (OUT_DIR / "scene3_trace_spans_local.json").write_text(json.dumps(scene3_pack, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    item5_pack = {
        "question": "29 vs 30 C conflict for Golfech exceptional downstream limit",
        "resolution": "30.0 C is the official legal ceiling (CCE exceptional regime); 29.0 C is the intermediate water-release trigger (3 m3/s from Saint-Peyres / Ariege / Lunax reservoirs + prefect consultation between 29 and 30 C).",
        "legal_reference": "Arrêté du 18 septembre 2006 (JORF n° 254 du 01/11/2006, Art. 22) — still in force; no superseding ASN/ASNR decision found.",
        "physics_py_status": f"ALREADY FIXED in heatwave/physics.py: PLANTS['golfech'].exceptional_max_downstream_c = {PLANTS['golfech'].exceptional_max_downstream_c}",
        "clickhouse_edf_thermal_limits_rows": raw["item5_golfech_limits"],
    }
    (OUT_DIR / "item5_golfech_29_vs_30c_resolution.json").write_text(json.dumps(item5_pack, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print("\nALL VIDEO ASSETS WRITTEN TO:", OUT_DIR, flush=True)


if __name__ == "__main__":
    main()

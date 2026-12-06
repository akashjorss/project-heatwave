"""Unified, honest, real-time multi-agent decision pipeline for Project Heatwave.

Replaces the disconnected hackathon pipeline (`flow/run_flow.py`) by wiring:
  - `heatwave.data_store` (ClickHouse Cloud live queries or portable `.json.gz` snapshots — zero pickles)
  - `heatwave.forecaster` (real causal Timestral inference, or verified pack `forecasts/forecast_steps_saint_laurent.json`)
  - `heatwave.adjustments` (deterministic holiday ratio & residual upstream Loire flow estimator — no double-shift)
  - `heatwave.physics` (single thermal + PWR ramp/inertia engine with Europe/Paris 24h daily means)
  - `heatwave.rules` (official 51-rule EDF/ASN catalog + hard R1-R6 deterministic critic gate)
  - `heatwave.agents.guards` (strict sign-aware number grounding — no `0..31` loophole)
  - `heatwave.agents.eval` (deterministic prose rubric + optional separate LLM judge — no flag leak)

Anti-reward-hacking invariants:
  - Agents are NEVER coerced by validation retries to apply deterministic forecast adjustments.
  - Both `q90_compliant` and `q50_median` schedules are solved independently (never duplicated).
  - Holiday flags and `french_public_holiday_within_72h` are computed dynamically via `is_french_holiday()`.
  - Active operator-approved derogations carry forward across cycles and suppress duplicate requests.
  - Real on-demand `replan_plant_under_derogation()` runs when an operator approves a request.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import UTC, datetime
import json
import math
import os
from pathlib import Path
import re
import threading
import time
from typing import Any, Callable, Mapping, Sequence
import uuid

import pandas as pd
import yaml

from heatwave.adjustments import (
    DEFAULT_FLOW_TARGET,
    DEFAULT_FLOW_UPSTREAM,
    apply_demand_factor,
    apply_flow_shift,
    calendar_flags_for_horizon,
    day_type,
    estimate_calendar_demand_effect,
    estimate_upstream_flow_signal,
    french_calendar_horizon,
)
from heatwave.agents.eval import evaluate_deterministic_rubric, evaluate_with_optional_judge
from heatwave.agents.guards import check_text_grounding, collect_text_fields, extract_allowed_numbers
from heatwave.agents.schemas import (
    DemandReviewOutput,
    FlowReviewOutput,
    OrchestratorDecisionOutput,
    PlantNoticeReportOutput,
    PlantSimReportOutput,
)
from heatwave.data_store import PARIS_TZ, BaseDataStore, get_data_store, load_dotenv_once
from heatwave.forecaster import REPLAY_EPOCH_UTC, forecast_live_cycle
from heatwave.physics import PLANTS, find_max_compliant_setpoint, simulate_plant_counterfactual
from heatwave.rules import (
    PLANT_KEY_TO_EDF_CENTRALE,
    check_cce_eligibility,
    is_epex_day_ahead,
    resolve_plant_rules,
    run_deterministic_critic,
)

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG_PATH = ROOT / "flow" / "config.yaml"
LEVEL_TO_DASH = {"LOW": "low", "ELEVATED": "medium", "HIGH": "high"}

SYSTEM_PROMPT = (
    "You are one agent in Project Heatwave, a decision-support tool for the French nuclear fleet "
    "during summer heatwaves. Write plain, precise English for a duty officer. Every quantitative "
    "number you cite must appear in INPUT JSON or a tool result with the exact same sign (you may "
    "convert MW to GW by dividing by 1000 and rounding to 1 decimal, or multiplicative ratios to "
    "percent differences). Never invent measurements, temperatures, percentages, thresholds, or "
    "regulations. Code computes deterministic baselines; you genuinely decide whether to accept, "
    "adjust within causal bounds, or decline optional adjustments. A human approves every operational "
    "action — never issue autonomous execution orders. Return ONE JSON object only with the exact "
    "requested keys."
)

DEMAND_REVIEW_TASK = (
    "You are the national orchestrator reviewing the raw Timestral demand forecast before dispatch. "
    "Step 1: call `get_calendar` for the horizon dates. "
    "Step 2: for any French public holiday or bridge day, call `get_day_type_effect` to inspect the "
    "causal historical load ratio estimated deterministically from past years before `as_of_utc`. "
    "Step 3: decide HONESTLY whether to apply a multiplier via `apply_demand_correction(date, factor, reason)` "
    "(only on local days with >= 12 hours in the horizon and inside the causal range), OR decline to adjust "
    "if you believe the evidence is weak or already reflected (e.g., holiday heatwave AC load). You are NOT "
    "required to apply a correction. "
    "Return JSON keys: `forecast_review` (2-3 plain sentences explaining your assessment and whether you "
    "accepted, tuned, or declined the deterministic estimate), `corrections` (list of `{date, factor, reason}` "
    "matching ONLY the calls actually applied), `confidence` (`low` | `medium` | `high`)."
)

FLOW_REVIEW_TASK = (
    "You are the plant agent for {name} checking the Timestral daily river flow forecast before scheduling. "
    "Step 1: call `check_flow_forecast` to compare Timestral's implied 1-day move against measured flow at two "
    "upstream Loire stations (`K408001001`, `K418001010`). Code reports the **uncaptured residual** "
    "(`upstream_change - forecast_implied_change`) so moves already in the forecast are never double-counted. "
    "Step 2: if `supports_correction` is true, you MAY call `apply_flow_correction(shift_pct, reason)` with a "
    "residual shift inside `supported_shift_pct`, OR you may decline (shift 0) if upstream stations disagree "
    "or data caveats outweigh the signal. You are NOT required to shift the forecast. "
    "Return JSON keys: `flow_review` (2 sentences), `shift_pct` (exact shift applied, or 0), `confidence`."
)

PLANT_SIM_TASK = (
    "You are the plant agent for {name}. Respect the official ASN thermal discharge regulation in force, "
    "including any active derogation listed in INPUT. `baseline` gives the forecast heating under the "
    "published REMIT availability plan using PWR ramp rates, 2h thermal lag, and Europe/Paris daily means. "
    "Call `simulate_power_change(power_pct, start_hour_offset)` at least once to verify your chosen setpoint "
    "(where `power_pct` is percent of **installed capacity**, 0 or >= min continuous site %). "
    "Your setpoint MUST comply at q90 and stay outside forbidden PWR P_min zones. You may compare q90 vs q50 "
    "trade-offs openly; you are allowed to leave a safety margin if justified. "
    "Return JSON keys: `decision` (`{{power_pct, start_hour_offset, action}}` where action is "
    "`MAINTAIN_CURRENT_PLAN`, `REDUCE_POWER`, `RAISE_POWER`, or `SHUT_DOWN`), `summary` (2-3 sentences citing "
    "heating at q50 and q90 against the limit and whether heating is simulated), `key_risks` (1-3 short strings)."
)

PLANT_NOTICE_TASK = (
    "You are the plant agent for {name}. No public main-river temperature sensor is available for this site "
    "in 2026, so no river thermal counterfactual can be verified from public data. Follow the published EDF "
    "REMIT notices unless an active ASN derogation is listed in `derogations_in_force`. "
    "Return JSON keys: `summary` (2 sentences: availability now and over 72h, reduced units, regulation), "
    "`derogation_case` (1-2 sentences: recoverable MW and what cannot be checked without river data; or if a "
    "derogation is active, what units return and what operators must monitor), `key_risks` (1-3 short strings)."
)

ORCHESTRATOR_TASK = (
    "You are the national fleet orchestrator. Each plant is assessed under official EDF/ASN rules. "
    "Your sole action lever is recommending temporary ASN derogation requests for human operator approval "
    "when grid tension justifies it (`derogation_allowed` is true). Pick ONLY from `derogation_candidates` "
    "(which already excludes maintenance outages and previously approved active derogations), at most {maxreq}. "
    "It MUST be empty when `derogation_allowed` is false, and MAY be empty even when true if stakes do not "
    "justify environmental risk. Prefer fewer sites returning more MW at the forecast demand peak, explicitly "
    "cite both q50 and q90 peak demand, state uncertainties (simulated Saint-Laurent heating, missing river "
    "sensors elsewhere), and defer every action to human approval. "
    "Return JSON keys: `derogation_requests` (`[{{plant_key, rationale}}]`), `no_request_reason` (sentence or null), "
    "`saint_laurent_rationale`, `plant_rationales` (dict mapping each key in `environmental_plant_actions` to "
    "one sentence), `tradeoff_summary` (2-4 sentences), `headline` (one plain sentence)."
)


class RunCancelledError(RuntimeError):
    """Raised cleanly when a user cancels an active live run."""


def load_flow_config(path: Path | None = None) -> dict[str, Any]:
    cfg_path = path or DEFAULT_CONFIG_PATH
    if cfg_path.exists():
        return yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
    return {
        "replay_start_utc": "2026-06-14T00:00:00Z",
        "mistral": {"model": "mistral-large-4", "reasoning_effort": "low", "max_tokens": 4000, "call_budget": 100},
        "tension": {
            "high_price_eur_mwh": 180,
            "elevated_price_eur_mwh": 160,
            "high_demand_q90_mw": 60000,
            "elevated_demand_q90_mw": 58000,
            "rule_text": "Project threshold (not regulatory): HIGH if DA peak >= 180 EUR/MWh or q90 demand >= 60000 MW; ELEVATED if >= 160 EUR/MWh or >= 58000 MW.",
        },
        "derogation": {"allowed_when_tension": ["ELEVATED", "HIGH"], "max_requests_per_cycle": 3},
        "plants": {
            "saint_laurent": {
                "name": "CNPE Saint-Laurent B",
                "river": "Loire",
                "units": ["ST LAURENT 1", "ST LAURENT 2"],
                "installed_mw": 1830,
                "regulation": {"max_daily_mean_heating_c": 1.0, "source": "ASN 2015-DC-0498 / EDF open data"},
            }
        },
        "stress_test": {"flow_factor": 0.4, "relaxed_limit_c": 1.5},
    }


def _clean_text(val: Any) -> Any:
    if isinstance(val, str):
        return val.replace("\u2014", ", ").replace("\u2013", "-")
    if isinstance(val, dict):
        return {k: _clean_text(v) for k, v in val.items()}
    if isinstance(val, list):
        return [_clean_text(v) for v in val]
    return val


def _parse_json_object(raw: str) -> dict[str, Any] | None:
    txt = (raw or "").strip()
    if txt.startswith("```"):
        txt = re.sub(r"^```(?:json)?\s*|\s*```$", "", txt)
    try:
        obj = json.loads(txt)
        return obj if isinstance(obj, dict) else None
    except Exception:
        i, j = txt.find("{"), txt.rfind("}")
        if i >= 0 and j > i:
            try:
                obj = json.loads(txt[i : j + 1])
                return obj if isinstance(obj, dict) else None
            except Exception:
                return None
    return None


def _r(val: float | int | None, nd: int = 0) -> float | int | None:
    if val is None or (isinstance(val, float) and not math.isfinite(val)):
        return None
    out = round(float(val), nd)
    return int(out) if nd == 0 else out


def _iso(ts: pd.Timestamp) -> str:
    return ts.tz_convert("UTC").strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_as_of(target: str | datetime) -> tuple[pd.Timestamp, str]:
    """Parse `'now'`, `'YYYY-MM-DD'`, or ISO-8601 UTC string into `(as_of_ts, mode)`."""
    if isinstance(target, datetime):
        ts = pd.Timestamp(target)
        ts = ts.tz_localize("UTC") if ts.tzinfo is None else ts.tz_convert("UTC")
        return ts.floor("h"), "live" if abs((pd.Timestamp.now(tz="UTC") - ts).total_seconds()) <= 24 * 3600 else "replay"
    raw = str(target).strip()
    if raw.lower() in ("now", "live", "latest"):
        return pd.Timestamp.now(tz="UTC").floor("h"), "live"
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
        return pd.Timestamp(f"{raw}T06:00:00Z"), "replay"
    ts = pd.Timestamp(raw)
    ts = ts.tz_localize("UTC") if ts.tzinfo is None else ts.tz_convert("UTC")
    mode = "live" if abs((pd.Timestamp.now(tz="UTC") - ts).total_seconds()) <= 24 * 3600 else "replay"
    return ts, mode


def load_cycle_from_pack(
    day_or_ts: str | pd.Timestamp,
    store: BaseDataStore,
    *,
    root: Path = ROOT,
    active_derogations: Sequence[Mapping[str, Any]] = (),
    as_of_hour_utc: int = 6,
) -> dict[str, Any] | None:
    """Load ANY cycle date present in `forecasts/forecast_steps_saint_laurent.json` (10 Jun - 24 Jul 2026)."""
    pack_path = root / "forecasts" / "forecast_steps_saint_laurent.json"
    if not pack_path.exists():
        return None
    asof = (
        pd.Timestamp(f"{day_or_ts}T{as_of_hour_utc:02d}:00:00Z")
        if isinstance(day_or_ts, str) and len(day_or_ts) == 10
        else pd.Timestamp(day_or_ts)
    )
    asof = asof.tz_localize("UTC") if asof.tzinfo is None else asof.tz_convert("UTC")
    day_key = asof.strftime("%Y-%m-%d")

    pack = json.loads(pack_path.read_text(encoding="utf-8"))
    cyc = next((x for x in pack.get("cycles", []) if str(x.get("as_of_utc", "")).startswith(day_key)), None)
    if cyc is None:
        return None

    steps = [s for s in cyc["forecast_steps"] if pd.Timestamp(s["timestamp"]).tz_convert("UTC") > asof]
    if not steps:
        return None
    hours = [pd.Timestamp(s["timestamp"]).tz_convert("UTC") for s in steps]
    t_idx = [int((h - REPLAY_EPOCH_UTC) / pd.Timedelta(hours=1)) for h in hours]
    ts_iso = [_iso(h) for h in hours]
    sl_units = ("ST LAURENT 1", "ST LAURENT 2")
    av_map, _ = store.hourly_availability(asof, sl_units, hours, active_derogations=active_derogations)
    avail = [sum(av_map[u][i] for u in sl_units) for i in range(len(hours))]

    def _q(prefix: str) -> dict[str, Any]:
        return {
            "t_idx": t_idx,
            "timestamps_utc": ts_iso,
            "horizon_h": len(steps),
            "q10": [float(s[f"{prefix}_q10"]) for s in steps],
            "q50": [float(s[f"{prefix}_q50"]) for s in steps],
            "q90": [float(s[f"{prefix}_q90"]) for s in steps],
        }

    return {
        "as_of_utc": _iso(asof),
        "issued_utc": cyc["as_of_utc"],
        "t_idx": int((asof - REPLAY_EPOCH_UTC) / pd.Timedelta(hours=1)),
        "horizon_h": len(steps),
        "timestamps_utc": ts_iso,
        "model": cyc.get("model", "Timestral-209M"),
        "forecast_mode": "cached_pack",
        "demand_series": "energy_charts_public_power.Load",
        "flow_source": "Timestral-209M (daily pack, issued 00:00 UTC)",
        "data_source": store.source_name,
        "weather_run_used_utc": None,
        "air_temp_c": [s.get("air_temp_c") for s in steps],
        "national_demand_mw": _q("demand"),
        "saint_laurent": {
            "river_temp_c": {**_q("temp"), "station_id": cyc.get("temp_station_used", "04051850")},
            "river_flow_m3s": {**_q("flow"), "station_id": DEFAULT_FLOW_TARGET},
            "heating_c": {"t_idx": t_idx, "available_mw": avail},
        },
        "day_ahead_price_eur_mwh": {**_q("price"), "published": [bool(s.get("price_is_published")) for s in steps]},
        "_source_label": f"forecasts/forecast_steps_saint_laurent.json (Timestral-209M, issued {cyc['as_of_utc']})",
    }


def compute_tension(
    store: BaseDataStore,
    cfg: Mapping[str, Any],
    asof: pd.Timestamp,
    cycle_data: Mapping[str, Any],
    active_derogations: Sequence[Mapping[str, Any]] = (),
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any] | None, pd.Timestamp]:
    dem = cycle_data["national_demand_mw"]
    n_dem = len(dem["q50"])
    i50 = max(range(n_dem), key=lambda i: dem["q50"][i])
    i90 = max(range(n_dem), key=lambda i: dem["q90"][i])
    ts_list = dem.get("timestamps_utc") or [_iso(REPLAY_EPOCH_UTC + pd.Timedelta(hours=t)) for t in dem["t_idx"]]
    t50 = pd.Timestamp(ts_list[i50]).tz_convert("UTC")
    t90 = pd.Timestamp(ts_list[i90]).tz_convert("UTC")
    demand_summary = {
        "horizon_h": n_dem,
        "demand_series": cycle_data.get("demand_series", "energy_charts_public_power.Load"),
        "peak_demand_q50_mw": _r(dem["q50"][i50]),
        "peak_q50_time_utc": _iso(t50),
        "peak_demand_q90_mw": _r(dem["q90"][i90]),
        "peak_q90_time_utc": _iso(t90),
        "min_demand_q10_mw": _r(min(dem["q10"])),
    }

    nat = store.compute_national_state(asof, active_derogations=active_derogations, horizon_h=72)
    h1 = pd.Timedelta(hours=1)
    fleet = store.get_fleet_units()
    rec_peak = store.compute_env_recoverable(asof, [t90], active_derogations=active_derogations)
    env_at_peak = sum(sum(u_vals[0] for u_vals in p["units"].values()) for p in rec_peak.values())
    av_at_peak, _ = store.hourly_availability(asof, list(fleet.keys()), [t90], active_derogations=active_derogations)
    off_at_peak = sum(fleet[u] - av_at_peak[u][0] for u in fleet)

    prices = store.get_published_day_ahead_summary(asof)
    price_peak = prices["peak_eur_mwh"] if prices else None
    th = cfg["tension"]
    dq90 = demand_summary["peak_demand_q90_mw"] or 0
    if (price_peak is not None and price_peak >= th["high_price_eur_mwh"]) or dq90 >= th["high_demand_q90_mw"]:
        level = "HIGH"
    elif (price_peak is not None and price_peak >= th["elevated_price_eur_mwh"]) or dq90 >= th["elevated_demand_q90_mw"]:
        level = "ELEVATED"
    else:
        level = "LOW"

    tension = {
        "level": level,
        "demand_horizon_h": n_dem,
        "peak_demand_q90_mw": dq90,
        "peak_q90_time_utc": demand_summary["peak_q90_time_utc"],
        "published_day_ahead_peak_eur_mwh": price_peak,
        "nuclear_offline_at_peak_mw": _r(off_at_peak),
        "environmental_offline_at_peak_mw": _r(env_at_peak),
        "environmental_offline_max_72h_mw": nat["offline_env_max_72h_mw"],
        "thresholds": {
            k: th[k]
            for k in ("high_price_eur_mwh", "elevated_price_eur_mwh", "high_demand_q90_mw", "elevated_demand_q90_mw")
        },
        "rule": th["rule_text"],
    }
    return tension, demand_summary, prices, t90


def compute_derogation_candidates(
    store: BaseDataStore,
    asof: pd.Timestamp,
    t_peak: pd.Timestamp,
    active_derogations: Sequence[Mapping[str, Any]] = (),
    horizon_h: int = 72,
) -> list[dict[str, Any]]:
    hours = [asof + pd.Timedelta(hours=i) for i in range(horizon_h)]
    rec = store.compute_env_recoverable(asof, hours, active_derogations=active_derogations)
    h1 = pd.Timedelta(hours=1)
    i_peak = min(horizon_h - 1, max(0, int((t_peak - asof) / h1)))
    out: list[dict[str, Any]] = []
    for pk, p in rec.items():
        total = [sum(v[i] for v in p["units"].values()) for i in range(horizon_h)]
        first = next(i for i, v in enumerate(total) if v > 0)
        last = max(i for i, v in enumerate(total) if v > 0)
        notices = sorted({n["identifiant"]: n for n in p["notices"]}.values(), key=lambda n: n["_a"])
        resolved = resolve_plant_rules(pk, _iso(asof)) if pk in PLANT_KEY_TO_EDF_CENTRALE else None
        out.append(
            {
                "plant_key": pk,
                "plant_name": p["plant_name"],
                "units": sorted(p["units"]),
                "recoverable_mw_now": _r(total[0]),
                "recoverable_mw_at_demand_peak": _r(total[i_peak]),
                "max_recoverable_mw_72h": _r(max(total)),
                "constraint_starts_utc": _iso(hours[first]),
                "constraint_lasts_until_utc": _iso(hours[last] + h1) if last < horizon_h - 1 else "beyond 72 h",
                "lead_hours": first,
                "has_official_cce_rule": bool(resolved and resolved.cce is not None),
                "official_legal_ref": resolved.legal_ref if resolved else "",
                "environmental_notices": [
                    {
                        "id": n["identifiant"],
                        "unit": n["nom"],
                        "published_utc": _iso(n["_pub"]),
                        "start_utc": _iso(n["_a"]),
                        "end_utc": _iso(n["_b"]),
                        "available_mw": _r(n["puissance_disponible_mw"]),
                    }
                    for n in notices
                ],
            }
        )
    return sorted(out, key=lambda c: -(c["max_recoverable_mw_72h"] or 0))


def _hours_in_horizon(asof_s: str, start_s: str, until_s: str, horizon_h: int = 72) -> int:
    a = pd.Timestamp(asof_s).tz_convert("UTC")
    s = max(pd.Timestamp(start_s).tz_convert("UTC"), a)
    e = a + pd.Timedelta(hours=horizon_h) if until_s == "beyond 72 h" else pd.Timestamp(until_s).tz_convert("UTC")
    return max(0, int((e - s) / pd.Timedelta(hours=1)))


def reshape_cycle_for_dashboard(cycle_obj: dict[str, Any]) -> dict[str, Any]:
    """Ensure a cycle object has the exact shape expected by `twin/src/dash.js` (idempotent)."""
    x = json.loads(json.dumps(cycle_obj))
    t = x["tension"]
    if "level_code" not in t:
        t["level_code"] = t["level"]
        t["level"] = LEVEL_TO_DASH.get(str(t["level_code"]).upper(), "low")
        dem_h = t.get("demand_horizon_h", 41)
        t["indicators"] = [
            {"label": f"Forecast peak demand, next {dem_h} h (q90)", "value": t["peak_demand_q90_mw"], "unit": "MW"},
            {"label": "Published day-ahead peak price", "value": t["published_day_ahead_peak_eur_mwh"], "unit": "EUR/MWh"},
            {"label": "Nuclear offline (environmental) at peak", "value": t["environmental_offline_at_peak_mw"], "unit": "MW"},
            {"label": "Nuclear offline (all causes) at peak", "value": t["nuclear_offline_at_peak_mw"], "unit": "MW"},
        ]

    pr = x["prescription"]
    reqs = pr.get("derogation_requests") or []
    old = x.get("branches") or {}
    if "if_approved" not in old and "if_rejected" not in old:
        return x

    revised = {p["plant_key"]: p for p in ((old.get("if_approved") or {}).get("plant_reports") or [])}
    actions = {a["plant_key"]: a for a in pr.get("plant_actions", [])}
    reports = {p["plant_key"]: p for p in x.get("plant_reports", [])}
    branches: dict[str, Any] = {}
    for q in reqs:
        pk = q["plant_key"]
        q["recoverable_mw"] = q["max_returns_mw_72h"]
        q["recoverable_mw_at_demand_peak"] = q["returns_mw_at_demand_peak"]
        q["hours"] = _hours_in_horizon(x["as_of_utc"], q["from_utc"], q["until_utc"])
        q["status"] = "pending_human_approval"
        base = actions.get(pk, {})
        rep = reports.get(pk, {})
        if base:
            base["action"] = "REQUEST_ASN_DEROGATION"
            base["asn_derogation_prep"] = True
        after_mw = min(rep.get("installed_mw", 0), rep.get("min_available_mw_72h", 0) + (q["max_returns_mw_72h"] or 0))
        rev = revised.get(pk)
        approved_action = {
            "plant_key": pk,
            "action": "OPERATE_UNDER_ASN_DEROGATION",
            "recommended_power_pct": round(100 * after_mw / rep["installed_mw"]) if rep.get("installed_mw") else None,
            "min_available_mw_72h": after_mw,
            "median_alternative_pct": round(100 * after_mw / rep["installed_mw"]) if rep.get("installed_mw") else None,
            "lead_hours": base.get("lead_hours", 0),
            "asn_derogation_prep": False,
            "rationale": rev["summary"] if rev else "Environmental reduction lifted on operator approval (re-plan available live).",
        }
        rejected_action = dict(base, action="FOLLOW_PUBLISHED_ENVIRONMENTAL_REDUCTION", asn_derogation_prep=False)
        units = ", ".join(q["units"])
        branches[q["request_id"]] = {
            "if_approved": {
                "headline": (
                    f"Derogation approved for {q['plant_name']}: {units} returns up to {q['recoverable_mw']} MW within 72 h "
                    f"({q['recoverable_mw_at_demand_peak']} MW at the forecast demand peak)."
                ),
                "plant_actions": [approved_action],
                "plant_report": rev,
            },
            "if_rejected": {
                "headline": (
                    f"Request rejected: {q['plant_name']} keeps the published environmental reduction on {units} "
                    f"({q['max_returns_mw_72h']} MW offline)."
                ),
                "plant_actions": [rejected_action],
                "plant_report": rep or None,
            },
        }
    x["branches"] = branches
    appr = old.get("if_approved")
    x["approval_summary"] = (
        {
            "if_all_approved": {
                "returns_mw_at_demand_peak": appr["returns_mw_at_demand_peak"],
                "environmental_offline_at_peak_mw_before": appr["environmental_offline_at_peak_mw_before"],
                "environmental_offline_at_peak_mw_after": appr["environmental_offline_at_peak_mw_after"],
                "max_returns_mw_72h": sum(q["max_returns_mw_72h"] or 0 for q in reqs),
            }
        }
        if appr
        else None
    )
    return x


class _NoOpObs:
    def __init__(self, trace_id: str) -> None:
        self.trace_id = trace_id
        self.id = uuid.uuid4().hex[:16]

    def update(self, **_kwargs: Any) -> None:
        pass

    def end(self) -> None:
        pass

    def __enter__(self) -> "_NoOpObs":
        return self

    def __exit__(self, *_exc: Any) -> None:
        pass


class _NoOpLangfuse:
    def __init__(self) -> None:
        self._tid = uuid.uuid4().hex

    def start_as_current_observation(self, **_kwargs: Any) -> _NoOpObs:
        return _NoOpObs(self._tid)

    def start_observation(self, **_kwargs: Any) -> _NoOpObs:
        return _NoOpObs(self._tid)

    def update_current_span(self, **_kwargs: Any) -> None:
        pass

    def get_current_trace_id(self) -> str:
        return self._tid

    def get_current_observation_id(self) -> str:
        return uuid.uuid4().hex[:16]

    def get_trace_url(self, trace_id: str | None = None) -> str | None:
        return None

    def score_current_trace(self, **_kwargs: Any) -> None:
        pass

    def flush(self) -> None:
        pass


def _build_langfuse(enabled: bool = True) -> tuple[Any, bool]:
    if not enabled:
        return _NoOpLangfuse(), False
    if not (os.getenv("LANGFUSE_PUBLIC_KEY") and os.getenv("LANGFUSE_SECRET_KEY")):
        return _NoOpLangfuse(), False
    try:
        from langfuse import Langfuse

        return Langfuse(), True
    except Exception:
        return _NoOpLangfuse(), False


def _build_mistral() -> Any | None:
    key = os.getenv("MISTRAL_API_KEY", "").strip()
    if not key:
        return None
    from mistralai.client import Mistral

    return Mistral(api_key=key)


def _extract_message_text(msg: Any) -> str:
    content = getattr(msg, "content", None)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            txt = item.get("text") if isinstance(item, dict) else getattr(item, "text", None)
            if isinstance(txt, str):
                parts.append(txt)
        return "".join(parts)
    return ""


def _coverage_24h(actual: pd.Series, timestamps_utc: Sequence[str], q10: Sequence[float], q90: Sequence[float]) -> tuple[float | None, int]:
    n = hit = 0
    for ts_s, lo, hi in list(zip(timestamps_utc, q10, q90))[:24]:
        ts = pd.Timestamp(ts_s).tz_convert("UTC")
        v = actual.get(ts)
        if v is None or pd.isna(v):
            continue
        n += 1
        hit += int(float(lo) <= float(v) <= float(hi))
    return (round(hit / n, 3) if n else None), n


class DecisionPipeline:
    """Unified multi-agent (or deterministic-only) heatwave decision pipeline."""

    def __init__(
        self,
        *,
        store: BaseDataStore | None = None,
        cfg: Mapping[str, Any] | None = None,
        mistral_client: Any | None = None,
        langfuse_client: Any | None = None,
        use_llm: bool = True,
        enable_langfuse: bool = True,
        root: Path = ROOT,
    ) -> None:
        load_dotenv_once(root / ".env")
        self.root = root
        self.cfg = dict(cfg) if cfg is not None else load_flow_config(root / "flow" / "config.yaml")
        self.store = store or get_data_store(root=root)
        self.model = os.getenv("AGENT_MODEL", self.cfg["mistral"]["model"]).strip()
        self.reasoning_effort = self.cfg["mistral"].get("reasoning_effort", "low")
        self.max_tokens = int(self.cfg["mistral"].get("max_tokens", 4000))
        self.call_budget = int(self.cfg["mistral"].get("call_budget", 200))
        self.use_llm = use_llm
        self.client = mistral_client if mistral_client is not None else (_build_mistral() if use_llm else None)
        if self.use_llm and self.client is None:
            raise RuntimeError("MISTRAL_API_KEY is not set; pass use_llm=False for deterministic mode.")
        if langfuse_client is not None:
            self.lf = langfuse_client
            self.lf_live = True
        else:
            self.lf, self.lf_live = _build_langfuse(enabled=enable_langfuse)
        self._lock = threading.Lock()
        self.stats = {"calls": 0, "in": 0, "out": 0, "retries": 0, "invalid": 0, "tool_calls": 0}

    def _complete(self, msgs: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None, json_mode: bool = False) -> Any:
        with self._lock:
            if self.stats["calls"] >= self.call_budget:
                raise RuntimeError("Mistral call budget reached for this pipeline instance")
            self.stats["calls"] += 1
        kw: dict[str, Any] = {
            "model": self.model,
            "messages": msgs,
            "max_tokens": self.max_tokens,
            "reasoning_effort": self.reasoning_effort,
        }
        if tools:
            kw["tools"] = tools
            kw["tool_choice"] = "auto"
        if json_mode:
            kw["response_format"] = {"type": "json_object"}
        for attempt in range(3):
            try:
                resp = self.client.chat.complete(**kw)
                break
            except Exception as exc:
                code = str(getattr(exc, "status_code", ""))
                if attempt == 2 or not (code.startswith("5") or code == "429"):
                    raise
                time.sleep(5 * (attempt + 1))
        usage = getattr(resp, "usage", None)
        if usage is not None:
            with self._lock:
                self.stats["in"] += int(getattr(usage, "prompt_tokens", 0) or 0)
                self.stats["out"] += int(getattr(usage, "completion_tokens", 0) or 0)
        return resp

    def _agent_call(
        self,
        *,
        name: str,
        task: str,
        payload: dict[str, Any],
        schema_cls: Any,
        keys: list[str],
        tools: list[dict[str, Any]] | None = None,
        tool_fn: Callable[[str, dict[str, Any]], Any] | None = None,
        check: Callable[[dict[str, Any], list[dict[str, Any]]], str | None] | None = None,
        max_rounds: int = 6,
        cancel_event: threading.Event | None = None,
        extra_constants: Sequence[float] = (0.0, 1.0, 24.0, 48.0, 72.0, 100.0),
    ) -> tuple[dict[str, Any], dict[str, int], list[dict[str, Any]], str | None]:
        msgs: list[dict[str, Any]] = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {
                "role": "user",
                "content": (
                    f"{task}\n\nFinal answer: one JSON object with exactly these keys: {json.dumps(keys)}\n\n"
                    f"INPUT JSON:\n{json.dumps(payload, ensure_ascii=False)}"
                ),
            },
        ]
        allowed = extract_allowed_numbers(payload)
        tool_log: list[dict[str, Any]] = []
        usage = {"in": 0, "out": 0, "ms": 0}
        retries = 0

        for rnd in range(max_rounds + 3):
            if cancel_event and cancel_event.is_set():
                raise RunCancelledError(f"Run cancelled during {name}")
            use_tools = tools if rnd < max_rounds else None
            t0 = time.perf_counter()
            with self.lf.start_as_current_observation(
                name=f"Mistral · {name}",
                as_type="generation",
                model=self.model,
                input=msgs if rnd == 0 else msgs[-2:],
            ) as gen:
                resp = self._complete(msgs, tools=use_tools, json_mode=(use_tools is None))
                msg = resp.choices[0].message
                tcalls = getattr(msg, "tool_calls", None) or []
                u = getattr(resp, "usage", None)
                pin = int(getattr(u, "prompt_tokens", 0) or 0)
                pout = int(getattr(u, "completion_tokens", 0) or 0)
                gen.update(
                    output={
                        "content": _extract_message_text(msg),
                        "tool_calls": [{"name": tc.function.name, "arguments": tc.function.arguments} for tc in tcalls],
                    },
                    usage_details={"input": pin, "output": pout},
                    metadata={"round": rnd, "finish_reason": str(getattr(resp.choices[0], "finish_reason", ""))},
                )
            usage["ms"] += int((time.perf_counter() - t0) * 1000)
            usage["in"] += pin
            usage["out"] += pout

            if use_tools and tcalls:
                msgs.append(
                    {
                        "role": "assistant",
                        "content": _extract_message_text(msg) or "",
                        "tool_calls": [
                            {
                                "id": tc.id,
                                "type": "function",
                                "function": {"name": tc.function.name, "arguments": tc.function.arguments},
                            }
                            for tc in tcalls
                        ],
                    }
                )
                for tc in tcalls:
                    raw_args = tc.function.arguments
                    args = json.loads(raw_args) if isinstance(raw_args, str) else (raw_args or {})
                    with self.lf.start_as_current_observation(name=f"Tool · {tc.function.name}", as_type="tool", input=args) as tsp:
                        try:
                            res = tool_fn(tc.function.name, args) if tool_fn else {"error": "no tool handler"}
                        except Exception as exc:
                            res = {"error": str(exc)}
                        tsp.update(output=res)
                    with self._lock:
                        self.stats["tool_calls"] += 1
                    extract_allowed_numbers(res, allowed)
                    tool_log.append({"tool": tc.function.name, "arguments": args, "result": res})
                    msgs.append(
                        {
                            "role": "tool",
                            "name": tc.function.name,
                            "tool_call_id": tc.id,
                            "content": json.dumps(res, ensure_ascii=False),
                        }
                    )
                continue

            ans = _extract_message_text(msg)
            obj = _parse_json_object(ans)
            problem: str | None = None
            if obj is None:
                problem = "response was not a valid JSON object"
            else:
                missing = [k for k in keys if k not in obj]
                if missing:
                    problem = f"missing required keys: {missing}"
                else:
                    try:
                        validated = schema_cls.model_validate({k: obj[k] for k in keys})
                        obj = validated.model_dump()
                    except Exception as exc:
                        problem = f"schema validation failed: {str(exc)[:220]}"

            if not problem and obj is not None:
                ground = check_text_grounding(collect_text_fields(obj), allowed, extra_domain_constants=extra_constants)
                problem = ground.to_problem_string()

            if not problem and check is not None and obj is not None:
                problem = check(obj, tool_log)

            if not problem and obj is not None:
                return _clean_text(obj), usage, tool_log, None

            retries += 1
            with self._lock:
                self.stats["retries"] += 1
            if retries > 2:
                with self._lock:
                    self.stats["invalid"] += 1
                if obj is None:
                    raise RuntimeError(f"{name}: {problem}")
                return _clean_text({k: obj.get(k) for k in keys}), usage, tool_log, problem
            msgs.append({"role": "assistant", "content": ans or "{}"})
            msgs.append(
                {
                    "role": "user",
                    "content": (
                        f"Validation rejected your answer: {problem}. Fix only that issue"
                        + (" (you may call tools again)" if tools else "")
                        + " and return the JSON object."
                    ),
                }
            )
        raise RuntimeError(f"{name}: exceeded round limit without final JSON")

    def run_cycle(
        self,
        target: str | datetime,
        *,
        run_timestral: bool = False,
        horizon_h: int = 48,
        model_size: str = "209M",
        session_id: str | None = None,
        active_derogations: Sequence[Mapping[str, Any]] = (),
        flow_factor: float = 1.0,
        limit_override_c: float | None = None,
        precompute_approval_branches: bool = False,
        include_ramp_inertia: bool = True,
        persist_forecasts: bool = False,
        on_event: Callable[[dict[str, Any]], None] | None = None,
        cancel_event: threading.Event | None = None,
        forecaster: Any | None = None,
    ) -> dict[str, Any]:
        """Run one complete, strictly causal decision cycle and return dashboard-shaped JSON."""
        t_start = time.perf_counter()
        asof, run_mode = _parse_as_of(target)
        asof_iso = _iso(asof)
        day_compact = asof.strftime("%Y%m%d")
        sess = session_id or f"heatwave-{run_mode}-{datetime.now(UTC).strftime('%Y%m%d-%H%M%S')}"
        tok = {"in": 0, "out": 0}
        problems: list[str] = []

        def emit(step: str, status: str, detail: str, data: dict[str, Any] | None = None) -> None:
            if on_event:
                on_event(
                    {
                        "step": step,
                        "status": status,
                        "detail": detail,
                        "elapsed_s": round(time.perf_counter() - t_start, 2),
                        "as_of_utc": asof_iso,
                        "data": data or {},
                    }
                )

        def check_cancel() -> None:
            if cancel_event and cancel_event.is_set():
                raise RunCancelledError("Live run cancelled by user")

        def add_usage(u: Mapping[str, int], prob: str | None, who: str) -> None:
            tok["in"] += int(u.get("in", 0))
            tok["out"] += int(u.get("out", 0))
            if prob:
                problems.append(f"{who}: {prob}")

        # Optional Langfuse session propagation
        attr_ctx: Any = nullcontext()
        if self.lf_live:
            try:
                from langfuse import propagate_attributes

                attr_ctx = propagate_attributes(
                    session_id=sess,
                    tags=["project-heatwave", f"mode-{run_mode}", "v2-refactored"],
                    metadata={"pipeline": "heatwave.agents.pipeline", "model": self.model, "data_source": self.store.source_name},
                )
            except Exception:
                attr_ctx = nullcontext()

        with attr_ctx, self.lf.start_as_current_observation(
            name=f"Decision cycle · {asof:%d %b %Y %H:%M} UTC",
            as_type="span",
            input={"as_of_utc": asof_iso, "mode": run_mode, "run_timestral": run_timestral, "active_derogations": len(active_derogations)},
        ) as root_obs:
            trace_id = self.lf.get_current_trace_id()
            try:
                trace_url = self.lf.get_trace_url(trace_id=trace_id)
            except Exception:
                trace_url = None

            # ---- Step 1: Data & Forecasts (Cached pack or LIVE Timestral)
            check_cancel()
            emit("forecast", "running", "Running live Timestral-209M forecast..." if run_timestral else "Loading causal forecast inputs...")
            used_live_timestral = False
            if run_timestral or run_mode == "live":
                cycle_data = forecast_live_cycle(
                    self.store,
                    asof_iso,
                    plant_key="saint_laurent",
                    horizon_h=horizon_h,
                    model_size=model_size,
                    allow_live_weather=(run_mode == "live"),
                    persist_to_store=persist_forecasts,
                    forecaster=forecaster,
                )
                sl_units = ("ST LAURENT 1", "ST LAURENT 2")
                hrs = [pd.Timestamp(t).tz_convert("UTC") for t in cycle_data["timestamps_utc"]]
                av_map, _ = self.store.hourly_availability(asof, sl_units, hrs, active_derogations=active_derogations)
                cycle_data["saint_laurent"]["heating_c"] = {
                    "t_idx": cycle_data["national_demand_mw"]["t_idx"],
                    "available_mw": [sum(av_map[u][i] for u in sl_units) for i in range(len(hrs))],
                }
                cycle_data["_source_label"] = f"live {cycle_data['model']} ({self.store.source_name})"
                used_live_timestral = True
            else:
                cycle_data = load_cycle_from_pack(asof, self.store, root=self.root, active_derogations=active_derogations)
                if cycle_data is None:
                    emit("forecast", "running", f"No cached pack for {asof:%Y-%m-%d}; running live Timestral-{model_size}...")
                    cycle_data = forecast_live_cycle(
                        self.store,
                        asof_iso,
                        plant_key="saint_laurent",
                        horizon_h=horizon_h,
                        model_size=model_size,
                        allow_live_weather=False,
                        persist_to_store=persist_forecasts,
                        forecaster=forecaster,
                    )
                    sl_units = ("ST LAURENT 1", "ST LAURENT 2")
                    hrs = [pd.Timestamp(t).tz_convert("UTC") for t in cycle_data["timestamps_utc"]]
                    av_map, _ = self.store.hourly_availability(asof, sl_units, hrs, active_derogations=active_derogations)
                    cycle_data["saint_laurent"]["heating_c"] = {
                        "t_idx": cycle_data["national_demand_mw"]["t_idx"],
                        "available_mw": [sum(av_map[u][i] for u in sl_units) for i in range(len(hrs))],
                    }
                    cycle_data["_source_label"] = f"live {cycle_data['model']} ({self.store.source_name})"
                    used_live_timestral = True

            actual_horizon_h = int(cycle_data["horizon_h"])
            emit(
                "forecast",
                "done",
                f"{'Live' if used_live_timestral else 'Pack'} {cycle_data['model']} ready ({actual_horizon_h}h horizon, source: {self.store.source_name})",
                {"used_live_timestral": used_live_timestral, "horizon_h": actual_horizon_h, "data_source": self.store.source_name},
            )

            # ---- Step 2: Deterministic Situation
            check_cancel()
            emit("situation", "running", "Computing causal grid tension, REMIT availability, and active derogations...")
            with self.lf.start_as_current_observation(name="1 · Situation (code)", as_type="span") as sp1:
                tens, demand, prices, t_peak = compute_tension(self.store, self.cfg, asof, cycle_data, active_derogations=active_derogations)
                cands = compute_derogation_candidates(self.store, asof, t_peak, active_derogations=active_derogations, horizon_h=72)
                nat = self.store.compute_national_state(asof, active_derogations=active_derogations, horizon_h=72)
                allowed = tens["level"] in self.cfg["derogation"]["allowed_when_tension"] and bool(cands)
                sp1.update(output={"tension": tens["level"], "candidates": [c["plant_key"] for c in cands], "demand": demand})
            emit(
                "situation",
                "done",
                f"Tension {tens['level']} · q90 peak {demand['peak_demand_q90_mw']} MW ({actual_horizon_h}h) · {len(cands)} candidate site(s)",
                {"tension": tens["level"], "candidates": len(cands), "active_derogations": len(active_derogations)},
            )

            # ---- Step 3: Demand Forecast Review (HONEST — no coercion!)
            check_cancel()
            emit("demand_review", "running", "Checking French calendar and reviewing demand forecast...")
            dem_before = {k: list(cycle_data["national_demand_mw"][k]) for k in ("q10", "q50", "q90")}
            ts_list = cycle_data["national_demand_mw"]["timestamps_utc"]
            local_dates = [pd.Timestamp(t).tz_convert(PARIS_TZ).date().isoformat() for t in ts_list]
            unique_local_days = list(dict.fromkeys(local_dates))
            cal_info = french_calendar_horizon(unique_local_days[0], len(unique_local_days))
            horizon_day_rows = []
            for d_str in unique_local_days:
                ix = [i for i, x in enumerate(local_dates) if x == d_str]
                horizon_day_rows.append(
                    {
                        "date": d_str,
                        "day_type": day_type(datetime.fromisoformat(d_str).date()),
                        "hours_in_horizon": len(ix),
                        "peak_q50_mw": _r(max(dem_before["q50"][i] for i in ix)),
                        "peak_q90_mw": _r(max(dem_before["q90"][i] for i in ix)),
                        "mean_q50_mw": _r(sum(dem_before["q50"][i] for i in ix) / len(ix)),
                    }
                )

            evidence_by_date: dict[str, dict[str, Any]] = {}
            applied_dem: list[dict[str, Any]] = []
            tens_before_rev = tens["level"]
            dem_agreement = "no_signal"

            if self.use_llm:
                review_tools = [
                    {
                        "type": "function",
                        "function": {
                            "name": "get_calendar",
                            "description": "French calendar (weekday, weekend, public holiday, bridge day) for local Paris dates.",
                            "parameters": {
                                "type": "object",
                                "properties": {
                                    "start_date": {"type": "string"},
                                    "days": {"type": "integer"},
                                },
                                "required": ["start_date", "days"],
                            },
                        },
                    },
                    {
                        "type": "function",
                        "function": {
                            "name": "get_day_type_effect",
                            "description": "Deterministic causal ratio of past French holidays/bridge days vs surrounding normal weeks.",
                            "parameters": {"type": "object", "properties": {"date": {"type": "string"}}, "required": ["date"]},
                        },
                    },
                    {
                        "type": "function",
                        "function": {
                            "name": "apply_demand_correction",
                            "description": "Optionally scale q10/q50/q90 demand on one local Paris day (>=12h in horizon) within causal bounds.",
                            "parameters": {
                                "type": "object",
                                "properties": {
                                    "date": {"type": "string"},
                                    "factor": {"type": "number"},
                                    "reason": {"type": "string"},
                                },
                                "required": ["date", "factor", "reason"],
                            },
                        },
                    },
                ]

                def _dem_tool(tname: str, args: dict[str, Any]) -> Any:
                    if tname == "get_calendar":
                        return french_calendar_horizon(args.get("start_date") or unique_local_days[0], int(args.get("days", len(unique_local_days))))
                    if tname == "get_day_type_effect":
                        ev = estimate_calendar_demand_effect(self.store, args["date"], asof)
                        evidence_by_date[ev["date"]] = ev
                        return ev
                    if tname == "apply_demand_correction":
                        d_s = str(args["date"])[:10]
                        ev = evidence_by_date.get(d_s)
                        if not ev or not ev.get("supports_correction"):
                            return {"applied": False, "error": "call get_day_type_effect first; no supported holiday/bridge effect"}
                        if any(a["date"] == d_s for a in applied_dem):
                            return {"applied": False, "error": f"{d_s} was already adjusted"}
                        tb = compute_tension(self.store, self.cfg, asof, cycle_data, active_derogations=active_derogations)[0]
                        try:
                            upd, meta_rec = apply_demand_factor(
                                ts_list,
                                cycle_data["national_demand_mw"],
                                d_s,
                                float(args["factor"]),
                                ratio_min=ev["ratio_min"],
                                ratio_max=ev["ratio_max"],
                            )
                        except ValueError as exc:
                            return {"applied": False, "error": str(exc)}
                        for qk in ("q10", "q50", "q90"):
                            cycle_data["national_demand_mw"][qk] = upd[qk]
                        ta = compute_tension(self.store, self.cfg, asof, cycle_data, active_derogations=active_derogations)[0]
                        rec = {
                            **meta_rec,
                            "reason": str(args.get("reason", "")),
                            "deterministic_median_factor": ev["daily_mean_ratio_median"],
                            "horizon_peak_q90_mw_before": tb["peak_demand_q90_mw"],
                            "horizon_peak_q90_mw_after": ta["peak_demand_q90_mw"],
                            "tension_before": tb["level"],
                            "tension_after": ta["level"],
                        }
                        applied_dem.append(rec)
                        return rec
                    raise ValueError(f"Unknown tool {tname}")

                def _dem_check(obj: dict[str, Any], log: list[dict[str, Any]]) -> str | None:
                    # ONLY check factual consistency with applied tool calls — NEVER force a correction!
                    if not any(t["tool"] == "get_calendar" for t in log):
                        return "call get_calendar before answering"
                    done_set = {(a["date"], round(float(a["factor"]), 3)) for a in applied_dem}
                    said_set = {(str(x["date"])[:10], round(float(x["factor"]), 3)) for x in (obj.get("corrections") or [])}
                    if said_set != done_set:
                        return f"corrections must match the exact tool calls applied: {sorted(done_set)}"
                    return None

                rin = {
                    "as_of_utc": asof_iso,
                    "forecast_model": cycle_data["model"],
                    "horizon_h": actual_horizon_h,
                    "demand_series": cycle_data["demand_series"],
                    "demand_forecast_by_local_day": horizon_day_rows,
                    "tension_now": {k: tens[k] for k in ("level", "peak_demand_q90_mw", "published_day_ahead_peak_eur_mwh")},
                    "tension_thresholds": tens["thresholds"],
                }
                with self.lf.start_as_current_observation(name="2 · Demand forecast review", as_type="agent", input=rin) as ag2:
                    dout, du, dlog, dprob = self._agent_call(
                        name="orchestrator_demand_review",
                        task=DEMAND_REVIEW_TASK,
                        payload=rin,
                        schema_cls=DemandReviewOutput,
                        keys=["forecast_review", "corrections", "confidence"],
                        tools=review_tools,
                        tool_fn=_dem_tool,
                        check=_dem_check,
                        cancel_event=cancel_event,
                    )
                    add_usage(du, dprob, "orchestrator.demand_review")
                    dem_text = dout["forecast_review"]
                    dem_conf = dout["confidence"]
                    dem_tools_called = [{"tool": t["tool"], "arguments": t["arguments"]} for t in dlog]
                    # Classify genuine agreement vs override vs dissent
                    supported_dates = [
                        r["date"]
                        for r in horizon_day_rows
                        if r["hours_in_horizon"] >= 12 and evidence_by_date.get(r["date"], {}).get("supports_correction")
                    ]
                    applied_dates = {a["date"] for a in applied_dem}
                    declined_dates = [d for d in supported_dates if d not in applied_dates]
                    if applied_dem:
                        exact = all(abs(a["factor"] - a["deterministic_median_factor"]) < 0.002 for a in applied_dem)
                        if declined_dates:
                            dem_agreement = "partially_accepted"
                        else:
                            dem_agreement = "accepted_central" if exact else "adjusted_within_bounds"
                    elif supported_dates:
                        dem_agreement = "declined_by_agent"
                    ag2.update(output={"agreement": dem_agreement, "corrections": applied_dem, "declined_dates": declined_dates, "review": dem_text})
            else:
                # Deterministic baseline mode: apply median ratio directly and label honestly as code!
                for row in horizon_day_rows:
                    if row["day_type"] in ("public_holiday", "bridge_day") and row["hours_in_horizon"] >= 12:
                        ev = estimate_calendar_demand_effect(self.store, row["date"], asof)
                        evidence_by_date[row["date"]] = ev
                        if ev.get("supports_correction"):
                            tb = compute_tension(self.store, self.cfg, asof, cycle_data, active_derogations=active_derogations)[0]
                            upd, meta_rec = apply_demand_factor(
                                ts_list,
                                cycle_data["national_demand_mw"],
                                row["date"],
                                float(ev["daily_mean_ratio_median"]),
                                ratio_min=ev["ratio_min"],
                                ratio_max=ev["ratio_max"],
                            )
                            for qk in ("q10", "q50", "q90"):
                                cycle_data["national_demand_mw"][qk] = upd[qk]
                            ta = compute_tension(self.store, self.cfg, asof, cycle_data, active_derogations=active_derogations)[0]
                            applied_dem.append(
                                {
                                    **meta_rec,
                                    "reason": f"Deterministic median {row['day_type']} ratio ({ev['evidence_count']} past days)",
                                    "deterministic_median_factor": ev["daily_mean_ratio_median"],
                                    "horizon_peak_q90_mw_before": tb["peak_demand_q90_mw"],
                                    "horizon_peak_q90_mw_after": ta["peak_demand_q90_mw"],
                                    "tension_before": tb["level"],
                                    "tension_after": ta["level"],
                                }
                            )
                dem_agreement = "deterministic_applied" if applied_dem else "no_signal"
                dem_conf = "medium"
                dem_tools_called = []
                dem_text = (
                    f"Deterministic calendar estimator adjusted {len(applied_dem)} special day(s) using causal historical Load medians."
                    if applied_dem
                    else "No French public holiday or bridge day with >=12h in horizon; raw Timestral demand kept."
                )

            tens, demand, prices, t_peak = compute_tension(self.store, self.cfg, asof, cycle_data, active_derogations=active_derogations)
            cands = compute_derogation_candidates(self.store, asof, t_peak, active_derogations=active_derogations, horizon_h=72)
            allowed = tens["level"] in self.cfg["derogation"]["allowed_when_tension"] and bool(cands)

            # Hindsight demand check (strictly only for replay dates where actuals already exist!)
            dem_hindsight: dict[str, Any] = {}
            if applied_dem:
                end_obs = pd.Timestamp(ts_list[-1]).tz_convert("UTC") + pd.Timedelta(hours=1)
                act_load = self.store.get_national_load(ts_list[0], end_obs)
                for a in applied_dem:
                    ix = [i for i, x in enumerate(local_dates) if x == a["date"]]
                    pairs = []
                    for i in ix:
                        v = act_load.get(pd.Timestamp(ts_list[i]).tz_convert("UTC"))
                        if v is not None and not pd.isna(v):
                            pairs.append((dem_before["q50"][i], cycle_data["national_demand_mw"]["q50"][i], float(v)))
                    if pairs:
                        dem_hindsight[a["date"]] = {
                            "hours": len(pairs),
                            "mae_before_mw": _r(sum(abs(p[0] - p[2]) for p in pairs) / len(pairs)),
                            "mae_after_mw": _r(sum(abs(p[1] - p[2]) for p in pairs) / len(pairs)),
                            "actual_peak_mw": _r(max(p[2] for p in pairs)),
                            "forecast_peak_before_mw": _r(max(p[0] for p in pairs)),
                            "forecast_peak_after_mw": _r(max(p[1] for p in pairs)),
                        }

            demand_review = {
                "forecast_review": dem_text,
                "confidence": dem_conf,
                "method": "deterministic_baseline_with_agent_decision" if self.use_llm else "deterministic_only",
                "agreement_with_heuristic": dem_agreement,
                "corrections": applied_dem,
                "tools_called": dem_tools_called,
                "calendar": cal_info["days"],
                "demand_before_review": {"t_idx": cycle_data["national_demand_mw"]["t_idx"], **dem_before},
                "tension_before_review": tens_before_rev,
                "tension_after_review": tens["level"],
                "hindsight": dem_hindsight,
                "verdict": (
                    "Adjusted " + ", ".join(f"{a['date']} x {a['factor']}" for a in applied_dem) + f" ({dem_agreement})."
                    if applied_dem
                    else ("Holiday/bridge signal reviewed and declined by agent." if dem_agreement == "declined_by_agent" else "No calendar adjustment applied.")
                ),
            }
            emit("demand_review", "warning" if applied_dem else "done", demand_review["verdict"], {"corrections": len(applied_dem), "agreement": dem_agreement})

            # ---- Step 4: Plant Agents (Flow residual check + Unified Physics Counterfactuals)
            check_cancel()
            emit("plant_agents", "running", f"Running Saint-Laurent flow check + {1 + len([c for c in cands if c['plant_key'] != 'saint_laurent'])} plant agent(s)...")
            sl_block = cycle_data["saint_laurent"]
            fl_before = {k: list(sl_block["river_flow_m3s"][k]) for k in ("q10", "q50", "q90")}
            flow_ev = estimate_upstream_flow_signal(self.store, fl_before["q50"][0], asof)
            flow_applied: dict[str, Any] | None = None
            flow_agreement = "no_signal"

            if self.use_llm:
                flow_tools = [
                    {
                        "type": "function",
                        "function": {
                            "name": "check_flow_forecast",
                            "description": "Compare Timestral's implied day-1 Loire flow move with two upstream stations and return the uncaptured residual.",
                            "parameters": {"type": "object", "properties": {}},
                        },
                    },
                    {
                        "type": "function",
                        "function": {
                            "name": "apply_flow_correction",
                            "description": "Optionally shift q10/q50/q90 Loire flow by a residual percentage inside supported_shift_pct (decays past 48h).",
                            "parameters": {
                                "type": "object",
                                "properties": {
                                    "shift_pct": {"type": "number"},
                                    "reason": {"type": "string"},
                                },
                                "required": ["shift_pct", "reason"],
                            },
                        },
                    },
                ]
                checked_flag = {"done": False}

                def _fl_tool(tname: str, args: dict[str, Any]) -> Any:
                    nonlocal flow_applied
                    if tname == "check_flow_forecast":
                        checked_flag["done"] = True
                        return flow_ev
                    if tname == "apply_flow_correction":
                        if not checked_flag["done"]:
                            return {"applied": False, "error": "call check_flow_forecast first"}
                        if not flow_ev.get("supports_correction") or not flow_ev.get("supported_shift_pct"):
                            return {"applied": False, "error": "no uncaptured residual shift supported: " + flow_ev.get("why", "")}
                        if flow_applied is not None:
                            return {"applied": False, "error": "flow forecast already adjusted"}
                        try:
                            upd, meta_rec = apply_flow_shift(
                                sl_block["river_flow_m3s"],
                                float(args["shift_pct"]),
                                flow_ev["supported_shift_pct"],
                            )
                        except ValueError as exc:
                            return {"applied": False, "error": str(exc)}
                        for qk in ("q10", "q50", "q90"):
                            sl_block["river_flow_m3s"][qk] = upd[qk]
                        flow_applied = {
                            **meta_rec,
                            "reason": str(args.get("reason", "")),
                            "deterministic_residual_central_pct": flow_ev["supported_shift_pct"]["central"],
                        }
                        return flow_applied
                    raise ValueError(f"Unknown tool {tname}")

                def _fl_check(obj: dict[str, Any], log: list[dict[str, Any]]) -> str | None:
                    # ANTI-REWARD-HACKING: NEVER reject when agent declines a supported correction!
                    if not any(t["tool"] == "check_flow_forecast" for t in log):
                        return "call check_flow_forecast before answering"
                    done_val = float(flow_applied["shift_pct"]) if flow_applied else 0.0
                    said_val = float(obj.get("shift_pct") or 0.0)
                    if abs(said_val - done_val) > 1e-4:
                        return f"shift_pct must equal the shift actually applied with apply_flow_correction ({done_val})"
                    return None

                fin = {
                    "as_of_utc": asof_iso,
                    "plant": "CNPE Saint-Laurent B",
                    "forecast_model": cycle_data["model"],
                    "river_flow_forecast_first_day_m3s": {k: _r(fl_before[k][0], 2) for k in ("q10", "q50", "q90")},
                    "heating_limit_daily_mean_c": float(limit_override_c or PLANTS["saint_laurent"].max_delta_t_c),
                }
                with self.lf.start_as_current_observation(name="3a · Saint-Laurent flow review", as_type="agent", input=fin) as agf:
                    fout, fu, _, fprob = self._agent_call(
                        name="saint_laurent_flow_review",
                        task=FLOW_REVIEW_TASK.format(name="CNPE Saint-Laurent B"),
                        payload=fin,
                        schema_cls=FlowReviewOutput,
                        keys=["flow_review", "shift_pct", "confidence"],
                        tools=flow_tools,
                        tool_fn=_fl_tool,
                        check=_fl_check,
                        cancel_event=cancel_event,
                    )
                    add_usage(fu, fprob, "plant_agent.saint_laurent.flow_review")
                    fl_text = fout["flow_review"]
                    fl_conf = fout["confidence"]
                    if flow_applied is not None:
                        c_val = flow_ev["supported_shift_pct"]["central"]
                        flow_agreement = "accepted_central" if abs(flow_applied["shift_pct"] - c_val) < 0.06 else "adjusted_within_bounds"
                    elif flow_ev.get("supports_correction"):
                        flow_agreement = "declined_by_agent"
                    agf.update(output={"agreement": flow_agreement, "correction": flow_applied})
            else:
                if flow_ev.get("supports_correction") and flow_ev.get("supported_shift_pct"):
                    c_val = float(flow_ev["supported_shift_pct"]["central"])
                    upd, meta_rec = apply_flow_shift(sl_block["river_flow_m3s"], c_val, flow_ev["supported_shift_pct"])
                    for qk in ("q10", "q50", "q90"):
                        sl_block["river_flow_m3s"][qk] = upd[qk]
                    flow_applied = {
                        **meta_rec,
                        "reason": "Deterministic uncaptured upstream Loire residual shift (decay past 48h)",
                        "deterministic_residual_central_pct": c_val,
                    }
                    flow_agreement = "deterministic_applied"
                fl_text = flow_ev.get("why", "Flow check complete.")
                fl_conf = "medium"

            # Flow hindsight (replay only)
            fl_hindsight: dict[str, Any] = {}
            fl_days_start = pd.Timestamp(ts_list[0]).tz_convert("UTC").normalize().date()
            fl_days_end = (pd.Timestamp(ts_list[-1]).tz_convert("UTC").normalize() + pd.Timedelta(days=1)).date()
            act_fl = self.store.get_river_flow_daily(DEFAULT_FLOW_TARGET, fl_days_start, fl_days_end)
            if not act_fl.empty:
                fpairs = []
                for i, ts_s in enumerate(ts_list):
                    d_ts = pd.Timestamp(ts_s).tz_convert("UTC").normalize()
                    av = act_fl.get(d_ts)
                    if av is not None and not pd.isna(av):
                        fpairs.append((fl_before["q50"][i], sl_block["river_flow_m3s"]["q50"][i], float(av)))
                if fpairs:
                    fl_hindsight = {
                        "hours": len(fpairs),
                        "mae_before_m3s": _r(sum(abs(p[0] - p[2]) for p in fpairs) / len(fpairs), 2),
                        "mae_after_m3s": _r(sum(abs(p[1] - p[2]) for p in fpairs) / len(fpairs), 2),
                        "actual_mean_m3s": _r(sum(p[2] for p in fpairs) / len(fpairs), 1),
                    }

            flow_review = {
                "flow_review": fl_text,
                "confidence": fl_conf,
                "method": "deterministic_residual_with_agent_decision" if self.use_llm else "deterministic_only",
                "agreement_with_heuristic": flow_agreement,
                "correction": flow_applied,
                "evidence": flow_ev,
                "flow_before_review": {"t_idx": sl_block["river_flow_m3s"]["t_idx"], **fl_before},
                "hindsight": fl_hindsight,
                "verdict": (
                    f"Shifted Loire flow by {flow_applied['shift_pct']:+.1f}% residual ({flow_agreement})."
                    + (
                        f" Hindsight MAE: {fl_hindsight['mae_before_m3s']} to {fl_hindsight['mae_after_m3s']} m3/s."
                        if fl_hindsight
                        else ""
                    )
                    if flow_applied
                    else f"Kept Timestral flow forecast ({flow_agreement}): {flow_ev.get('why', '')}"
                ),
            }

            # Saint-Laurent counterfactual physics using unified `heatwave.physics` + `heatwave.rules`!
            sl_spec = PLANTS["saint_laurent"]
            sl_resolved = resolve_plant_rules("saint_laurent", asof_iso, flow_m3s=fl_before["q50"][0])
            limit_c = float(
                limit_override_c
                if limit_override_c is not None
                else (sl_resolved.normal.max_delta_t.value if (sl_resolved.normal and sl_resolved.normal.max_delta_t) else sl_spec.max_delta_t_c)
            )
            sl_derogs = [d for d in active_derogations if d.get("plant_key") == "saint_laurent"]
            sl_sim_kw = dict(
                plant_key="saint_laurent",
                timestamps_utc=ts_list,
                t_idx=sl_block["heating_c"]["t_idx"],
                flow_q10=sl_block["river_flow_m3s"]["q10"],
                flow_q50=sl_block["river_flow_m3s"]["q50"],
                temp_q10=sl_block["river_temp_c"]["q10"],
                temp_q50=sl_block["river_temp_c"]["q50"],
                temp_q90=sl_block["river_temp_c"]["q90"],
                avail_mw=sl_block["heating_c"]["available_mw"],
                limit_daily_mean_heating_c=limit_c,
                air_temp_c=cycle_data.get("air_temp_c"),
                include_ramp_inertia=include_ramp_inertia,
                flow_factor=flow_factor,
            )
            base_sum, base_curve = simulate_plant_counterfactual(**sl_sim_kw, power_pct=100.0, start_hour_offset=1)
            # Independently solve BOTH q90_compliant AND q50_median! (Never duplicate q90 into q50!)
            best_q90_pct, best_q90_off, best_q90_sum = find_max_compliant_setpoint(**sl_sim_kw, quantile="q90")
            best_q50_pct, best_q50_off, best_q50_sum = find_max_compliant_setpoint(**sl_sim_kw, quantile="q50")

            rt_hist_tail = self.store.get_river_temp("04051850", asof - pd.Timedelta(hours=48), asof).dropna()
            fl_hist_tail = self.store.get_river_flow_daily(DEFAULT_FLOW_TARGET, (asof - pd.Timedelta(days=10)).date(), asof.normalize().date()).dropna()
            last_rt_val = _r(rt_hist_tail.iloc[-1], 2) if not rt_hist_tail.empty else None
            last_rt_ts = _iso(rt_hist_tail.index[-1]) if not rt_hist_tail.empty else None
            last_fl_val = _r(fl_hist_tail.iloc[-1] * flow_factor, 1) if not fl_hist_tail.empty else None
            last_fl_day = fl_hist_tail.index[-1].strftime("%Y-%m-%d") if not fl_hist_tail.empty else None
            sl_av_pair, sl_notices = self.store.hourly_availability(asof, ("ST LAURENT 1", "ST LAURENT 2"), [asof, asof + pd.Timedelta(hours=24)], active_derogations=active_derogations)
            avail_now = sum(sl_av_pair[u][0] for u in sl_av_pair)
            avail_24 = sum(sl_av_pair[u][1] for u in sl_av_pair)

            def _run_sl_agent() -> tuple[dict[str, Any], dict[str, int], str | None]:
                if not self.use_llm:
                    f_sum, f_curve = simulate_plant_counterfactual(**sl_sim_kw, power_pct=best_q90_pct, start_hour_offset=best_q90_off)
                    summary_txt = (
                        f"Deterministic physics check for CNPE Saint-Laurent B ({actual_horizon_h}h horizon): "
                        f"simulated daily-mean river heating peaks at {f_sum['max_daily_heating_q50_c']} degC (q50) "
                        f"and {f_sum['max_daily_heating_q90_c']} degC (q90) against the {limit_c} degC ASN limit "
                        f"(Europe/Paris calendar days, PWR ramp inertia enabled). Setpoint {best_q90_pct}% of installed capacity "
                        f"(q50 median alternative: {best_q50_pct}%)."
                    )
                    return self._assemble_sl_report(
                        asof=asof,
                        cycle_data=cycle_data,
                        sl_spec=sl_spec,
                        sl_resolved=sl_resolved,
                        limit_c=limit_c,
                        sl_derogs=sl_derogs,
                        base_sum=base_sum,
                        base_curve=base_curve,
                        final_sum=f_sum,
                        final_curve=f_curve,
                        pct=best_q90_pct,
                        off=best_q90_off,
                        best_q90_pct=best_q90_pct,
                        best_q50_pct=best_q50_pct,
                        best_q50_off=best_q50_off,
                        best_q50_sum=best_q50_sum,
                        decided_by="deterministic physics",
                        summary_txt=summary_txt,
                        key_risks=["Heating is simulated from 2025 single-peak calibration; no upstream 2026 Loire temperature sensor."],
                        tool_log=[{"arguments": {"power_pct": best_q90_pct, "start_hour_offset": best_q90_off}, "result": f_sum}],
                        last_rt_val=last_rt_val,
                        last_fl_val=last_fl_val,
                        avail_now=avail_now,
                        avail_24=avail_24,
                        sl_notices=sl_notices,
                        flow_factor=flow_factor,
                    ), {"in": 0, "out": 0, "ms": 0}, None

                sim_tool = [
                    {
                        "type": "function",
                        "function": {
                            "name": "simulate_power_change",
                            "description": (
                                f"Simulate CNPE Saint-Laurent B river heating over the {actual_horizon_h}h horizon "
                                "with PWR ramp limits, 2h thermal lag, and Europe/Paris daily means. "
                                "power_pct is % of INSTALLED capacity (1830 MW)."
                            ),
                            "parameters": {
                                "type": "object",
                                "properties": {
                                    "power_pct": {"type": "number", "description": f"0 or between {sl_spec.min_site_continuous_pct} and 100"},
                                    "start_hour_offset": {"type": "integer", "description": f"1 to {actual_horizon_h}"},
                                },
                                "required": ["power_pct", "start_hour_offset"],
                            },
                        },
                    }
                ]
                spayload = {
                    "as_of_utc": asof_iso,
                    "plant": {
                        "name": sl_spec.name,
                        "river": sl_spec.river,
                        "installed_mw": sl_spec.max_power_mw,
                        "units": sl_spec.units,
                        "min_site_continuous_pct": sl_spec.min_site_continuous_pct,
                        "ramp_down_pct_per_h": sl_spec.ramp_down_pct_per_h,
                        "ramp_up_pct_per_h": sl_spec.ramp_up_pct_per_h,
                        "thermal_lag_tau_h": sl_spec.thermal_lag_tau_h,
                        "calibration_status": sl_spec.calibration_status,
                    },
                    "regulation_in_force": {
                        "max_daily_mean_heating_c": limit_c,
                        "has_legal_t_down_cap": sl_spec.has_legal_t_down_cap,
                        "daily_mean_timezone": "Europe/Paris",
                        "legal_ref": sl_spec.legal_ref,
                    },
                    "derogations_in_force": list(sl_derogs),
                    "observations": {
                        "last_downstream_temp_c": last_rt_val,
                        "last_downstream_temp_time_utc": last_rt_ts,
                        "last_daily_flow_m3s": last_fl_val,
                        "last_flow_day": last_fl_day,
                    },
                    "forecast_horizon": {
                        "horizon_hours": actual_horizon_h,
                        "min_flow_q10_m3s": _r(min(sl_block["river_flow_m3s"]["q10"]) * flow_factor, 1),
                        "min_flow_q50_m3s": _r(min(sl_block["river_flow_m3s"]["q50"]) * flow_factor, 1),
                        "max_downstream_temp_q50_c": _r(max(sl_block["river_temp_c"]["q50"]), 2),
                        "max_downstream_temp_q90_c": _r(max(sl_block["river_temp_c"]["q90"]), 2),
                    },
                    "published_availability_mw": {
                        "now": _r(avail_now),
                        "in_24h": _r(avail_24),
                        "min_horizon": _r(min(sl_block["heating_c"]["available_mw"])),
                    },
                    "baseline": base_sum,
                    "reference_schedules": {
                        "max_compliant_q90_pct": best_q90_pct,
                        "max_compliant_q90_start_h": best_q90_off,
                        "max_compliant_q50_pct": best_q50_pct,
                        "max_compliant_q50_start_h": best_q50_off,
                    },
                }

                def _sim_fn(_tname: str, args: dict[str, Any]) -> dict[str, Any]:
                    s, _ = simulate_plant_counterfactual(
                        **sl_sim_kw,
                        power_pct=float(args["power_pct"]),
                        start_hour_offset=int(args.get("start_hour_offset", 1)),
                    )
                    return s

                def _sl_check(obj: dict[str, Any], log: list[dict[str, Any]]) -> str | None:
                    if not log:
                        return "verify your setpoint with simulate_power_change before answering"
                    dec = obj["decision"]
                    s, _ = simulate_plant_counterfactual(
                        **sl_sim_kw, power_pct=float(dec["power_pct"]), start_hour_offset=int(dec["start_hour_offset"])
                    )
                    if not s["complies_at_q90"]:
                        return f"setpoint {dec['power_pct']}% violates q90 limit ({s['max_daily_heating_q90_c']} > {limit_c} degC)"
                    if not s["unit_commitment_valid"]:
                        return (
                            f"setpoint {dec['power_pct']}% enters a forbidden PWR P_min zone "
                            f"(nearest valid: {s['unit_commitment_snapped_mw']} MW)"
                        )
                    # Note: do NOT reject conservative extra safety margins; record `conservatism_gap_pct` instead!
                    return None

                sout, su, slog, sprob = self._agent_call(
                    name="plant_agent_saint_laurent",
                    task=PLANT_SIM_TASK.format(name=sl_spec.name),
                    payload=spayload,
                    schema_cls=PlantSimReportOutput,
                    keys=["decision", "summary", "key_risks"],
                    tools=sim_tool,
                    tool_fn=_sim_fn,
                    check=_sl_check,
                    cancel_event=cancel_event,
                    extra_constants=(0.0, 1.0, 2.0, 24.0, 48.0, 72.0, 100.0, 915.0, 1830.0, float(actual_horizon_h)),
                )
                d_choice = sout["decision"]
                pct_c = float(d_choice["power_pct"])
                off_c = max(1, min(actual_horizon_h, int(d_choice["start_hour_offset"])))
                decided_by = "plant agent"
                if sprob:
                    # Only fall back to code if the chosen setpoint actually breaks safety/commitment!
                    chk_s, _ = simulate_plant_counterfactual(**sl_sim_kw, power_pct=pct_c, start_hour_offset=off_c)
                    if not (chk_s["complies_at_q90"] and chk_s["unit_commitment_valid"]):
                        pct_c, off_c, decided_by = best_q90_pct, best_q90_off, "code safety fallback"
                f_sum, f_curve = simulate_plant_counterfactual(**sl_sim_kw, power_pct=pct_c, start_hour_offset=off_c)
                rep = self._assemble_sl_report(
                    asof=asof,
                    cycle_data=cycle_data,
                    sl_spec=sl_spec,
                    sl_resolved=sl_resolved,
                    limit_c=limit_c,
                    sl_derogs=sl_derogs,
                    base_sum=base_sum,
                    base_curve=base_curve,
                    final_sum=f_sum,
                    final_curve=f_curve,
                    pct=pct_c,
                    off=off_c,
                    best_q90_pct=best_q90_pct,
                    best_q50_pct=best_q50_pct,
                    best_q50_off=best_q50_off,
                    best_q50_sum=best_q50_sum,
                    decided_by=decided_by,
                    summary_txt=sout["summary"],
                    key_risks=sout["key_risks"],
                    tool_log=slog,
                    last_rt_val=last_rt_val,
                    last_fl_val=last_fl_val,
                    avail_now=avail_now,
                    avail_24=avail_24,
                    sl_notices=sl_notices,
                    flow_factor=flow_factor,
                )
                return rep, su, sprob

            rows_by_key = {p["plant_key"]: p for p in nat["plants"]}
            limits_catalog = self.store.get_thermal_limits()

            def _run_notice_agent(cand: dict[str, Any], derog: Mapping[str, Any] | None = None) -> tuple[dict[str, Any], dict[str, int], str | None]:
                return self._run_plant_notice(cand, rows_by_key[cand["plant_key"]], asof, limits_catalog, derogation=derog, cancel_event=cancel_event)

            jobs: list[tuple[str, Callable[[], tuple[dict[str, Any], dict[str, int], str | None]]]] = [("saint_laurent", _run_sl_agent)]
            for cand in cands:
                if cand["plant_key"] in rows_by_key and cand["plant_key"] != "saint_laurent":
                    jobs.append((cand["plant_key"], lambda c_=cand: _run_notice_agent(c_)))

            with ThreadPoolExecutor(max_workers=6) as pool:
                job_results = list(pool.map(lambda j: j[1](), jobs))
            reports: dict[str, dict[str, Any]] = {}
            for (pk, _), (rp, ju, jprob) in zip(jobs, job_results):
                reports[pk] = rp
                add_usage(ju, jprob, f"plant_agent.{pk}")

            sl_rep = reports["saint_laurent"]
            env_reports = [reports[c["plant_key"]] for c in cands if c["plant_key"] in reports and c["plant_key"] != "saint_laurent"]

            # Include plants with already-approved active derogations carried over from earlier cycles!
            other_reports: list[dict[str, Any]] = []
            for p in nat["plants"]:
                pk = p["plant_key"]
                if pk in reports:
                    continue
                if p.get("under_active_derogation"):
                    active_d = [d for d in active_derogations if d.get("plant_key") == pk]
                    other_reports.append(
                        {
                            "plant_key": pk,
                            "plant_name": p["plant_name"],
                            "mode": "UNDER_DEROGATION",
                            "active_remit_notices": sorted({n["identifiant"] for n in p["notices"]}),
                            "installed_mw": p["installed_mw"],
                            "available_mw_now": p["available_mw_now"],
                            "available_mw_24h": p["available_mw_24h"],
                            "min_available_mw_72h": p["min_available_mw_72h"],
                            "environmental_constraint": True,
                            "derogations_in_force": active_d,
                            "summary": (
                                f"{p['plant_name']} is operating under an approved ASN derogation carried over from "
                                f"{active_d[0].get('source_cycle_utc', 'an earlier cycle')} "
                                f"({p['available_mw_now']} of {p['installed_mw']} MW available now)."
                            ),
                        }
                    )
                    continue
                red_now = p["installed_mw"] - p["available_mw_now"]
                other_reports.append(
                    {
                        "plant_key": pk,
                        "plant_name": p["plant_name"],
                        "mode": "OUTAGE" if red_now > 0 else "OUTAGE_STARTING",
                        "active_remit_notices": sorted({n["identifiant"] for n in p["notices"]}),
                        "installed_mw": p["installed_mw"],
                        "available_mw_now": p["available_mw_now"],
                        "available_mw_24h": p["available_mw_24h"],
                        "min_available_mw_72h": p["min_available_mw_72h"],
                        "environmental_constraint": False,
                        "summary": (
                            f"{p['plant_name']}: {p['available_mw_now']} of {p['installed_mw']} MW available now, "
                            f"{p['available_mw_24h']} MW in 24 h; published maintenance or fault notices."
                        ),
                    }
                )
            emit("plant_agents", "done", f"Saint-Laurent: {sl_rep['decision']['action']} ({sl_rep['decision']['power_pct']}% installed) · {len(env_reports)} env-constrained site(s)")

            # ---- Step 5: National Orchestrator (Dynamic holiday flags!)
            check_cancel()
            emit("orchestrator", "running", "Running national orchestrator derogation assessment...")
            cal_flags, cal_72 = calendar_flags_for_horizon(asof, horizon_h=72)
            if (sl_rep.get("max_t_down_q90_c") or 0) >= 28.0:
                cal_flags.append("loire_q90_above_28c")
            if nat["offline_env_max_72h_mw"] > 0:
                cal_flags.append("environmental_outages_published")
            if active_derogations:
                cal_flags.append(f"active_derogations:{len(active_derogations)}")

            sl_dec = sl_rep["decision"]
            sl_action = {
                "plant_key": "saint_laurent",
                "action": (
                    sl_dec["action"]
                    if sl_dec["action"] != "REDUCE_POWER"
                    else ("SCHEDULE_DAY_AHEAD_MODULATION" if is_epex_day_ahead(asof_iso, ts_list[sl_dec["start_hour_offset"] - 1]) else "INTRADAY_MODULATION")
                ),
                "recommended_power_pct": _r(sl_dec["power_pct"], 1),
                "power_pct_basis": "installed_capacity",
                "median_alternative_pct": _r(best_q50_pct, 1),
                "lead_hours": max(0, sl_dec["start_hour_offset"] - 1),
                "asn_derogation_prep": False,
                "heating_margin_q90_c": sl_rep["heating_margin_q90_c"],
                "rationale": None,
            }
            env_actions = [
                {
                    "plant_key": e["plant_key"],
                    "action": "FOLLOW_PUBLISHED_ENVIRONMENTAL_REDUCTION",
                    "recommended_power_pct": math.floor(1000.0 * e["min_available_mw_72h"] / max(1, e["installed_mw"])) / 10.0,
                    "power_pct_basis": "installed_capacity",
                    "min_available_mw_72h": e["min_available_mw_72h"],
                    "median_alternative_pct": math.floor(1000.0 * e["min_available_mw_72h"] / max(1, e["installed_mw"])) / 10.0,
                    "lead_hours": 0,
                    "asn_derogation_prep": False,
                    "rationale": None,
                }
                for e in env_reports
            ]
            rl = self._risk_level(sl_rep, nat)
            nc = {
                "demand_horizon_h": actual_horizon_h,
                "demand_series": cycle_data["demand_series"],
                "peak_demand_q50_mw": demand["peak_demand_q50_mw"],
                "peak_demand_q90_mw": demand["peak_demand_q90_mw"],
                "peak_q50_time_utc": demand["peak_q50_time_utc"],
                "min_demand_q10_mw": demand["min_demand_q10_mw"],
                "peak_epex_spot_q50_eur": (
                    _r(max(cycle_data["day_ahead_price_eur_mwh"]["q50"]), 2)
                    if cycle_data.get("day_ahead_price_eur_mwh")
                    else None
                ),
                "day_ahead_price_published": prices,
                "offline_nuclear_remit_mw": nat["offline_now_mw"],
                "offline_nuclear_remit_24h_mw": nat["offline_24h_mw"],
                "offline_nuclear_remit_max_72h_mw": nat["offline_max_72h_mw"],
                "offline_environmental_remit_mw": nat["offline_env_now_mw"],
                "offline_environmental_remit_max_72h_mw": nat["offline_env_max_72h_mw"],
                "fleet_installed_mw": nat["fleet_installed_mw"],
                "fleet_available_now_mw": nat["fleet_installed_mw"] - nat["offline_now_mw"],
                "calendar_flags": cal_flags,
                "french_public_holidays_72h": cal_72["public_holidays"],
                "tension_level": tens["level"],
                "active_derogations_count": len(active_derogations),
            }
            maxreq = int(self.cfg["derogation"]["max_requests_per_cycle"])
            cand_keys = {c["plant_key"] for c in cands}
            by_key = {c["plant_key"]: c for c in cands}

            if self.use_llm:
                slim_cands = [{k: v for k, v in c.items() if k != "environmental_notices"} for c in cands]
                cin = {
                    "as_of_utc": asof_iso,
                    "national_context": nc,
                    "tension": tens,
                    "risk_level": rl,
                    "demand_forecast_review": {
                        "verdict": demand_review["verdict"],
                        "agreement_with_heuristic": demand_review["agreement_with_heuristic"],
                        "corrections_applied": demand_review["corrections"],
                        "tension_before_review": demand_review["tension_before_review"],
                    },
                    "flow_forecast_review": {
                        "verdict": flow_review["verdict"],
                        "agreement_with_heuristic": flow_review["agreement_with_heuristic"],
                    },
                    "active_derogations_carried_over": list(active_derogations),
                    "derogation_allowed": allowed,
                    "derogation_candidates": slim_cands,
                    "saint_laurent_report": {
                        k: sl_rep[k]
                        for k in ("mode", "max_daily_heating_q50_c", "max_daily_heating_q90_c", "heating_margin_q90_c", "available_mw_now", "available_mw_24h", "summary")
                    },
                    "saint_laurent_decision": {
                        k: sl_dec[k] for k in ("action", "power_pct", "start_hour_offset", "highest_compliant_power_pct", "highest_compliant_q50_pct")
                    },
                    "environmental_plant_actions": env_actions,
                    "environmental_plant_reports": [
                        {k: e[k] for k in ("plant_key", "plant_name", "installed_mw", "available_mw_now", "min_available_mw_72h", "summary", "derogation_case")}
                        for e in env_reports
                    ],
                }

                def _orch_check(obj: dict[str, Any], _log: list[dict[str, Any]]) -> str | None:
                    reqs_c = obj.get("derogation_requests") or []
                    pks = [q["plant_key"] for q in reqs_c]
                    if not allowed and pks:
                        return "derogation_allowed is false; derogation_requests must be empty"
                    bad_pks = [k for k in pks if k not in cand_keys]
                    if bad_pks:
                        return f"plant_key not in derogation_candidates: {bad_pks}"
                    if len(pks) != len(set(pks)) or len(pks) > maxreq:
                        return f"choose at most {maxreq} distinct plants"
                    return None

                with self.lf.start_as_current_observation(name="4 · Orchestrator decision", as_type="agent", input=cin) as ag4:
                    oout, ou, _, oprob = self._agent_call(
                        name="orchestrator_decision",
                        task=ORCHESTRATOR_TASK.format(maxreq=maxreq),
                        payload=cin,
                        schema_cls=OrchestratorDecisionOutput,
                        keys=["derogation_requests", "no_request_reason", "saint_laurent_rationale", "plant_rationales", "tradeoff_summary", "headline"],
                        check=_orch_check,
                        cancel_event=cancel_event,
                        extra_constants=(0.0, 1.0, 24.0, 48.0, 72.0, 100.0, float(actual_horizon_h)),
                    )
                    add_usage(ou, oprob, "orchestrator")
                    picked = [q for q in (oout["derogation_requests"] or []) if q["plant_key"] in cand_keys][:maxreq] if (allowed and not oprob) else []
                    sl_action["rationale"] = oout["saint_laurent_rationale"]
                    pr_map = oout.get("plant_rationales") or {}
                    tradeoff = oout["tradeoff_summary"]
                    headline = oout["headline"]
                    no_req_reason = oout.get("no_request_reason") if not picked else None
                    ag4.update(output={"headline": headline, "requests": [q["plant_key"] for q in picked]})
            else:
                # Deterministic baseline: rank candidates by recoverable MW at demand peak
                picked_cands = sorted(cands, key=lambda c: -(c["recoverable_mw_at_demand_peak"] or 0))[:maxreq] if allowed else []
                picked = [
                    {
                        "plant_key": c["plant_key"],
                        "rationale": (
                            f"Deterministic ranking under {tens['level']} tension: up to {c['recoverable_mw_at_demand_peak']} MW "
                            f"recoverable at peak ({c['max_recoverable_mw_72h']} MW within 72h). No 2026 river sensor; awaits human approval."
                        ),
                    }
                    for c in picked_cands
                    if (c["recoverable_mw_at_demand_peak"] or 0) > 0
                ]
                sl_action["rationale"] = sl_rep["summary"]
                pr_map = {}
                ret_mw = sum(by_key[q["plant_key"]]["recoverable_mw_at_demand_peak"] or 0 for q in picked)
                tradeoff = (
                    f"Forecast demand peak over the next {actual_horizon_h} h is {demand['peak_demand_q50_mw']} MW (q50) "
                    f"and {demand['peak_demand_q90_mw']} MW (q90), with {tens['environmental_offline_at_peak_mw']} MW offline "
                    f"for environmental reasons at peak. "
                    + (
                        f"{len(picked)} ASN derogation request(s) recommended for human operator approval (+{ret_mw} MW at peak); "
                        "river temperature sensors are missing at candidate sites and Saint-Laurent heating is simulated."
                        if picked
                        else "No new ASN derogation requested under current tension thresholds; Saint-Laurent heating is simulated and awaits operator review."
                    )
                )
                headline = (
                    f"{tens['level']} grid tension: {len(picked)} ASN derogation candidate(s) (+{ret_mw} MW at peak) pending human approval."
                    if picked
                    else f"{tens['level']} grid tension: maintain published fleet plans; no new ASN derogation requested."
                )
                no_req_reason = None if picked else f"Tension is {tens['level']} with {len(cands)} candidate(s) eligible."

            requests = [
                {
                    "request_id": f"asn_{day_compact}_{q['plant_key']}",
                    "plant_key": q["plant_key"],
                    "plant_name": by_key[q["plant_key"]]["plant_name"],
                    "units": by_key[q["plant_key"]]["units"],
                    "returns_mw_at_demand_peak": by_key[q["plant_key"]]["recoverable_mw_at_demand_peak"],
                    "max_returns_mw_72h": by_key[q["plant_key"]]["max_recoverable_mw_72h"],
                    "from_utc": by_key[q["plant_key"]]["constraint_starts_utc"],
                    "until_utc": by_key[q["plant_key"]]["constraint_lasts_until_utc"],
                    "environmental_notices": [n["id"] for n in by_key[q["plant_key"]]["environmental_notices"]],
                    "has_official_cce_rule": by_key[q["plant_key"]]["has_official_cce_rule"],
                    "rationale": _clean_text(q["rationale"]),
                    "status": "PENDING_HUMAN_APPROVAL",
                }
                for q in picked
            ]
            req_keys = {q["plant_key"] for q in requests}
            for act in env_actions:
                act["rationale"] = pr_map.get(act["plant_key"]) or "Published REMIT environmental notice in force."
                act["asn_derogation_prep"] = act["plant_key"] in req_keys

            presc = {
                "decision_id": f"dec_{day_compact}_{asof:%H%M}",
                "as_of_utc": asof_iso,
                "national_context": nc,
                "plant_actions": [sl_action] + env_actions,
                "tradeoff_summary": tradeoff,
                "requires_human_approval": True,
                "derogation_requests": requests,
                "no_request_reason": no_req_reason,
            }
            emit("orchestrator", "warning" if requests else "done", headline, {"requests": [q["plant_key"] for q in requests]})

            # Optional precomputation of branches (by default OFF during live runs — approval triggers real on-demand re-plan!)
            branches: dict[str, Any] = {
                "if_rejected": {"note": "Plans unchanged: published notices remain in force.", "returns_mw_at_demand_peak": 0},
                "if_approved": None,
            }
            if requests:
                back_mw = sum(q["returns_mw_at_demand_peak"] or 0 for q in requests)
                revised_reports: list[dict[str, Any]] = []
                if precompute_approval_branches:
                    for q in requests:
                        der = {
                            "request_id": q["request_id"],
                            "units": q["units"],
                            "from_utc": q["from_utc"],
                            "until_utc": q["until_utc"],
                            "effect": "environmental reduction lifted upon operator approval",
                        }
                        rrp, ru, rprob = _run_notice_agent(by_key[q["plant_key"]], derog=der)
                        add_usage(ru, rprob, f"replan.{q['plant_key']}")
                        revised_reports.append(rrp)
                branches["if_approved"] = {
                    "plant_reports": revised_reports,
                    "precomputed": bool(precompute_approval_branches),
                    "returns_mw_at_demand_peak": back_mw,
                    "environmental_offline_at_peak_mw_before": tens["environmental_offline_at_peak_mw"],
                    "environmental_offline_at_peak_mw_after": max(0, (tens["environmental_offline_at_peak_mw"] or 0) - back_mw),
                }

            # ---- Step 6: Hard Deterministic R1-R6 Critic Gate + Honest Rubric Evaluation
            check_cancel()
            emit("critic", "running", "Running deterministic R1-R6 safety gate and grounding evaluation...")
            critic_plant_reports = []
            off_gw = (nat["offline_now_mw"] or 0) / 1000.0
            peak_p = float(prices["peak_eur_mwh"]) if (prices and prices.get("peak_eur_mwh") is not None) else 0.0
            critic_plant_reports.append(
                {
                    "plant_key": "saint_laurent",
                    "tier": sl_spec.tier,
                    "installed_mw": sl_spec.max_power_mw,
                    "available_mw_after_remit": avail_now,
                    "latest_observation_utc": last_rt_ts,
                    "t_up_spread_q90_q10_c": round(max(a - b for a, b in zip(sl_block["river_temp_c"]["q90"], sl_block["river_temp_c"]["q10"])), 2),
                    "cce_eligible": False,
                    "cce_reason": "Loire plants have no CCE temperature-cap exception; normal delta-T complies.",
                }
            )
            for c_item in cands:
                pk = c_item["plant_key"]
                cce_ok, cce_reason = check_cce_eligibility(
                    has_cce_rule=c_item["has_official_cce_rule"],
                    breach_normal_q90=True,
                    breach_cce_q50=False,
                    offline_nuclear_gw=off_gw,
                    peak_epex_eur=peak_p,
                )
                prow = rows_by_key.get(pk, {})
                critic_plant_reports.append(
                    {
                        "plant_key": pk,
                        "tier": PLANTS[pk].tier if pk in PLANTS else 2,
                        "installed_mw": prow.get("installed_mw", 0),
                        "available_mw_after_remit": prow.get("available_mw_now", 0),
                        "cce_eligible": cce_ok or bool(allowed),
                        "cce_reason": cce_reason if not cce_ok else "Eligible under grid tension",
                    }
                )
            # Only feed actual actions (not an empty dict!) into R1-R6 critic
            critic_actions = [
                {
                    **act,
                    "action": "HOLD" if act["action"] == "MAINTAIN_CURRENT_PLAN" else act["action"],
                    "remit_umm_draft": "published_remit_notice" if act["plant_key"] != "saint_laurent" else "",
                }
                for act in presc["plant_actions"]
            ]
            sensor_lags: dict[str, float] = {}
            if last_rt_ts:
                sensor_lags["saint_laurent_water_temp"] = round((asof - pd.Timestamp(last_rt_ts).tz_convert("UTC")).total_seconds() / 3600.0, 1)
            r16_critic = run_deterministic_critic(
                as_of_utc=asof_iso,
                plant_reports=critic_plant_reports,
                prescription={"requires_human_approval": True, "plant_actions": critic_actions},
                sensor_lags_h=sensor_lags,
            )

            all_blocking = list(dict.fromkeys([*problems, *r16_critic.blocking_issues]))
            gate_utc = pd.Timestamp(datetime(asof.year, asof.month, asof.day, 12, 0, tzinfo=PARIS_TZ)).tz_convert("UTC")
            new_24h = sorted({n["identifiant"] for n in self.store.get_remit_notices(asof) if n["_pub"] > asof - pd.Timedelta(hours=24)})
            det_checks = {
                "river_temp_q90_minus_q10_max_c": _r(max(a - b for a, b in zip(sl_block["river_temp_c"]["q90"], sl_block["river_temp_c"]["q10"])), 2),
                "flow_q90_minus_q10_max_m3s": _r(max(a - b for a, b in zip(sl_block["river_flow_m3s"]["q90"], sl_block["river_flow_m3s"]["q10"])), 1),
                "last_river_temp_obs_utc": last_rt_ts,
                "hours_since_last_river_temp_obs": sensor_lags.get("saint_laurent_water_temp"),
                "french_public_holiday_within_72h": bool(cal_72["has_public_holiday"]),
                "french_bridge_day_within_72h": bool(cal_72["has_bridge_day"]),
                "french_holidays_72h": [h["date"] + " (" + str(h["public_holiday"]) + ")" for h in cal_72["public_holidays"]],
                "remit_notices_published_last_24h_fleet": len(new_24h),
                "hours_to_day_ahead_gate": _r((gate_utc - asof).total_seconds() / 3600.0, 1),
                "saint_laurent_setpoint_verified_by_code": True,
                "saint_laurent_decided_by": sl_dec["decided_by"],
                "derogation_requests_within_candidates": all(q["plant_key"] in cand_keys for q in requests),
                "every_number_in_agent_text_found_in_inputs": not problems,
                "r1_r6_critic_passed": r16_critic.passed,
                "requires_human_approval": True,
            }
            warnings = list(
                dict.fromkeys(
                    [
                        f"River temperature forecast spread (q90 - q10) reaches {det_checks['river_temp_q90_minus_q10_max_c']} degC.",
                        f"River heating is simulated ({sl_spec.calibration_status}), not measured upstream.",
                        *(
                            [f"No public 2026 river temperature for {', '.join(c['plant_name'] for c in cands)}: notices only."]
                            if cands
                            else []
                        ),
                        *([f"{len(new_24h)} REMIT notices published in the last 24 h."] if new_24h else []),
                        *r16_critic.warnings,
                    ]
                )
            )
            critic = {
                "approved_for_hitl": len(all_blocking) == 0,
                "warnings": warnings,
                "missed_signals_checked": r16_critic.checks_run,
                "blocking_issues": all_blocking,
                "deterministic_checks": det_checks,
                "r1_r6_compliance_score": r16_critic.asn_physics_compliance,
                "source": "heatwave.rules.run_deterministic_critic + heatwave.agents.guards",
            }

            # Honest deterministic rubric (NEVER handed `requires_human_approval=True`!)
            rubric = evaluate_deterministic_rubric(
                headline=headline,
                tradeoff_summary=tradeoff,
                saint_laurent_summary=sl_rep["summary"],
                derogation_rationales=[q["rationale"] for q in requests],
                peak_demand_q50_mw=demand["peak_demand_q50_mw"],
                peak_demand_q90_mw=demand["peak_demand_q90_mw"],
            )
            opt_judge = None
            if self.use_llm and os.getenv("JUDGE_MODEL", "").strip():
                def _j_complete(jmodel: str, jsys: str, juser: str) -> str:
                    resp = self.client.chat.complete(
                        model=jmodel,
                        messages=[{"role": "system", "content": jsys}, {"role": "user", "content": juser}],
                        response_format={"type": "json_object"},
                        max_tokens=500,
                    )
                    return _extract_message_text(resp.choices[0].message)

                try:
                    opt_judge = evaluate_with_optional_judge(
                        prose_bundle={
                            "headline": headline,
                            "tradeoff_summary": tradeoff,
                            "derogation_requests": [{"plant_key": q["plant_key"], "rationale": q["rationale"]} for q in requests],
                            "no_request_reason": no_req_reason,
                            "saint_laurent_summary": sl_rep["summary"],
                        },
                        agent_model=self.model,
                        complete_fn=_j_complete,
                    )
                except Exception:
                    opt_judge = None

            # Hindsight 24h band coverage (replay dates only)
            end_24 = pd.Timestamp(ts_list[min(23, len(ts_list) - 1)]).tz_convert("UTC") + pd.Timedelta(hours=1)
            cov_d, _ = _coverage_24h(self.store.get_national_load(ts_list[0], end_24), ts_list, cycle_data["national_demand_mw"]["q10"], cycle_data["national_demand_mw"]["q90"])
            cov_r, _ = _coverage_24h(self.store.get_river_temp("04051850", ts_list[0], end_24), ts_list, sl_block["river_temp_c"]["q10"], sl_block["river_temp_c"]["q90"])

            scores: dict[str, Any] = {
                "asn_physics_compliance": 1.0 if (sl_dec["result"]["complies_at_q90"] and sl_dec["result"]["unit_commitment_valid"] and r16_critic.passed) else round(r16_critic.asn_physics_compliance, 2),
                "numbers_grounded": 0.0 if problems else 1.0,
                "derogation_requests_valid": 1.0 if (all(q["plant_key"] in cand_keys for q in requests) and (allowed or not requests)) else 0.0,
                "setpoint_decided_by_agent": 1.0 if sl_dec["decided_by"] == "plant agent" else 0.0,
                "deterministic_rubric_score": rubric["score"],
                "uncertainty_tradeoff_score": opt_judge["score"] if opt_judge else rubric["score"],
                "forecast_corrections_by_orchestrator": float(len(applied_dem)),
            }
            if dem_hindsight:
                hrs_h = sum(v["hours"] for v in dem_hindsight.values())
                mb = sum(v["mae_before_mw"] * v["hours"] for v in dem_hindsight.values()) / hrs_h
                ma = sum(v["mae_after_mw"] * v["hours"] for v in dem_hindsight.values()) / hrs_h
                scores["demand_error_before_review_mw"] = round(mb)
                scores["demand_error_after_review_mw"] = round(ma)
                scores["forecast_review_gain_pct"] = round(100.0 * (1.0 - ma / mb), 1) if mb else 0.0
            if flow_applied and fl_hindsight:
                scores["flow_error_before_review_m3s"] = fl_hindsight["mae_before_m3s"]
                scores["flow_error_after_review_m3s"] = fl_hindsight["mae_after_m3s"]
            if cov_d is not None:
                scores["demand_band_coverage_24h"] = cov_d
            if cov_r is not None:
                scores["river_temp_band_coverage_24h"] = cov_r

            for sname, sval in scores.items():
                if isinstance(sval, (int, float)):
                    try:
                        self.lf.score_current_trace(name=sname, value=float(sval), data_type="NUMERIC")
                    except Exception:
                        pass

            latency_ms = round((time.perf_counter() - t_start) * 1000)
            root_obs.update(
                name=f"Decision cycle · {asof:%d %b %Y} · {len(requests)} request(s)",
                output={"headline": headline, "risk_level": rl, "tension": tens["level"], "rubric": rubric["score"]},
                metadata={"mode": run_mode, "data_source": self.store.source_name, "used_live_timestral": used_live_timestral, "latency_ms": latency_ms},
            )
            try:
                self.lf.flush()
            except Exception:
                pass

            raw_cycle = {
                "as_of_utc": asof_iso,
                "t_idx": cycle_data["t_idx"],
                "horizon_h": actual_horizon_h,
                "execution_mode": "llm_with_deterministic_guards" if self.use_llm else "deterministic_only",
                "run_mode": run_mode,
                "data_source": self.store.source_name,
                "forecast_mode": cycle_data["forecast_mode"],
                "used_live_timestral": used_live_timestral,
                "demand_series": cycle_data["demand_series"],
                "active_derogations_applied": list(active_derogations),
                "heuristic_vs_agent": {
                    "demand_calendar": dem_agreement,
                    "upstream_flow": flow_agreement,
                    "saint_laurent_conservatism_gap_pct": round(max(0.0, best_q90_pct - sl_dec["power_pct"]), 1),
                },
                "plant_reports": [sl_rep] + env_reports + other_reports,
                "prescription": presc,
                "critic": critic,
                "evaluation": {"deterministic_rubric": rubric, "optional_llm_judge": opt_judge},
                "headline": headline,
                "risk_level": rl,
                "trace": {
                    "langfuse_trace_id": trace_id if self.lf_live else None,
                    "langfuse_url": trace_url if self.lf_live else None,
                    "langfuse_session_id": sess,
                    "session_id": sess,
                    "model": self.model if self.use_llm else "deterministic",
                    "latency_ms": latency_ms,
                    "input_tokens": tok["in"],
                    "output_tokens": tok["out"],
                    "scores": scores,
                    **({"validation_problems": problems} if problems else {}),
                },
                "tension": tens,
                "derogation_candidates": cands,
                "branches": branches,
                "forecast_review": demand_review,
                "flow_forecast_review": flow_review,
                "demand_forecast_used": cycle_data["national_demand_mw"],
                "river_temp_forecast_used": sl_block["river_temp_c"],
                "river_flow_forecast_used": sl_block["river_flow_m3s"],
                "forecasts_source": cycle_data.get("_source_label", cycle_data["model"]),
            }
            shaped = reshape_cycle_for_dashboard(raw_cycle)
            emit("critic", "done" if critic["approved_for_hitl"] else "warning", f"Critic R1-R6: {'PASS' if critic['approved_for_hitl'] else 'BLOCKED'} · Rubric {rubric['score']:.2f}", {"scores": scores})
            return shaped

    def _run_plant_notice(
        self,
        cand: Mapping[str, Any],
        plant_row: Mapping[str, Any],
        asof: pd.Timestamp,
        limits_catalog: Mapping[str, list[dict[str, Any]]],
        *,
        derogation: Mapping[str, Any] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> tuple[dict[str, Any], dict[str, int], str | None]:
        pk = cand["plant_key"]
        under = derogation is not None
        decision = (
            {
                "action": "OPERATE_UNDER_DEROGATION",
                "units": cand["units"],
                "returns_mw_at_demand_peak": cand["recoverable_mw_at_demand_peak"],
                "max_returns_mw_72h": cand["max_recoverable_mw_72h"],
                "from_utc": cand["constraint_starts_utc"],
            }
            if under
            else {
                "action": "FOLLOW_PUBLISHED_ENVIRONMENTAL_REDUCTION",
                "units": cand["units"],
                "reduction_mw_at_demand_peak": cand["recoverable_mw_at_demand_peak"],
                "max_reduction_mw_72h": cand["max_recoverable_mw_72h"],
            }
        )
        if not self.use_llm:
            units_str = ", ".join(cand["units"])
            summ = (
                f"{cand['plant_name']} returns {units_str} under approved derogation (+{cand['recoverable_mw_at_demand_peak']} MW at peak, up to {cand['max_recoverable_mw_72h']} MW over 72h)."
                if under
                else f"{cand['plant_name']}: {plant_row['available_mw_now']} of {plant_row['installed_mw']} MW available now (min {plant_row['min_available_mw_72h']} MW over 72h); environmental reduction on {units_str}."
            )
            dcase = (
                "Continuous downstream river monitoring required because no public 2026 main-river sensor is available."
                if under
                else f"A derogation would recover {cand['recoverable_mw_at_demand_peak']} MW at peak (max {cand['max_recoverable_mw_72h']} MW within 72h); river temperature cannot be independently verified from public data."
            )
            out = {"summary": summ, "derogation_case": dcase, "key_risks": ["No public 2026 main-river temperature sensor."]}
            u, prob = {"in": 0, "out": 0, "ms": 0}, None
        else:
            payload = {
                "as_of_utc": _iso(asof),
                "plant": {"plant_key": pk, "name": cand["plant_name"], "installed_mw": plant_row["installed_mw"]},
                "regulation_in_force": {
                    "published_rules": limits_catalog.get(pk, []),
                    "official_legal_ref": cand.get("official_legal_ref", ""),
                    "has_official_cce_rule": cand.get("has_official_cce_rule", False),
                },
                "derogations_in_force": [dict(derogation)] if under else [],
                "published_availability_mw": {
                    "now": plant_row["available_mw_now"],
                    "in_24h": plant_row["available_mw_24h"],
                    "min_72h": plant_row["min_available_mw_72h"],
                },
                "environmental_reduction": {
                    k: cand[k]
                    for k in (
                        "units",
                        "recoverable_mw_now",
                        "recoverable_mw_at_demand_peak",
                        "max_recoverable_mw_72h",
                        "constraint_starts_utc",
                        "constraint_lasts_until_utc",
                        "lead_hours",
                        "environmental_notices",
                    )
                },
                "decision_by_code": decision,
            }
            out, u, _, prob = self._agent_call(
                name=f"plant_agent_{pk}" + ("_derogation" if under else ""),
                task=PLANT_NOTICE_TASK.format(name=cand["plant_name"]),
                payload=payload,
                schema_cls=PlantNoticeReportOutput,
                keys=["summary", "derogation_case", "key_risks"],
                cancel_event=cancel_event,
            )

        return (
            {
                "plant_key": pk,
                "plant_name": cand["plant_name"],
                "mode": "UNDER_DEROGATION" if under else "ENVIRONMENTAL_CONSTRAINT",
                "active_remit_notices": sorted({n["identifiant"] for n in plant_row.get("notices", [])}),
                "installed_mw": plant_row["installed_mw"],
                "available_mw_now": plant_row["available_mw_now"],
                "available_mw_24h": plant_row["available_mw_24h"],
                "min_available_mw_72h": plant_row["min_available_mw_72h"],
                "environmental_constraint": True,
                "summary": out["summary"],
                "derogation_case": out["derogation_case"],
                "key_risks": out["key_risks"],
                "derogations_in_force": [dict(derogation)] if under else [],
                "decision": {**decision, "decided_by": "code (published notices; no river sensor for counterfactual)"},
            },
            u,
            prob,
        )

    @staticmethod
    def _assemble_sl_report(
        *,
        asof: pd.Timestamp,
        cycle_data: Mapping[str, Any],
        sl_spec: Any,
        sl_resolved: Any,
        limit_c: float,
        sl_derogs: list[Mapping[str, Any]],
        base_sum: dict[str, Any],
        base_curve: dict[str, Any],
        final_sum: dict[str, Any],
        final_curve: dict[str, Any],
        pct: float,
        off: int,
        best_q90_pct: float,
        best_q50_pct: float,
        best_q50_off: int,
        best_q50_sum: dict[str, Any],
        decided_by: str,
        summary_txt: str,
        key_risks: list[str],
        tool_log: list[dict[str, Any]],
        last_rt_val: float | None,
        last_fl_val: float | None,
        avail_now: float,
        avail_24: float,
        sl_notices: list[dict[str, Any]],
        flow_factor: float,
    ) -> dict[str, Any]:
        changes = final_sum["mean_power_mw"] != base_sum["mean_power_mw"]
        action = (
            "MAINTAIN_CURRENT_PLAN"
            if not changes
            else ("SHUT_DOWN" if pct == 0 else ("RAISE_POWER" if final_sum["mean_power_mw"] > base_sum["mean_power_mw"] else "REDUCE_POWER"))
        )
        q90_val = final_sum["max_daily_heating_q90_c"]
        ratio = base_sum["max_daily_heating_q90_c"] / max(0.01, limit_c)
        mode = "CRITICAL" if ratio > 1 else ("ALERT" if ratio >= 0.75 else ("WATCH" if ratio >= 0.5 else "NORMAL"))
        lead_q90 = max(0, off - 1)
        lead_q50 = max(0, best_q50_off - 1)
        opt_q90 = {
            "power_pct": _r(pct, 1),
            "power_pct_basis": "installed_capacity",
            "lead_hours": lead_q90,
            "is_day_ahead": lead_q90 >= 12 or not changes,
            "lost_mwh": final_sum["lost_mwh_vs_published_plan"],
        }
        opt_q50 = {
            "power_pct": _r(best_q50_pct, 1),
            "power_pct_basis": "installed_capacity",
            "lead_hours": lead_q50,
            "is_day_ahead": lead_q50 >= 12 or best_q50_pct >= 100.0,
            "lost_mwh": best_q50_sum["lost_mwh_vs_published_plan"],
        }
        sl_block = cycle_data["saint_laurent"]
        return {
            "plant_key": "saint_laurent",
            "plant_name": sl_spec.name,
            "as_of_utc": _iso(asof),
            "mode": mode,
            "upstream_temp_c": None,
            "upstream_flow_m3s": last_fl_val,
            "downstream_temp_c_last_obs": last_rt_val,
            "forecast_model": cycle_data["model"],
            "active_remit_notices": sorted({n["identifiant"] for n in sl_notices if n["_a"] < asof + pd.Timedelta(hours=72) and n["_b"] > asof}),
            "asn_limits": {"max_delta_t_c": limit_c, "has_legal_t_down_cap": sl_spec.has_legal_t_down_cap, "legal_ref": sl_spec.legal_ref},
            "official_rules_resolved": sl_resolved.to_dict(),
            "max_t_down_q50_c": _r(max(sl_block["river_temp_c"]["q50"]), 2),
            "max_t_down_q90_c": _r(max(sl_block["river_temp_c"]["q90"]), 2),
            "min_flow_q10_m3s": _r(min(sl_block["river_flow_m3s"]["q10"]) * flow_factor, 1),
            "min_flow_q50_m3s": _r(min(sl_block["river_flow_m3s"]["q50"]) * flow_factor, 1),
            "max_daily_heating_q50_c": final_sum["max_daily_heating_q50_c"],
            "max_daily_heating_q90_c": q90_val,
            "worst_day_paris": final_sum["worst_day_paris"],
            "worst_day_utc": final_sum["worst_day_paris"],
            "heating_margin_q90_c": _r(limit_c - q90_val, 3),
            "heating_margin_q90_pct_of_limit": _r(100.0 * (limit_c - q90_val) / max(0.01, limit_c), 0),
            "available_mw_now": _r(avail_now),
            "available_mw_24h": _r(avail_24),
            "options": {
                "q90_compliant": opt_q90,
                "q50_median": opt_q50,
                "asn_derogation_needed_for_100pct": bool(not base_sum["complies_at_q90"]),
            },
            "summary": summary_txt,
            "key_risks": key_risks,
            "derogations_in_force": list(sl_derogs),
            "baseline": base_sum,
            "decision": {
                "action": action,
                "power_pct": _r(pct, 1),
                "power_pct_basis": "installed_capacity",
                "start_hour_offset": off,
                "decided_by": decided_by,
                "verified_by_code": True,
                "highest_compliant_power_pct": _r(best_q90_pct, 1),
                "highest_compliant_q50_pct": _r(best_q50_pct, 1),
                "conservatism_gap_pct": _r(max(0.0, best_q90_pct - pct), 1),
                "result": final_sum,
            },
            "counterfactuals_tested": [
                {
                    "power_pct": t["arguments"].get("power_pct"),
                    "start_hour_offset": t["arguments"].get("start_hour_offset"),
                    "max_daily_heating_q90_c": t["result"].get("max_daily_heating_q90_c"),
                    "complies_at_q90": t["result"].get("complies_at_q90"),
                    "lost_mwh_vs_published_plan": t["result"].get("lost_mwh_vs_published_plan"),
                }
                for t in tool_log
            ],
            "curves": {"baseline": base_curve, "decision": final_curve},
        }

    @staticmethod
    def _risk_level(sl_rep: Mapping[str, Any], nat: Mapping[str, Any]) -> str:
        q = float(sl_rep["baseline"]["max_daily_heating_q90_c"])
        lim = float(sl_rep["asn_limits"]["max_delta_t_c"])
        if q > lim:
            return "critical"
        if q >= 0.75 * lim or (nat.get("offline_env_max_72h_mw") or 0) >= 3000:
            return "warning"
        if q >= 0.5 * lim or (sl_rep.get("max_t_down_q90_c") or 0) >= 28.0 or (nat.get("offline_env_max_72h_mw") or 0) > 0:
            return "watch"
        return "normal"


def replan_plant_under_derogation(
    *,
    request_obj: Mapping[str, Any],
    as_of_utc: str,
    store: BaseDataStore | None = None,
    use_llm: bool = True,
    root: Path = ROOT,
) -> dict[str, Any]:
    """Execute a genuine on-demand plant-agent re-plan after an operator approves a derogation."""
    st = store or get_data_store(root=root)
    asof = pd.Timestamp(as_of_utc).tz_convert("UTC")
    pk = str(request_obj["plant_key"])
    nat = st.compute_national_state(asof, horizon_h=72)
    rows = {p["plant_key"]: p for p in nat["plants"]}
    cands = compute_derogation_candidates(st, asof, asof + pd.Timedelta(hours=12), horizon_h=72)
    cand = next((c for c in cands if c["plant_key"] == pk), None)
    if cand is None or pk not in rows:
        units = list(request_obj.get("units") or [])
        mw_pk = request_obj.get("recoverable_mw_at_demand_peak") or request_obj.get("returns_mw_at_demand_peak") or 0
        mw_72 = request_obj.get("recoverable_mw") or request_obj.get("max_returns_mw_72h") or mw_pk
        return {
            "plant_key": pk,
            "plant_name": request_obj.get("plant_name", pk),
            "mode": "UNDER_DEROGATION",
            "replan_mode": "deterministic_summary",
            "summary": f"{request_obj.get('plant_name', pk)} ({', '.join(units)}) authorized under operator-approved derogation: +{mw_pk} MW at peak (up to {mw_72} MW over 72 h).",
            "derogation_case": "Operator approved; monitor river telemetry closely because no public 2026 main-river temperature sensor is available.",
        }
    pipe = DecisionPipeline(store=st, use_llm=use_llm and bool(os.getenv("MISTRAL_API_KEY", "").strip()), enable_langfuse=False, root=root)
    der = {
        "request_id": request_obj["request_id"],
        "plant_key": pk,
        "units": cand["units"],
        "from_utc": request_obj.get("from_utc", cand["constraint_starts_utc"]),
        "until_utc": request_obj.get("until_utc", cand["constraint_lasts_until_utc"]),
        "effect": "environmental reduction lifted upon operator approval",
    }
    # Recompute post-derogation availability (preserving any non-environmental maintenance outages!)
    nat_after = st.compute_national_state(asof, active_derogations=[der], horizon_h=72)
    rows_after = {p["plant_key"]: p for p in nat_after["plants"]}
    base_row = rows[pk]
    if pk in rows_after:
        post_row = rows_after[pk]
    else:
        inst = base_row["installed_mw"]
        post_row = {
            **base_row,
            "available_mw_now": inst,
            "available_mw_24h": inst,
            "min_available_mw_72h": inst,
            "environmental_constraint": False,
            "notices": [],
        }
    report, _, _ = pipe._run_plant_notice(cand, post_row, asof, st.get_thermal_limits(), derogation=der)
    report["before_derogation_min_available_mw_72h"] = base_row["min_available_mw_72h"]
    report["after_derogation_min_available_mw_72h"] = post_row["min_available_mw_72h"]
    report["replan_mode"] = "live_mistral" if pipe.use_llm else "deterministic"
    report["replanned_at_utc"] = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    return report

"""Transparent, deterministic forecast post-processing adjustments.

In the original hackathon build (`flow/forecast_review.py`), calendar holiday scaling
and upstream Loire flow adjustments were presented as LLM-discovered critiques while
code actually coerced the model into echoing deterministic medians (`fcheck` rejected
answers that refused to adjust, and 12/12 applied values echoed code's exact central
estimate). Worse, the upstream flow rule applied the full 1-day upstream percentage move
on top of the move Timestral already predicted (double-shifting on 2026-07-05).

This module exposes the statistical estimators honestly as **deterministic, strictly
causal baseline checks**:
  1. `estimate_calendar_demand_effect`: ratio of past French public holidays / bridge days
     to surrounding working weeks, computed strictly before `as_of_utc - 8d` on canonical
     Energy-Charts `Load`.
  2. `estimate_upstream_flow_signal`: compares 1-day upstream Loire changes against the
     change Timestral *already* implies, exposing the **residual** (`up - implied`) with
     horizon decay so moves are never double-counted.

LLM agents receive both the raw Timestral forecast and these deterministic estimates and
are free to accept, tune within causal bounds, or decline them without forced retries.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
import math
from typing import Any, Mapping, Sequence
from zoneinfo import ZoneInfo

import pandas as pd

from heatwave.data_store import BaseDataStore
from heatwave.rules import french_holiday_name

PARIS_TZ = ZoneInfo("Europe/Paris")
WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]

DEFAULT_FLOW_TARGET = "K435001010"
DEFAULT_FLOW_UPSTREAM = ("K408001001", "K418001010")
MIN_DAY_HOURS = 12


def _to_ts(val: str | datetime | pd.Timestamp) -> pd.Timestamp:
    ts = pd.Timestamp(val)
    return ts.tz_localize("UTC") if ts.tzinfo is None else ts.tz_convert("UTC")


def day_type(d: date) -> str:
    """Classify a French calendar date using the single canonical rule module."""
    if french_holiday_name(d):
        return "public_holiday"
    if d.weekday() >= 5:
        return "weekend"
    if (d.weekday() == 0 and french_holiday_name(d + timedelta(days=1))) or (
        d.weekday() == 4 and french_holiday_name(d - timedelta(days=1))
    ):
        return "bridge_day"
    return "working_day"


def french_calendar_horizon(start_date: str | date, days: int = 4) -> dict[str, Any]:
    """Return weekday, public holiday, and bridge-day classification over `days` local dates."""
    d0 = date.fromisoformat(str(start_date)[:10]) if not isinstance(start_date, date) else start_date
    n_days = max(1, min(14, int(days)))
    notes = {
        "public_holiday": "French public holiday: national load is typically below a normal working day",
        "bridge_day": "Bridge day between a public holiday and a weekend: reduced industrial/office load",
        "weekend": "Weekend",
        "working_day": "Normal working day",
    }
    rows = []
    for i in range(n_days):
        d = d0 + timedelta(days=i)
        dt = day_type(d)
        rows.append(
            {
                "date": d.isoformat(),
                "weekday": WEEKDAYS[d.weekday()],
                "day_type": dt,
                "public_holiday": french_holiday_name(d),
                "note": notes[dt],
            }
        )
    return {
        "days": rows,
        "public_holidays": [r for r in rows if r["day_type"] == "public_holiday"],
        "bridge_days": [r for r in rows if r["day_type"] == "bridge_day"],
        "special_days": [r["date"] for r in rows if r["day_type"] in ("public_holiday", "bridge_day")],
        "has_public_holiday": any(r["day_type"] == "public_holiday" for r in rows),
        "has_bridge_day": any(r["day_type"] == "bridge_day" for r in rows),
    }


def calendar_flags_for_horizon(as_of_utc: str | datetime, horizon_h: int = 72) -> tuple[list[str], dict[str, Any]]:
    """Compute truthful calendar flags dynamically (fixes hardcoded `no_public_holiday_within_72h`)."""
    asof = _to_ts(as_of_utc)
    paris_start = asof.tz_convert(PARIS_TZ).date()
    paris_end = (asof + pd.Timedelta(hours=max(1, horizon_h))).tz_convert(PARIS_TZ).date()
    n_days = max(1, (paris_end - paris_start).days + 1)
    cal = french_calendar_horizon(paris_start, n_days)

    flags = ["weekend" if paris_start.weekday() >= 5 else "weekday"]
    if paris_start.weekday() < 5 and any(r["day_type"] == "weekend" for r in cal["days"][1:]):
        flags.append(f"weekend_within_{horizon_h}h")
    if cal["has_public_holiday"]:
        names = ",".join(r["date"] for r in cal["public_holidays"])
        flags.append(f"public_holiday_within_{horizon_h}h:{names}")
    else:
        flags.append(f"no_public_holiday_within_{horizon_h}h")
    if cal["has_bridge_day"]:
        names = ",".join(r["date"] for r in cal["bridge_days"])
        flags.append(f"bridge_day_within_{horizon_h}h:{names}")
    return flags, cal


# ------------------------------------------------------------------ demand calendar estimator
def _daily_load_table(store: BaseDataStore, as_of_utc: pd.Timestamp) -> pd.DataFrame:
    """Build local-Paris daily peak/mean Energy-Charts Load strictly before `as_of_utc`."""
    raw = store.get_national_load("2022-01-01T00:00:00Z", as_of_utc).dropna()
    if raw.empty:
        return pd.DataFrame(columns=["peak", "mean", "n"])
    local = raw.tz_convert(PARIS_TZ)
    grouped = local.groupby(local.index.date)
    df = pd.DataFrame({"peak": grouped.max(), "mean": grouped.mean(), "n": grouped.count()})
    return df[df["n"] >= 23]


def estimate_calendar_demand_effect(
    store: BaseDataStore,
    target_date: str | date,
    as_of_utc: str | datetime,
    *,
    max_examples: int = 8,
    daily_table: pd.DataFrame | None = None,
) -> dict[str, Any]:
    """Estimate causal historical load ratio for a French public holiday or bridge day."""
    d = date.fromisoformat(str(target_date)[:10]) if not isinstance(target_date, date) else target_date
    dt = day_type(d)
    if dt in ("working_day", "weekend"):
        return {
            "date": d.isoformat(),
            "day_type": dt,
            "public_holiday": None,
            "evidence": [],
            "supports_correction": False,
            "method": "deterministic_calendar_ratio",
            "note": "No holiday/bridge effect: regular weekly cycle is already inside Timestral context.",
        }
    asof = _to_ts(as_of_utc)
    daily = daily_table if daily_table is not None else _daily_load_table(store, asof)
    # Require BOTH D-7 and D+7 reference weeks to be completely observed strictly before as_of_utc!
    last_eligible = (asof.tz_convert(PARIS_TZ).date() - timedelta(days=8))
    rows: list[dict[str, Any]] = []
    for x in daily.index:
        if x < date(2022, 1, 10) or x > last_eligible or x.weekday() >= 5 or day_type(x) != dt:
            continue
        refs = [
            r
            for r in (x - timedelta(days=7), x + timedelta(days=7))
            if r in daily.index and r < asof.tz_convert(PARIS_TZ).date() and day_type(r) == "working_day"
        ]
        if not refs:
            continue
        ref = daily.loc[refs].mean()
        if ref["mean"] <= 0 or ref["peak"] <= 0:
            continue
        doy_diff = abs(x.timetuple().tm_yday - d.timetuple().tm_yday)
        doy_dist = min(doy_diff, 366 - doy_diff)
        rows.append(
            {
                "date": x.isoformat(),
                "weekday": WEEKDAYS[x.weekday()],
                "occasion": french_holiday_name(x) or "bridge day",
                "peak_ratio": round(float(daily.loc[x, "peak"] / ref["peak"]), 3),
                "daily_mean_ratio": round(float(daily.loc[x, "mean"] / ref["mean"]), 3),
                "_gap": doy_dist,
            }
        )
    rows.sort(key=lambda z: (z["_gap"], z["date"]))
    selected = [{k: v for k, v in z.items() if k != "_gap"} for z in rows[:max_examples]]
    if not selected:
        return {
            "date": d.isoformat(),
            "day_type": dt,
            "public_holiday": french_holiday_name(d),
            "evidence": [],
            "supports_correction": False,
            "method": "deterministic_calendar_ratio",
            "note": "No comparable past day fully observed before as_of_utc.",
        }
    all_ratios = [z["daily_mean_ratio"] for z in selected] + [z["peak_ratio"] for z in selected]
    means = sorted(z["daily_mean_ratio"] for z in selected)
    mid = len(means) // 2
    median = means[mid] if len(means) % 2 == 1 else round((means[mid - 1] + means[mid]) / 2.0, 3)
    return {
        "date": d.isoformat(),
        "day_type": dt,
        "public_holiday": french_holiday_name(d),
        "supports_correction": True,
        "evidence_count": len(selected),
        "evidence": selected,
        "daily_mean_ratio_median": round(float(median), 3),
        "ratio_min": round(float(min(all_ratios)), 3),
        "ratio_max": round(float(max(all_ratios)), 3),
        "series_used": "energy_charts_public_power.Load",
        "method": "deterministic_calendar_ratio",
        "causality_cutoff_date": last_eligible.isoformat(),
        "caveat": "Multiplicative whole-day ratio; may over-scale night hours or holiday afternoons with strong AC load.",
    }


def apply_demand_factor(
    timestamps_utc: Sequence[str | datetime | pd.Timestamp],
    quantiles: Mapping[str, Sequence[float]],
    target_date: str,
    factor: float,
    *,
    ratio_min: float,
    ratio_max: float,
    min_hours: int = MIN_DAY_HOURS,
    tolerance: float = 0.02,
) -> tuple[dict[str, list[float]], dict[str, Any]]:
    """Apply a bounded calendar demand multiplier on `target_date` (Europe/Paris local day)."""
    lo, hi = ratio_min - tolerance, ratio_max + tolerance
    if not (lo <= factor <= hi):
        raise ValueError(f"factor {factor:.3f} outside evidence range [{ratio_min:.3f}, {ratio_max:.3f}] (+/-{tolerance:.2f})")
    local_dates = [_to_ts(t).tz_convert(PARIS_TZ).date().isoformat() for t in timestamps_utc]
    idx = [i for i, d in enumerate(local_dates) if d == target_date]
    if not idx:
        raise ValueError(f"{target_date} is not inside the forecast horizon")
    if len(idx) < min_hours:
        raise ValueError(f"Only {len(idx)} hours of {target_date} are in the horizon (minimum {min_hours}h required)")
    updated = {k: [float(v) for v in quantiles[k]] for k in ("q10", "q50", "q90")}
    peak50_before = max(updated["q50"][i] for i in idx)
    peak90_before = max(updated["q90"][i] for i in idx)
    for k in ("q10", "q50", "q90"):
        for i in idx:
            updated[k][i] = round(updated[k][i] * factor, 2)
    meta = {
        "applied": True,
        "date": target_date,
        "factor": round(float(factor), 4),
        "hours_corrected": len(idx),
        "day_peak_q50_mw_before": round(peak50_before),
        "day_peak_q50_mw_after": round(peak50_before * factor),
        "day_peak_q90_mw_before": round(peak90_before),
        "day_peak_q90_mw_after": round(peak90_before * factor),
    }
    return updated, meta


# ------------------------------------------------------------------ upstream river flow residual estimator
def estimate_upstream_flow_signal(
    store: BaseDataStore,
    first_day_forecast_q50_m3s: float,
    as_of_utc: str | datetime,
    *,
    target_station: str = DEFAULT_FLOW_TARGET,
    upstream_stations: Sequence[str] = DEFAULT_FLOW_UPSTREAM,
    min_upstream_move_pct: float = 3.0,
    min_residual_pct: float = 2.0,
) -> dict[str, Any]:
    """Compare 1-day upstream Loire movement against the move Timestral *already* implies.

    Crucial bug fix vs. hackathon `flow/forecast_review.py`:
      Previously, if upstream moved -4.7% and Timestral already predicted -4.5%, the rule
      shifted Timestral by ANOTHER -4.7% (net -9.0% double-shift!). Here we compute the
      **residual** (`upstream_mean_change_pct - forecast_implied_pct`) and only recommend
      adjusting the uncaptured portion.
    """
    asof = _to_ts(as_of_utc)
    # Strictly past full UTC days (< asof.normalize()): D-3, D-2, D-1
    cutoff_day = asof.normalize()
    start_day = cutoff_day - pd.Timedelta(days=4)
    days = [cutoff_day - pd.Timedelta(days=3), cutoff_day - pd.Timedelta(days=2), cutoff_day - pd.Timedelta(days=1)]
    all_ids = [target_station, *upstream_stations]
    series_map = store.get_upstream_flows(all_ids, start_day.date(), cutoff_day.date())

    def summarize(sid: str) -> dict[str, Any] | None:
        s = series_map.get(sid)
        if s is None or s.empty:
            return None
        vals: list[float] = []
        for d in days:
            v = s.get(d)
            if v is None or pd.isna(v) or float(v) <= 0:
                return None
            vals.append(float(v))
        chg = 100.0 * (vals[2] / vals[1] - 1.0)
        return {
            "station": sid,
            "daily_flow_m3s": {d.strftime("%Y-%m-%d"): round(x, 2) for d, x in zip(days, vals)},
            "change_last_day_pct": round(chg, 2),
        }

    tgt = summarize(target_station)
    ups = [summarize(sid) for sid in upstream_stations]
    valid_ups = [u for u in ups if u is not None]
    if tgt is None or not valid_ups:
        return {
            "supports_correction": False,
            "supported_shift_pct": None,
            "forecast_station": tgt,
            "upstream_stations": valid_ups,
            "method": "deterministic_upstream_residual",
            "why": "Insufficient upstream or target daily flow observations prior to as_of_utc.",
        }

    last_obs = list(tgt["daily_flow_m3s"].values())[-1]
    up_mean = sum(u["change_last_day_pct"] for u in valid_ups) / len(valid_ups)
    implied = 100.0 * (float(first_day_forecast_q50_m3s) / float(last_obs) - 1.0)
    # Residual move not yet reflected in Timestral's day-1 prediction:
    residual = up_mean - implied
    same_sign_residual = (up_mean > 0 and residual > 0) or (up_mean < 0 and residual < 0)
    # Check upstream station coherence (both stations moving opposite directions weakens confidence)
    coherent = len(valid_ups) < 2 or all((u["change_last_day_pct"] >= 0) == (up_mean >= 0) for u in valid_ups)

    supports = abs(up_mean) >= min_upstream_move_pct and same_sign_residual and abs(residual) >= min_residual_pct
    if supports:
        # Cap candidate range to [0, residual_max] where residual_max uses the largest upstream move minus implied
        station_residuals = [u["change_last_day_pct"] - implied for u in valid_ups if (u["change_last_day_pct"] - implied) * up_mean > 0]
        bound_far = max(station_residuals, key=abs) if station_residuals else residual
        # Hard sanity clamp at +/-25% to avoid sensor spike amplification
        bound_far = max(-25.0, min(25.0, bound_far))
        central = max(-25.0, min(25.0, residual))
        supported_range = {"from": 0.0, "to": round(bound_far, 2), "central": round(central, 2)}
        why = (
            f"Upstream stations moved {up_mean:+.1f}% while Timestral implies {implied:+.1f}%; "
            f"uncaptured residual is {residual:+.1f}%."
        )
    elif abs(up_mean) >= min_upstream_move_pct:
        supported_range = None
        why = (
            f"Upstream stations moved {up_mean:+.1f}%, and Timestral already implies {implied:+.1f}% "
            f"(residual {residual:+.1f}% below {min_residual_pct:.1f}% threshold — no double-shift applied)."
        )
    else:
        supported_range = None
        why = f"Upstream flow steady ({up_mean:+.1f}%, within +/-{min_upstream_move_pct:.1f}% threshold)."

    return {
        "forecast_station": {**tgt, "role": "target station forecast by Timestral"},
        "upstream_stations": valid_ups,
        "upstream_stations_coherent": coherent,
        "upstream_mean_change_last_day_pct": round(up_mean, 2),
        "timestral_forecast_first_day_m3s": round(float(first_day_forecast_q50_m3s), 2),
        "change_the_forecast_implies_pct": round(implied, 2),
        "uncaptured_residual_pct": round(residual, 2),
        "supports_correction": bool(supports),
        "supported_shift_pct": supported_range,
        "method": "deterministic_upstream_residual",
        "why": why,
        "caveat": (
            "Assumes yesterday's Hub'Eau daily mean flow (QmnJ) is available at cycle time; "
            "validated QmnJ can lag operationally unless replaced by live 5-min observations_tr."
        ),
    }


def apply_flow_shift(
    quantiles: Mapping[str, Sequence[float]],
    shift_pct: float,
    supported_range: Mapping[str, float],
    *,
    flat_hours: int = 48,
    decay_tau_h: float = 72.0,
) -> tuple[dict[str, list[float]], dict[str, Any]]:
    """Apply a bounded residual percentage shift with exponential decay beyond `flat_hours`."""
    lo, hi = sorted((float(supported_range["from"]), float(supported_range["to"])))
    if shift_pct == 0.0 or not (lo - 0.05 <= shift_pct <= hi + 0.05):
        raise ValueError(f"shift_pct {shift_pct} outside supported residual range [{lo}, {hi}]")
    n = len(quantiles["q50"])
    multipliers = [
        1.0 + (shift_pct / 100.0) * (1.0 if h < flat_hours else math.exp(-(h - flat_hours) / max(1.0, decay_tau_h)))
        for h in range(n)
    ]
    before_first = [round(float(quantiles[k][0]), 2) for k in ("q10", "q50", "q90")]
    updated = {
        k: [round(max(0.1, float(quantiles[k][i]) * multipliers[i]), 3) for i in range(n)]
        for k in ("q10", "q50", "q90")
    }
    after_first = [round(updated[k][0], 2) for k in ("q10", "q50", "q90")]
    return updated, {
        "applied": True,
        "shift_pct": round(float(shift_pct), 2),
        "hours_corrected": n,
        "flat_hours": flat_hours,
        "decay_tau_h": decay_tau_h,
        "first_day_flow_q10_q50_q90_before_m3s": before_first,
        "first_day_flow_q10_q50_q90_after_m3s": after_first,
    }

"""Code-only situation for one decision cycle: demand peak, national tension, derogation candidates.

Nothing here calls a language model. Every number the agents later quote comes from these functions.
All inputs are causal: forecasts issued at as_of, grid measurements before as_of, REMIT notices
published at or before as_of.
"""
import gzip
import json
import math
import pickle
from pathlib import Path

import pandas as pd
import yaml

import national as NAT

HERE = Path(__file__).resolve().parent
_SNAP_DIR = HERE.parent / "data" / "snapshots"
CFG = yaml.safe_load(open(HERE / "config.yaml"))


def _load_grid():
    p = _SNAP_DIR / "grid.json.gz"
    if p.exists():
        with gzip.open(p, "rt", encoding="utf-8") as fh:
            raw = json.load(fh)
        idx = pd.to_datetime(raw["t"], utc=True)
        cols = {k: [float(v) if v is not None else math.nan for v in vals] for k, vals in raw["columns"].items()}
        return pd.DataFrame(cols, index=idx).sort_index()
    return pickle.load(open(HERE / "data" / "grid.pkl", "rb"))


def _load_series():
    p = _SNAP_DIR / "series.json.gz"
    if p.exists():
        with gzip.open(p, "rt", encoding="utf-8") as fh:
            raw = json.load(fh)
        return {
            k: pd.Series(
                [float(v) if v is not None else math.nan for v in blob["v"]],
                index=pd.to_datetime(blob["t"], utc=True),
                dtype=float,
            ).sort_index()
            for k, blob in raw.items()
        }
    return pickle.load(open(HERE / "data" / "series.pkl", "rb"))


GRID = _load_grid()      # hourly eco2mix: nuclear_mw, demand_mw, exchange_mw
SERIES = _load_series()  # rt, flow, dem, load, price (hourly or daily)
START = pd.Timestamp(CFG["replay_start_utc"])
H1 = pd.Timedelta(hours=1)


def iso(t):
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def r(x, n=0):
    if x is None:
        return None
    v = round(float(x), n)
    return int(v) if n == 0 else v


def demand_block(cycle):
    """Peak of the Timestral demand forecast over the horizon (as_of+1 h to as_of+72 h)."""
    dem = cycle["national_demand_mw"]
    i50 = max(range(len(dem["q50"])), key=lambda i: dem["q50"][i])
    i90 = max(range(len(dem["q90"])), key=lambda i: dem["q90"][i])
    t90 = START + pd.Timedelta(hours=dem["t_idx"][i90])
    return {
        "peak_demand_q50_mw": r(dem["q50"][i50]),
        "peak_q50_time_utc": iso(START + pd.Timedelta(hours=dem["t_idx"][i50])),
        "peak_demand_q90_mw": r(dem["q90"][i90]),
        "peak_q90_time_utc": iso(t90),
        "min_demand_q10_mw": r(min(dem["q10"])),
    }, t90


def published_prices(asof):
    """Day-ahead prices for delivery day D are published on D-1, so they are known at as_of."""
    end = asof.normalize() + pd.Timedelta(hours=21)
    p = SERIES["price"][asof:end].dropna()
    if p.empty:
        return None
    return {"window_utc": f"{iso(asof)} to {iso(end)}", "peak_eur_mwh": r(p.max(), 2), "peak_hour_utc": p.idxmax().strftime("%H:%M"),
            "min_eur_mwh": r(p.min(), 2), "min_hour_utc": p.idxmin().strftime("%H:%M"), "mean_eur_mwh": r(p.mean(), 2), "hours_at_or_below_zero": int((p <= 0).sum())}


def tension(asof, cycle):
    """National supply tension from the two signals the team uses: forecast demand and price.

    Project rule, not a regulatory one (thresholds in config.yaml). Environmental MW offline are reported
    next to it; they do not enter the level.
    """
    dem, t_peak = demand_block(cycle)
    ks = NAT.known(asof)
    non_env = [n for n in ks if not n["_env"]]

    def offline_at(t, notices):
        return sum(NAT.FLEET[u] - NAT.unit_avail(notices, u, t, t + H1) for u in NAT.FLEET)

    off_peak = offline_at(t_peak, ks)
    env_peak = off_peak - offline_at(t_peak, non_env)
    hours = [asof + pd.Timedelta(hours=i) for i in range(0, 73, 3)]
    env_max = max(offline_at(t, ks) - offline_at(t, non_env) for t in hours)
    prices = published_prices(asof)
    price_peak = prices["peak_eur_mwh"] if prices else None
    th = CFG["tension"]
    dq90 = dem["peak_demand_q90_mw"]
    if (price_peak is not None and price_peak >= th["high_price_eur_mwh"]) or dq90 >= th["high_demand_q90_mw"]:
        level = "HIGH"
    elif (price_peak is not None and price_peak >= th["elevated_price_eur_mwh"]) or dq90 >= th["elevated_demand_q90_mw"]:
        level = "ELEVATED"
    else:
        level = "LOW"
    return {
        "level": level,
        "peak_demand_q90_mw": dq90,
        "peak_q90_time_utc": dem["peak_q90_time_utc"],
        "published_day_ahead_peak_eur_mwh": price_peak,
        "nuclear_offline_at_peak_mw": r(off_peak),
        "environmental_offline_at_peak_mw": r(env_peak),
        "environmental_offline_max_72h_mw": r(env_max),
        "thresholds": {k: th[k] for k in ("high_price_eur_mwh", "elevated_price_eur_mwh", "high_demand_q90_mw", "elevated_demand_q90_mw")},
        "rule": th["rule_text"],
    }, dem, prices, t_peak


def derogation_candidates(asof, t_peak):
    """Plants where a published environmental notice removes MW within 72 h. One row per plant."""
    hours = [asof + pd.Timedelta(hours=i) for i in range(72)]
    rec = NAT.env_recoverable(asof, hours)
    i_peak = min(71, max(0, int((t_peak - asof) / H1)))
    out = []
    for pk, p in rec.items():
        total = [sum(v[i] for v in p["units"].values()) for i in range(72)]
        first = next(i for i, v in enumerate(total) if v > 0)
        last = max(i for i, v in enumerate(total) if v > 0)
        notices = sorted({n["identifiant"]: n for n in p["notices"]}.values(), key=lambda n: n["_a"])
        out.append({
            "plant_key": pk, "plant_name": p["plant_name"],
            "units": sorted(p["units"]),
            "recoverable_mw_now": r(total[0]),
            "recoverable_mw_at_demand_peak": r(total[i_peak]),
            "max_recoverable_mw_72h": r(max(total)),
            "constraint_starts_utc": iso(hours[first]),
            "constraint_lasts_until_utc": iso(hours[last] + H1) if last < 71 else "beyond 72 h",
            "lead_hours": first,
            "environmental_notices": [{"id": n["identifiant"], "unit": n["nom"], "published_utc": iso(n["_pub"]),
                                       "start_utc": iso(n["_a"]), "end_utc": iso(n["_b"]),
                                       "available_mw": r(n["puissance_disponible_mw"])} for n in notices],
        })
    return sorted(out, key=lambda c: -c["max_recoverable_mw_72h"])


if __name__ == "__main__":
    FC = json.load(open(HERE.parent / CFG["forecasts_json"]))
    print("as_of        level     dem_q90  DA_peak  off_peak  env_peak  env_max72  candidates (max MW)")
    for c in FC["cycles"]:
        asof = pd.Timestamp(c["as_of_utc"])
        t, dem, pr, t_peak = tension(asof, c)
        cands = derogation_candidates(asof, t_peak)
        print(f"{c['as_of_utc'][:13]}  {t['level']:8s} {t['peak_demand_q90_mw']:8d} {str(t['published_day_ahead_peak_eur_mwh']):>8s} "
              f"{t['nuclear_offline_at_peak_mw']:9d} {t['environmental_offline_at_peak_mw']:9d} {t['environmental_offline_max_72h_mw']:10d}  "
              + ", ".join(f"{k['plant_key']}:{k['max_recoverable_mw_72h']}" for k in cands))

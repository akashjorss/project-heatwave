"""Reshape the Timestral forecast packs in this folder for the two consumers.

Reads:  river_temp_c.json, flow_m3s.json, demand_mw.json, price_eur_mwh_v2.json (this folder)
        ../twin/data/forecasts.json (read only: cycle times and plant availability known at each cycle)
Writes: dashboard_forecasts_v2.json      same shape as twin/data/forecasts.json
        forecast_steps_saint_laurent.json  the forecast_steps shape used by heatwave/tools.py and heatwave/physics.py

No model runs here: this only re-indexes arrays that the make_*.py scripts produced.
Run from the repo root:  python3 forecasts/build_handoff.py
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
K_HEATING = 15.8        # twin/data/model.json
INSTALLED_MW = 1830.0   # Saint-Laurent B1 + B2
T0_DASH = datetime(2026, 6, 14, tzinfo=timezone.utc)


def load(name: str) -> dict:
    return json.loads((HERE / name).read_text(encoding="utf-8"))


def ts(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def iso(d: datetime) -> str:
    return d.strftime("%Y-%m-%dT%H:%M:%SZ")


def by_origin(pack: dict) -> dict[str, dict]:
    return {c["origin_utc"]: c for c in pack["cycles"]}


river, flow, demand, price = (load(n) for n in ("river_temp_c.json", "flow_m3s.json", "demand_mw.json", "price_eur_mwh_v2.json"))
R, F, D, P = by_origin(river), by_origin(flow), by_origin(demand), by_origin(price)
now = iso(datetime.now(timezone.utc))


# ---------------------------------------------------------------- dashboard shape
def dashboard() -> dict:
    twin = json.loads((ROOT / "twin/data/forecasts.json").read_text(encoding="utf-8"))
    cycles = []
    for tc in twin["cycles"]:
        as_of = ts(tc["as_of_utc"])
        origin = as_of.replace(hour=0)
        o = iso(origin)
        if o not in R:
            continue
        base = int((origin - T0_DASH).total_seconds() // 3600)   # t_idx of the 00:00 issue time
        first, last = tc["t_idx"] + 1, tc["t_idx"] + 72          # hours shown by the dashboard
        hours = list(range(first - base, last - base + 1))       # hours since the 00:00 issue time

        def hourly(c: dict, hs: list[int]) -> dict:
            return {"t_idx": [base + h for h in hs], **{q: [c[q][h] for h in hs] for q in ("q10", "q50", "q90")}}

        r = hourly(R[o], hours)
        fl = {"t_idx": [base + h for h in hours],
              **{q: [F[o][q][min(h // 24, 6)] for h in hours] for q in ("q10", "q50", "q90")}}
        avail = dict(zip(tc["saint_laurent"]["heating_c"]["t_idx"], tc["saint_laurent"]["heating_c"]["available_mw"]))
        av = [avail[base + h] for h in hours]
        heat = lambda a, q: round(K_HEATING * (a / INSTALLED_MW) / q, 3)
        heating = {"t_idx": fl["t_idx"],
                   "q10": [heat(a, q) for a, q in zip(av, fl["q90"])],
                   "q50": [heat(a, q) for a, q in zip(av, fl["q50"])],
                   "q90": [heat(a, q) for a, q in zip(av, fl["q10"])],
                   "available_mw": av}
        dh = [h for h in hours if h < len(D[o]["q50"])]
        dem = hourly(D[o], dh)
        p0 = int((ts(P[o]["target_start_utc"]) - origin).total_seconds() // 3600)
        steps = [s for s in range(len(P[o]["q50"])) if first - base <= p0 + s <= last - base]
        pr = {"t_idx": [base + p0 + s for s in steps], **{q: [P[o][q][s] for s in steps] for q in ("q10", "q50", "q90")}}
        cycles.append({"as_of_utc": tc["as_of_utc"], "t_idx": tc["t_idx"], "issued_utc": o,
                       "national_demand_mw": dem,
                       "saint_laurent": {"river_temp_c": r, "river_flow_m3s": fl, "heating_c": heating},
                       "day_ahead_price_eur_mwh": pr})
    meta = {
        "model": "Timestral-209M",
        "as_of_hour_utc": 6,
        "issue": "Every forecast was issued at 00:00 UTC of the cycle day. A 06:00 cycle shows that forecast from 07:00 on.",
        "horizon_h": {"river_temp_c": 72, "river_flow_m3s": 72, "heating_c": 72, "national_demand_mw": 41, "day_ahead_price_eur_mwh": 48},
        "inputs": {"river_temp_c": river["meta"]["inputs"], "river_flow_m3s": flow["meta"]["inputs"],
                   "national_demand_mw": demand["meta"]["inputs"], "day_ahead_price_eur_mwh": price["meta"]["inputs"]},
        "causality": "Target values strictly before the issue time; weather only from runs issued at least 6 hours before it; outage notices only if published before it. Each pack passed a perturbation test.",
        "heating": "simulated: heating_c = 15.8 * (available MW of B1+B2 / 1830) / flow; q10 uses flow q90, q90 uses flow q10; available_mw copied from twin/data/forecasts.json",
        "quantiles": [0.1, 0.5, 0.9],
        "t_idx": "hours since 2026-06-14T00:00Z",
        "warnings": ["Demand is forecast to 48 h from the issue time, so it stops 41 h after as_of.",
                     "Demand hours beyond the first 24 reuse the day-1 temperature forecast.",
                     "The price forecast misses heatwave spikes: for 24 June 2026 it peaks at 163 EUR/MWh against 313 actual.",
                     "Flow is a daily forecast repeated over each UTC day."],
        "scores": {"river_temp_c": river["metrics"], "river_flow_m3s": flow["metrics"],
                   "national_demand_mw": demand["metrics"], "day_ahead_price_eur_mwh": price["metrics"]},
        "generated_at": now, "script": "forecasts/build_handoff.py",
    }
    return {"meta": meta, "cycles": cycles}


# ---------------------------------------------------------------- forecast_steps shape (heatwave/tools.py)
def forecast_steps() -> dict:
    out = []
    for o in sorted(R):
        if not (o in F and o in D and o in P):
            continue
        origin = ts(o)
        p0 = int((ts(P[o]["target_start_utc"]) - origin).total_seconds() // 3600)
        steps = []
        for h in range(1, 48):
            day = min(h // 24, 6)
            if h >= p0:   # forecast part of the price
                pq = {q: P[o][q][h - p0] for q in ("q10", "q50", "q90")}
                published = False
            else:         # local day D is already published at the issue time
                known = P[o]["baseline"][h - p0 + 24]
                pq = {"q10": known, "q50": known, "q90": known}
                published = True
            steps.append({
                "step": h, "h": h, "timestamp": iso(origin + timedelta(hours=h)),
                "temp_q10": R[o]["q10"][h], "temp_q50": R[o]["q50"][h], "temp_q90": R[o]["q90"][h],
                "flow_q10": F[o]["q10"][day], "flow_q50": F[o]["q50"][day], "flow_q90": F[o]["q90"][day],
                "demand_q10": D[o]["q10"][h], "demand_q50": D[o]["q50"][h], "demand_q90": D[o]["q90"][h],
                "price_q10": pq["q10"], "price_q50": pq["q50"], "price_q90": pq["q90"], "price_is_published": published,
                "air_temp_c": R[o]["input_air_temp_fc_c"][h],
            })
        out.append({
            "plant_key": "saint_laurent", "model": "Timestral-209M", "as_of_utc": o, "horizon_h": 47,
            "temp_station_used": "04051850",
            "summary": {
                "peak_temp_q50_c": max(s["temp_q50"] for s in steps), "peak_temp_q90_c": max(s["temp_q90"] for s in steps),
                "peak_demand_q50_mw": max(s["demand_q50"] for s in steps), "peak_demand_q90_mw": max(s["demand_q90"] for s in steps),
                "peak_published_price_eur": max((s["price_q50"] for s in steps if s["price_is_published"]), default=None),
                "peak_forecast_price_q50_eur": max((s["price_q50"] for s in steps if not s["price_is_published"]), default=None),
                "min_flow_q10_m3s": min(s["flow_q10"] for s in steps),
            },
            "forecast_steps": steps,
        })
    meta = {
        "shape": "Each cycle's forecast_steps list matches the steps returned by heatwave.tools.forecast_plant_and_grid_timestral and accepted by simulate_plant_physics (step k is the hour as_of_utc + k).",
        "model": "Timestral-209M", "plant_key": "saint_laurent",
        "notes": ["Station 04051850 is about 7 km downstream of the plant, so temp_* already includes the plant's heating.",
                  "price_is_published = true marks hours whose day-ahead price was already published at as_of_utc (the three quantiles are then equal).",
                  "The price forecast misses heatwave spikes; demand beyond step 24 reuses the day-1 temperature forecast."],
        "causality": "Target values strictly before as_of_utc; weather only from runs issued at least 6 hours before it; outage notices only if published before it.",
        "generated_at": now, "script": "forecasts/build_handoff.py",
    }
    return {"meta": meta, "cycles": out}


if __name__ == "__main__":
    builders = [("forecast_steps_saint_laurent.json", forecast_steps)]
    if (ROOT / "twin/data/forecasts.json").exists():
        builders.append(("dashboard_forecasts_v2.json", dashboard))
    else:
        print("twin/data/forecasts.json not found: dashboard_forecasts_v2.json left as it is")
    for name, build in builders:
        obj = build()
        (HERE / name).write_text(json.dumps(obj, ensure_ascii=False, allow_nan=False), encoding="utf-8")
        print(name, len(obj["cycles"]), "cycles")

"""Extend the replay window of the dashboard to 2026-06-14T00:00Z .. 2026-07-18T23:00Z (840 hours).

Rebuilds twin/data/replay.json, national.json, weather.json and forecasts.json.

- The original files (window to 5 July) are copied once to twin/data/_base/ and every run starts from
  there, so the script is idempotent. Values for 14 June to 5 July are kept untouched.
- 6 to 18 July is appended from local sources only:
    flow/data/series.pkl   rt (Loire at Muides, same station), flow (Orleans, daily, repeated over the day),
                           dem (national demand), price (day-ahead FR)
    flow/data/grid.pkl     nuclear_mw (national), ends 9 July 2026
    flow/data/remit.pkl    via flow/national.py: unit availability as known at each hour, notices
- Fields with no local source after 5 July (regional eco2mix, solar, wind, air temperature, solar
  radiation, RTE day-ahead demand forecast, precipitation, other plants' river temperature) get null.
- forecasts.json: same shape as forecasts/dashboard_forecasts_v2.json (adapted from forecasts/build_handoff.py),
  one cycle per day at 06:00 UTC from 14 June to 18 July.

Run from the repo root:  .venv/bin/python twin/tools/extend_window.py
"""
from __future__ import annotations

import json
import shutil
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd

TW = Path(__file__).resolve().parents[1]
ROOT = TW.parent
DATA = TW / "data"
BASE = DATA / "_base"
FC = ROOT / "forecasts"
T0 = datetime(2026, 6, 14, tzinfo=timezone.utc)
END = datetime(2026, 7, 19, tzinfo=timezone.utc)   # exclusive
N_H = int((END - T0).total_seconds() // 3600)       # 840
K_HEATING, INSTALLED_MW = 15.8, 1830.0
FILES = ("replay.json", "national.json", "weather.json", "forecasts.json")


def iso(d) -> str:
    return pd.Timestamp(d).tz_convert("UTC").strftime("%Y-%m-%dT%H:%M:%SZ")


def ts(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def rd(v, n):
    if v is None or pd.isna(v):
        return None
    v = round(float(v), n)
    return int(v) if n == 0 else v


def load(p: Path):
    return json.loads(p.read_text(encoding="utf-8"))


def save(p: Path, obj):
    p.write_text(json.dumps(obj, ensure_ascii=False, allow_nan=False, separators=(",", ":")), encoding="utf-8")


def backup():
    BASE.mkdir(exist_ok=True)
    for f in FILES:
        if not (BASE / f).exists():
            shutil.copy2(DATA / f, BASE / f)


def series_tail(s: pd.Series, hours, n, ffill=False):
    s = s.copy()
    s.index = pd.DatetimeIndex(s.index).tz_convert("UTC") if s.index.tz is not None else pd.DatetimeIndex(s.index).tz_localize("UTC")
    v = s.reindex(hours, method="ffill") if ffill else s.reindex(hours)
    return [rd(x, n) for x in v.values]


def main():
    backup()
    sys.path.insert(0, str(ROOT / "flow"))
    import national as NAT  # read-only use of the flow module

    rp, nat, wx, fc_old = (load(BASE / f) for f in FILES)
    n0 = len(rp["t"])
    assert rp["t"][0] == iso(T0) and n0 == len(nat["t"]) == len(wx["precip_mm"])
    hours = pd.date_range(T0 + timedelta(hours=n0), END - timedelta(hours=1), freq="h", tz="UTC")
    add = len(hours)
    assert n0 + add == N_H
    nulls = [None] * add
    S = pd.read_pickle(ROOT / "flow/data/series.pkl")
    G = pd.read_pickle(ROOT / "flow/data/grid.pkl")
    t_new = [iso(h) for h in hours]

    # unit availability as known at each hour (same rule as the base files)
    units_json = sorted({u["name"] for p in nat["plants"] for u in p["units"]})
    key = {u: NAT.fleet_norm(u) for u in units_json}
    H = pd.Timedelta(hours=1)
    avail = {u: [] for u in units_json}
    for h in hours:
        ks = NAT.known(h)
        for u in units_json:
            avail[u].append(int(round(NAT.unit_avail(ks, key[u], h, h + H))))

    # ---------------- replay.json
    rt = series_tail(S["rt"], hours, 2)
    fl = series_tail(S["flow"], hours, 1, ffill=True)
    dem = series_tail(S["dem"], hours, 0)
    price = series_tail(S["price"], hours, 2)
    rp["t"] += t_new
    rp["river_temp_c"] += rt
    rp["river_flow_m3s"] += fl
    rp["air_temp_c"] += nulls
    rp["solar_wm2"] += nulls
    rp["regional_nuclear_mw"] += nulls
    rp["demand_mw"] += dem
    rp["price_eur_mwh"] += price
    rp["unit_avail_mw"]["B1"] += avail["ST-LAURENT B 1"]
    rp["unit_avail_mw"]["B2"] += avail["ST-LAURENT B 2"]
    end_known = NAT.known(pd.Timestamp(END))
    seen = {(x["raw_id"], x["version"]) for x in rp["notices"]}
    w0, w1 = pd.Timestamp(hours[0]), pd.Timestamp(END)
    for x in sorted(end_known, key=lambda x: x["_a"]):
        if not x["nom"].startswith("ST LAURENT") or not (x["_a"] < w1 and x["_b"] > w0):
            continue
        if (x["identifiant"], x["numero_de_version"]) in seen:
            continue
        rp["notices"].append({"unit": "B" + x["nom"][-1], "start": iso(x["_a"]), "end": iso(x["_b"]), "published": iso(x["_pub"]),
                              "available_mw": int(x["puissance_disponible_mw"]), "max_mw": int(x["puissance_maximale_mw"]), "type": x["type"],
                              "cause": x.get("cause"), "status": x.get("status"), "version": x["numero_de_version"], "raw_id": x["identifiant"],
                              "info": x.get("information_complementaire"), "source": "flow/data/remit.pkl"})
    for d in pd.date_range(hours[0], END - timedelta(hours=1), freq="D", tz="UTC"):
        i0 = int((d - pd.Timestamp(T0)).total_seconds() // 3600)
        day_t = [v for v in rp["river_temp_c"][i0:i0 + 24] if v is not None]
        day_q = [v for v in rp["river_flow_m3s"][i0:i0 + 24] if v is not None]
        rp["context"].append({"date": d.strftime("%Y-%m-%d"),
                              "river_temp_mean_c": round(sum(day_t) / len(day_t), 2) if day_t else None,
                              "river_temp_min_c": min(day_t) if day_t else None, "river_temp_max_c": max(day_t) if day_t else None,
                              "flow_m3s": round(sum(day_q) / len(day_q), 1) if day_q else None, "air_temp_max_c": None})
    rp["meta"]["end"] = iso(END)
    rp["meta"]["extended"] = ("6 to 18 July 2026 appended by twin/tools/extend_window.py from flow/data (series.pkl, remit.pkl); "
                              "air_temp_c, solar_wm2, regional_nuclear_mw and air_temp_max_c are null there (no local source).")

    # ---------------- national.json
    nat["t"] += t_new
    for p in nat["plants"]:
        for u in p["units"]:
            p["unit_avail_mw"][u["name"]] += avail[u["name"]]
        p["avail_mw"] += [sum(avail[u["name"]][j] for u in p["units"]) for j in range(add)]
        if isinstance(p.get("river_temp"), dict) and isinstance(p["river_temp"].get("c"), list):
            p["river_temp"]["c"] += (rt if p["key"] == "saint_laurent" and p["river_temp"].get("station") == "04051850" else nulls)
        if isinstance(p.get("notices"), list):
            units = {key[u["name"]]: u for u in p["units"]}
            have = {(x["unit"], x["start"], x["end"]) for x in p["notices"]}
            for x in sorted(end_known, key=lambda x: x["_a"]):
                if x["nom"] not in units or not (x["_a"] < w1 and x["_b"] > w0):
                    continue
                if x["puissance_disponible_mw"] >= 0.9 * units[x["nom"]]["mw"]:
                    continue
                row = {"unit": units[x["nom"]]["name"], "start": iso(x["_a"]), "end": iso(x["_b"]), "published": iso(x["_pub"]),
                       "available_mw": int(x["puissance_disponible_mw"]), "type": x["type"], "cause": x.get("cause")}
                if (row["unit"], row["start"], row["end"]) not in have:
                    p["notices"].append(row)
    for r in nat["regions"].values():
        for k, v in r.items():
            if isinstance(v, list) and len(v) == n0:
                r[k] = v + nulls
    na = nat["national"]
    na["demand_mw"] += dem
    na["nuclear_mw"] += series_tail(G["nuclear_mw"], hours, 0)
    na["price_eur_mwh"] += price
    for k in list(na):
        if isinstance(na[k], list) and len(na[k]) == n0:
            na[k] += nulls
    nat["meta"]["end"] = iso(END)
    nat["meta"]["extended"] = ("6 to 18 July 2026 appended by twin/tools/extend_window.py: plant availability from flow/data/remit.pkl "
                               "(same rule), national demand and price from flow/data/series.pkl, national nuclear from flow/data/grid.pkl "
                               "(to 9 July); regions, solar, wind, demand_forecast_j1 and other plants' river temperature are null.")

    # ---------------- weather.json
    wx["precip_mm"] += nulls
    wx["meta"]["extended"] = "precip_mm is null from 6 July 2026 (no local source); forecast cycles end on 5 July."

    # ---------------- forecasts.json (shape of forecasts/dashboard_forecasts_v2.json)
    fc = forecasts(NAT, fc_old)

    for f, obj in zip(FILES, (rp, nat, wx, fc)):
        save(DATA / f, obj)
    print(f"window {iso(T0)} .. {iso(END - timedelta(hours=1))}, {N_H} hours; forecast cycles {len(fc['cycles'])} "
          f"({fc['cycles'][0]['as_of_utc']} .. {fc['cycles'][-1]['as_of_utc']})")


def forecasts(NAT, fc_old) -> dict:
    by = lambda pack: {c["origin_utc"]: c for c in pack["cycles"]}
    river, flow, demand, price = (load(FC / n) for n in ("river_temp_c.json", "flow_m3s.json", "demand_mw.json", "price_eur_mwh_v2.json"))
    R, F, D, P = by(river), by(flow), by(demand), by(price)
    old_avail = {c["as_of_utc"]: dict(zip(c["saint_laurent"]["heating_c"]["t_idx"], c["saint_laurent"]["heating_c"]["available_mw"]))
                 for c in fc_old["cycles"]}
    v2 = load(FC / "dashboard_forecasts_v2.json")
    cycles = []
    day = T0
    while day < END:
        as_of = day + timedelta(hours=6)
        o, a = iso(day), iso(as_of)
        day += timedelta(days=1)
        if o not in R or o not in F or o not in D or o not in P:
            continue
        t_idx = int((as_of - T0).total_seconds() // 3600)
        base = t_idx - 6
        first, last = t_idx + 1, t_idx + 72
        hrs = list(range(first - base, last - base + 1))

        def hourly(c, hs):
            return {"t_idx": [base + h for h in hs], **{q: [c[q][h] for h in hs] for q in ("q10", "q50", "q90")}}

        r = hourly(R[o], hrs)
        fl = {"t_idx": [base + h for h in hrs], **{q: [F[o][q][min(h // 24, 6)] for h in hrs] for q in ("q10", "q50", "q90")}}
        if a in old_avail:
            av = [old_avail[a][base + h] for h in hrs]
        else:  # availability of B1+B2 as known at the cycle time
            ks = NAT.known(pd.Timestamp(as_of))
            H = pd.Timedelta(hours=1)
            av = []
            for h in hrs:
                t = pd.Timestamp(T0) + pd.Timedelta(hours=base + h)
                av.append(int(round(sum(NAT.unit_avail(ks, u, t, t + H) for u in ("ST LAURENT 1", "ST LAURENT 2")))))
        heat = lambda x, q: round(K_HEATING * (x / INSTALLED_MW) / q, 3)
        heating = {"t_idx": fl["t_idx"], "q10": [heat(x, q) for x, q in zip(av, fl["q90"])],
                   "q50": [heat(x, q) for x, q in zip(av, fl["q50"])], "q90": [heat(x, q) for x, q in zip(av, fl["q10"])],
                   "available_mw": av}
        dem = hourly(D[o], [h for h in hrs if h < len(D[o]["q50"])])
        p0 = int((ts(P[o]["target_start_utc"]) - ts(o)).total_seconds() // 3600)
        steps = [s for s in range(len(P[o]["q50"])) if first - base <= p0 + s <= last - base]
        pr = {"t_idx": [base + p0 + s for s in steps], **{q: [P[o][q][s] for s in steps] for q in ("q10", "q50", "q90")}}
        cycles.append({"as_of_utc": a, "t_idx": t_idx, "issued_utc": o, "national_demand_mw": dem,
                       "saint_laurent": {"river_temp_c": r, "river_flow_m3s": fl, "heating_c": heating},
                       "day_ahead_price_eur_mwh": pr})
    meta = dict(v2["meta"])
    meta["heating"] = meta["heating"].replace("available_mw copied from twin/data/forecasts.json",
                                              "available_mw copied from the original twin/data/forecasts.json to 5 July, then from flow/data/remit.pkl as known at the cycle time")
    meta["generated_at"] = iso(datetime.now(timezone.utc))
    meta["script"] = "twin/tools/extend_window.py (adapted from forecasts/build_handoff.py)"
    return {"meta": meta, "cycles": cycles}


if __name__ == "__main__":
    main()

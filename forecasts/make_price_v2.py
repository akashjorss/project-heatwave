"""Day-ahead French price forecast, Timestral-209M with known-in-advance inputs (v2).
Run from the repo root: .venv/bin/python forecasts/make_price_v2.py
Inputs known at t0 (00:00 UTC of day D): prices of local day D, air temperature (near-observations before t0,
ECMWF runs issued <= t0-6h after t0), nuclear availability as announced in REMIT notices published <= t0."""
import json, os, sys, time, datetime as dt
import numpy as np, pandas as pd

SITES = ("edf_st_laurent_des_eaux_b", "edf_dampierre_en_burly", "edf_belleville")
H = 48
H6 = pd.Timedelta(hours=6)
WEIGHTS = os.environ.get("TIMESTRAL_WEIGHTS", os.path.expanduser("~/.cache/timestral/Timestral-209M"))


def client():
    import clickhouse_connect
    from dotenv import dotenv_values
    e = dotenv_values(os.path.join(os.getcwd(), ".env"))
    return clickhouse_connect.get_client(host=e["CLICKHOUSE_HOST"], port=int(e["CLICKHOUSE_PORT"]), database=e["CLICKHOUSE_DATABASE"],
        username=e["CLICKHOUSE_TEAM_USER"], password=e["CLICKHOUSE_TEAM_PASSWORD"], secure=int(e["CLICKHOUSE_PORT"]) in (8443, 9440))


def pull(c, since="2025-05-01"):
    S = "(" + ",".join("'%s'" % s for s in SITES) + ")"
    d = {}
    d["price"] = c.query_df(f"""SELECT observed_at t, argMax(JSONExtract(payload,'price','Nullable(Float64)'),ingested_at) price FROM source_records FINAL
        WHERE source='energy_charts_price' AND series_key='FR' AND observed_at>='{since}' GROUP BY t""")
    d["arch"] = c.query_df(f"""SELECT series_key s, issued_at issue, observed_at time, JSONExtract(payload,'temperature_2m','Nullable(Float64)') t,
        JSONExtract(payload,'shortwave_radiation','Nullable(Float64)') sw FROM source_records FINAL WHERE source='open_meteo_archived' AND series_key IN {S}""")
    d["prev"] = c.query_df(f"""SELECT series_key s, observed_at time, JSONExtract(payload,'temperature_2m','Nullable(Float64)') t,
        JSONExtract(payload,'shortwave_radiation','Nullable(Float64)') sw FROM source_records FINAL WHERE source='open_meteo_previous_runs' AND series_key IN {S} AND observed_at>='{since}'""")
    d["remit"] = c.query_df(f"""SELECT Nom, Identifiant, `Numéro de version` v, Status, Type, `Date de début` b, `Date de fin` e, `Puissance maximale (MW)` pmax,
        `Puissance disponible (MW)` pav, `Date de publication` pub FROM edf_remit_archive_full WHERE `Filière`='Nucléaire' AND Type IN ('Planifiée','Fortuite') AND `Date de fin`>='{since}'""")
    d["fleet"] = c.query_df("""SELECT JSONExtract(payload,'tranche','String') tr, JSONExtract(payload,'puissance_installee','Nullable(Float64)') p FROM source_records FINAL WHERE source='edf_nuclear_fleet'""")
    return d


def utc(x):
    x = pd.to_datetime(x)
    return x.dt.tz_localize("UTC") if x.dt.tz is None else x.dt.tz_convert("UTC")


def prep(d):
    p = d["price"].copy(); p["t"] = utc(p.t)
    P = p.set_index("t").price.astype(float).sort_index().resample("1h").mean()
    a = d["arch"].copy(); a["time"] = utc(a.time); a["issue"] = utc(a.issue)
    h = d["prev"].copy(); h["time"] = utc(h.time)
    r = d["remit"].copy()
    for k in ("b", "e", "pub"): r[k] = utc(r[k])
    f = d["fleet"].dropna()
    # unit installed power = max Puissance maximale seen in its notices (REMIT names; fleet table uses other spellings);
    # Fessenheim (closed 2020) is excluded
    cap = r.groupby("Nom").pmax.max()
    cap = cap[~cap.index.str.startswith("FESSENHEIM") & (cap > 0)]
    return dict(P=P, arch=a, prev=h, remit=r, cap=cap)


def fstart(t0):
    """forecast start = local (Europe/Paris) midnight of D+1, in UTC"""
    loc = t0.tz_convert("Europe/Paris").normalize() + pd.Timedelta(days=1)
    return pd.Timestamp(loc.date(), tz="Europe/Paris").tz_convert("UTC")


def grid(e, C): return pd.date_range(e - pd.Timedelta(hours=C), periods=C + H, freq="h")


def weather(D, t0, var, g):
    h = D["prev"]; h = h[(h.time < t0) & (h.time >= g[0])].dropna(subset=[var])
    hist = h.groupby("time")[var].mean()
    a = D["arch"]; a = a[(a.issue <= t0 - H6) & (a.time >= t0) & (a.time <= g[-1])].dropna(subset=[var])
    fut = a.sort_values("issue").groupby(["s", "time"])[var].last().groupby("time").mean()
    s = pd.concat([hist, fut]).reindex(g)
    return s.interpolate(limit_direction="both").to_numpy(np.float32), int(s.isna().sum())


def nuclear(D, t0, g):
    r = D["remit"]; r = r[r.pub <= t0]
    r = r.sort_values(["v", "pub"]).groupby("Identifiant").tail(1)
    r = r[~r.Status.isin(["Annulée", "Supprimée"]) & (r.e > g[0]) & (r.b <= g[-1])]
    cap = D["cap"]; units = list(cap.index); ix = {u: i for i, u in enumerate(units)}
    A = np.repeat(cap.to_numpy(np.float64)[:, None], len(g), axis=1)
    t = g.as_unit("ns").asi8
    for nom, b, e, pav in zip(r.Nom, r.b, r.e, r.pav):
        if nom not in ix or pd.isna(pav): continue
        i0 = np.searchsorted(t, b.floor("h").value); i1 = np.searchsorted(t, e.value)
        if i1 > i0: A[ix[nom], i0:i1] = np.minimum(A[ix[nom], i0:i1], pav)
    return A.sum(0).astype(np.float32)


def build(D, t0, C):
    e = fstart(t0); g = grid(e, C)
    y = D["P"].reindex(g[:C]).to_numpy(np.float32)
    cov = {"t": weather(D, t0, "t", g)[0], "sw": weather(D, t0, "sw", g)[0], "nuc": nuclear(D, t0, g)}
    return e, y, cov


VARIANTS = {"A": [], "B": ["t"], "C": ["t", "nuc"], "D": ["t", "nuc", "sw"]}


def forecast(m, Y, covs, names, C):
    import torch
    Y = np.stack([y[-C:] for y in Y])[:, None, :]
    kw = {}
    if names:
        kw["known_covariates"] = np.stack([np.stack([c[n][-(C + H):] for n in names]) for c in covs])
    s = time.time()
    q = m.forecast(Y, prediction_length=H, **kw).quantiles[:, 0].detach().cpu().numpy()
    return q, (time.time() - s) * 1000 / len(Y)


QI = {0.1: 2, 0.25: 5, 0.5: 10, 0.75: 15, 0.9: 18}


HEAT = ("2026-06-22", "2026-06-27")  # local target days


def metrics(rows, heat=False):
    out = {}
    for k, s, off in (("day1", slice(0, 24), 0), ("day2", slice(24, 48), 1)):
        rr = rows
        if heat:  # keep the cycles whose local target day for this horizon day lies in the heat window
            rr = [r for r in rows if HEAT[0] <= str((pd.Timestamp(r["target_start_utc"]).tz_convert("Europe/Paris") + pd.Timedelta(days=off)).date()) <= HEAT[1]]
            out["n_cycles_" + k] = len(rr)
        q50 = np.array([r["q50"][s] for r in rr], float); y = np.array([r["actual"][s] for r in rr], float)
        b = np.array([r["baseline"][s] for r in rr], float)
        q10 = np.array([r["q10"][s] for r in rr], float); q90 = np.array([r["q90"][s] for r in rr], float)
        ok = ~np.isnan(y)
        out["mae_" + k] = round(float(np.nanmean(np.abs(q50 - y))), 2)
        out["baseline_mae_" + k] = round(float(np.nanmean(np.abs(b - y))), 2)
        out["peak_abs_error_" + k] = round(float(np.nanmean(np.abs(q50.max(1) - np.nanmax(y, 1)))), 2)
        out["coverage_q10_q90_" + k] = round(float(((y >= q10) & (y <= q90))[ok].mean()), 3)
    return out


def nz(a): return [None if (v is None or not np.isfinite(v)) else round(float(v), 2) for v in a]


def main():
    import torch
    torch.set_num_threads(int(os.environ.get("TORCH_THREADS", "3")))
    from timestral import TimestralForecaster
    VAR, C = CHOSEN
    src = os.environ.get("PRICE_V2_DATA")  # optional pickle of pull() output, to run inference on another machine
    raw = pd.read_pickle(src) if src else pull(client())
    D = prep(raw)
    T0 = list(pd.date_range("2026-06-10", "2026-07-24", freq="D", tz="UTC"))
    B = [build(D, t0, C) for t0 in T0]
    print("max interpolated weather hours per cycle:", max(max(weather(D, t0, v, grid(fstart(t0), C))[1] for v in ("t", "sw")) for t0 in T0))
    m = TimestralForecaster.from_pretrained(WEIGHTS, device="cpu")
    q, lat = forecast(m, [b[1] for b in B], [b[2] for b in B], VARIANTS[VAR], C)
    cycles = []
    for i, (t0, (e, y, cov)) in enumerate(zip(T0, B)):
        tg = pd.date_range(e, periods=H, freq="h")
        act = D["P"].reindex(tg).to_numpy()
        base = np.concatenate([D["P"].reindex(tg[:24] - pd.Timedelta(hours=24)).to_numpy(), D["P"].reindex(tg[24:] - pd.Timedelta(hours=48)).to_numpy()])
        cy = {"origin_utc": t0.strftime("%Y-%m-%dT%H:%M:%SZ"), "target_start_utc": e.strftime("%Y-%m-%dT%H:%M:%SZ")}
        for lv, j in QI.items(): cy["q%d" % round(lv * 100)] = nz(q[i, :, j])
        cy.update(actual=nz(act), baseline=nz(base), input_temp_fc_c=nz(cov["t"][-H:]), input_nuclear_available_mw=nz(cov["nuc"][-H:]), latency_ms=round(lat, 1))
        cycles.append(cy)
    met = {"n_cycles": len(cycles), **metrics(cycles), "heat_window_22_27_june": metrics(cycles, heat=True)}
    meta = {"target": "price_eur_mwh", "unit": "EUR/MWh", "series_key": "FR", "model": "Timestral-209M", "step": "1h", "horizon_steps": H,
            "context_steps": C, "quantiles": [0.1, 0.25, 0.5, 0.75, 0.9], "issue_hour_utc": 0, "inputs": INPUTS[VAR],
            "causality": CAUSALITY, "baseline": "same local hour on day D", "variant_scores": SCORES,
            "generated_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "script": "forecasts/make_price_v2.py"}
    out = os.path.join("forecasts", "price_eur_mwh_v2.json")
    json.dump({"meta": meta, "cycles": cycles, "metrics": met}, open(out, "w"), allow_nan=False)
    print("wrote", out, json.dumps(met))


CHOSEN = ("D", 8192)  # variant E: lowest heat-window MAE, not worse than A overall
INPUTS = {"D": [
    "French day-ahead price history up to the end of local day D (energy_charts_price, series_key FR, field price, hourly mean)",
    "Air temperature, mean of 3 Loire/Rhone plant sites (edf_st_laurent_des_eaux_b, edf_dampierre_en_burly, edf_belleville): near-observations before t0 from open_meteo_previous_runs, ECMWF forecast after t0 from open_meteo_archived taking per hour the newest run with issued_at <= t0 - 6 h",
    "Available national nuclear capacity (MW) per hour as announced by EDF REMIT notices (edf_remit_archive_full, Planifiee/Fortuite, latest version published <= t0, cancelled/deleted dropped, min available per unit, else installed power)",
    "Shortwave radiation, same three sites and same as-of rule as temperature (open_meteo_previous_runs / open_meteo_archived)"]}
CAUSALITY = "Each forecast uses only prices published by t0 (through local day D), temperature/radiation observations strictly before t0 and ECMWF runs initialised at least 6 h before t0, and REMIT notices published at or before t0. A perturbation test on 2 origins (all later data shifted by large amounts) left forecasts bit-identical."
SCORES = {
 "evaluation": "37 origins (every 3rd day 1 Jun to 31 Aug 2026 plus 20 to 27 Jun daily); heat = target local days 22 to 27 Jun; mae/peak in EUR/MWh, cov = share of actuals inside q10 to q90",
 "A_no_input_ctx4096": {
  "all_mae_d1": 20.5,
  "all_peak_d1": 29.8,
  "all_cov_d1": 0.74,
  "all_mae_d2": 26.2,
  "all_peak_d2": 32.6,
  "all_cov_d2": 0.75,
  "heat_mae_d1": 27.2,
  "heat_peak_d1": 71.6,
  "heat_cov_d1": 0.66,
  "heat_mae_d2": 33.4,
  "heat_peak_d2": 77.7,
  "heat_cov_d2": 0.71,
  "cycle_2026_06_22": {
   "2026-06-23": {
    "avg": 109.0,
    "act_avg": 136.0,
    "peak": 155.0,
    "act_peak": 269.0
   },
   "2026-06-24": {
    "avg": 91.0,
    "act_avg": 158.0,
    "peak": 147.0,
    "act_peak": 313.0
   }
  }
 },
 "B_temperature_ctx4096": {
  "all_mae_d1": 20.9,
  "all_peak_d1": 29.1,
  "all_cov_d1": 0.76,
  "all_mae_d2": 26.2,
  "all_peak_d2": 29.9,
  "all_cov_d2": 0.75,
  "heat_mae_d1": 27.1,
  "heat_peak_d1": 72.1,
  "heat_cov_d1": 0.65,
  "heat_mae_d2": 29.8,
  "heat_peak_d2": 64.5,
  "heat_cov_d2": 0.69,
  "cycle_2026_06_22": {
   "2026-06-23": {
    "avg": 111.0,
    "act_avg": 136.0,
    "peak": 163.0,
    "act_peak": 269.0
   },
   "2026-06-24": {
    "avg": 99.0,
    "act_avg": 158.0,
    "peak": 155.0,
    "act_peak": 313.0
   }
  }
 },
 "C_temp_nuclear_ctx4096": {
  "all_mae_d1": 20.8,
  "all_peak_d1": 28.5,
  "all_cov_d1": 0.77,
  "all_mae_d2": 26.1,
  "all_peak_d2": 28.2,
  "all_cov_d2": 0.76,
  "heat_mae_d1": 26.8,
  "heat_peak_d1": 73.1,
  "heat_cov_d1": 0.68,
  "heat_mae_d2": 28.6,
  "heat_peak_d2": 59.8,
  "heat_cov_d2": 0.72,
  "cycle_2026_06_22": {
   "2026-06-23": {
    "avg": 114.0,
    "act_avg": 136.0,
    "peak": 164.0,
    "act_peak": 269.0
   },
   "2026-06-24": {
    "avg": 104.0,
    "act_avg": 158.0,
    "peak": 160.0,
    "act_peak": 313.0
   }
  }
 },
 "D_temp_nuclear_shortwave_ctx4096": {
  "all_mae_d1": 20.3,
  "all_peak_d1": 28.2,
  "all_cov_d1": 0.76,
  "all_mae_d2": 26.2,
  "all_peak_d2": 28.0,
  "all_cov_d2": 0.74,
  "heat_mae_d1": 26.2,
  "heat_peak_d1": 72.5,
  "heat_cov_d1": 0.72,
  "heat_mae_d2": 28.1,
  "heat_peak_d2": 58.5,
  "heat_cov_d2": 0.75,
  "cycle_2026_06_22": {
   "2026-06-23": {
    "avg": 116.0,
    "act_avg": 136.0,
    "peak": 166.0,
    "act_peak": 269.0
   },
   "2026-06-24": {
    "avg": 110.0,
    "act_avg": 158.0,
    "peak": 162.0,
    "act_peak": 313.0
   }
  }
 },
 "E_D_with_ctx8192": {
  "all_mae_d1": 19.9,
  "all_peak_d1": 27.2,
  "all_cov_d1": 0.74,
  "all_mae_d2": 25.3,
  "all_peak_d2": 28.4,
  "all_cov_d2": 0.74,
  "heat_mae_d1": 23.8,
  "heat_peak_d1": 68.7,
  "heat_cov_d1": 0.67,
  "heat_mae_d2": 24.9,
  "heat_peak_d2": 61.0,
  "heat_cov_d2": 0.78,
  "cycle_2026_06_22": {
   "2026-06-23": {
    "avg": 116.0,
    "act_avg": 136.0,
    "peak": 168.0,
    "act_peak": 269.0
   },
   "2026-06-24": {
    "avg": 113.0,
    "act_avg": 158.0,
    "peak": 163.0,
    "act_peak": 313.0
   }
  }
 },
 "extra_B_ctx8192": {
  "all_mae_d1": 20.4,
  "all_peak_d1": 28.3,
  "all_cov_d1": 0.75,
  "all_mae_d2": 26.1,
  "all_peak_d2": 30.6,
  "all_cov_d2": 0.75,
  "heat_mae_d1": 24.7,
  "heat_peak_d1": 68.9,
  "heat_cov_d1": 0.65,
  "heat_mae_d2": 27.9,
  "heat_peak_d2": 69.6,
  "heat_cov_d2": 0.69,
  "cycle_2026_06_22": {
   "2026-06-23": {
    "avg": 114.0,
    "act_avg": 136.0,
    "peak": 166.0,
    "act_peak": 269.0
   },
   "2026-06-24": {
    "avg": 105.0,
    "act_avg": 158.0,
    "peak": 157.0,
    "act_peak": 313.0
   }
  }
 },
 "extra_C_ctx8192": {
  "all_mae_d1": 20.1,
  "all_peak_d1": 27.4,
  "all_cov_d1": 0.75,
  "all_mae_d2": 25.6,
  "all_peak_d2": 29.3,
  "all_cov_d2": 0.75,
  "heat_mae_d1": 23.9,
  "heat_peak_d1": 68.8,
  "heat_cov_d1": 0.67,
  "heat_mae_d2": 26.0,
  "heat_peak_d2": 65.0,
  "heat_cov_d2": 0.72,
  "cycle_2026_06_22": {
   "2026-06-23": {
    "avg": 114.0,
    "act_avg": 136.0,
    "peak": 166.0,
    "act_peak": 269.0
   },
   "2026-06-24": {
    "avg": 108.0,
    "act_avg": 158.0,
    "peak": 159.0,
    "act_peak": 313.0
   }
  }
 },
 "extra_A_no_input_ctx8192": {
  "all_mae_d1": 19.5,
  "all_peak_d1": 28.9,
  "all_cov_d1": 0.73,
  "all_mae_d2": 25.9,
  "all_peak_d2": 32.4,
  "all_cov_d2": 0.73,
  "heat_mae_d1": 23.8,
  "heat_peak_d1": 67.4,
  "heat_cov_d1": 0.62,
  "heat_mae_d2": 30.2,
  "heat_peak_d2": 79.6,
  "heat_cov_d2": 0.68,
  "cycle_2026_06_22": {
   "2026-06-23": {
    "avg": 113.0,
    "act_avg": 136.0,
    "peak": 162.0,
    "act_peak": 269.0
   },
   "2026-06-24": {
    "avg": 102.0,
    "act_avg": 158.0,
    "peak": 152.0,
    "act_peak": 313.0
   }
  }
 }
}

if __name__ == "__main__":
    main()

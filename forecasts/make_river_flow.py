"""Timestral forecast pack: hourly Loire temperature (04051850) and daily Loire flow at Orleans (K435001010).

Run from the repo root:  .venv/bin/python forecasts/make_river_flow.py
Options: --infer-host macmini (run only the model call over ssh), --only river|flow.
Pulls from ClickHouse (read-only login from .env), forecasts 45 daily 00 UTC cycles, scores, writes JSON.
"""
import json, math, os, time
from pathlib import Path
import numpy as np, pandas as pd, torch
import clickhouse_connect
from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "forecasts"
MODEL_PATH = os.path.expanduser("~/.cache/timestral/Timestral-209M")
QS = [0.1, 0.25, 0.5, 0.75, 0.9]
ORIGINS = pd.date_range("2026-06-10", "2026-07-24", freq="D", tz="UTC")
HEAT = (pd.Timestamp("2026-06-18", tz="UTC"), pd.Timestamp("2026-06-27", tz="UTC"))
H6 = pd.Timedelta(hours=6)
# river
RH, RCTX = 168, 8192
AIR_SITE = "edf_st_laurent_des_eaux_b"
# flow
FH = 7
FSTART = pd.Timestamp("2022-01-01")
PSITES = ("edf_dampierre_en_burly", "edf_belleville")


# ---------------------------------------------------------------- data
def client():
    e = dotenv_values(ROOT / ".env")
    port = int(e["CLICKHOUSE_PORT"])
    return clickhouse_connect.get_client(host=e["CLICKHOUSE_HOST"], port=port, database=e["CLICKHOUSE_DATABASE"],
                                         username=e["CLICKHOUSE_TEAM_USER"], password=e["CLICKHOUSE_TEAM_PASSWORD"],
                                         secure=port in (8443, 9440))


def pull():
    c = client(); q = c.query_df
    river = q("""SELECT observed_at time, JSONExtract(payload,'resultat','Nullable(Float64)') v FROM source_records FINAL
                 WHERE source='hubeau_river_temperature' AND series_key='04051850'""")
    air = q(f"""SELECT observed_at time, issued_at issue, JSONExtract(payload,'temperature_2m','Nullable(Float64)') v
                FROM source_records FINAL WHERE source='open_meteo_archived' AND series_key='{AIR_SITE}'""")
    flow = q("""SELECT toDate(observed_at) d, JSONExtract(payload,'resultat_obs_elab','Nullable(Float64)') v FROM source_records FINAL
                WHERE source='hubeau_river_flow' AND series_key='K435001010'""")
    sites = "','".join(PSITES)
    arch = q(f"""SELECT series_key site, observed_at time, issued_at issue, JSONExtract(payload,'precipitation','Nullable(Float64)') pr
                 FROM source_records FINAL WHERE source='open_meteo_archived' AND series_key IN ('{sites}')""")
    prev = q(f"""SELECT series_key site, observed_at time, JSONExtract(payload,'precipitation','Nullable(Float64)') pr
                 FROM source_records FINAL WHERE source='open_meteo_previous_runs' AND series_key IN ('{sites}')""")
    return prep(river, air, flow, arch, prev)


def utc(s):
    s = pd.to_datetime(s)
    return s.dt.tz_localize("UTC") if s.dt.tz is None else s.dt.tz_convert("UTC")


def prep(river, air, flow, arch, prev):
    river = river.dropna().copy(); river["time"] = utc(river.time)
    air = air.dropna().copy(); air["time"] = utc(air.time); air["issue"] = utc(air.issue)   # null runs drop out -> previous run used
    flow = flow.copy(); flow["d"] = pd.to_datetime(flow.d)
    fl = flow.set_index("d").v.sort_index() / 1000.0                                          # L/s -> m3/s
    fl = fl.reindex(pd.date_range(fl.index.min(), fl.index.max(), freq="D"))
    arch = arch.dropna(subset=["pr"]).copy(); arch["time"] = pd.to_datetime(arch.time); arch["issue"] = pd.to_datetime(arch.issue)
    if arch.time.dt.tz is not None: arch["time"] = arch.time.dt.tz_convert("UTC").dt.tz_localize(None)
    if arch.issue.dt.tz is not None: arch["issue"] = arch.issue.dt.tz_convert("UTC").dt.tz_localize(None)
    prev = prev.copy(); prev["time"] = pd.to_datetime(prev.time)
    if prev.time.dt.tz is not None: prev["time"] = prev.time.dt.tz_convert("UTC").dt.tz_localize(None)
    return dict(river=river, air=air, fl=fl, arch=arch, prev=prev)


# ---------------------------------------------------------------- river inputs (from recheck.py, unchanged rules)
def hourly(s, a, b):
    s = s.groupby(level=0).mean()
    return s.reindex(pd.date_range(a, b, freq="h", inclusive="left")).to_numpy(np.float32)


def river_inputs(t0, river, air):
    start, hend = t0 - pd.Timedelta(hours=RCTX), t0 + pd.Timedelta(hours=RH)
    rv = river[river.time < t0].set_index("time").v                     # river strictly before t0
    y = hourly(rv, start, t0)
    avail = air[air.issue <= t0 - H6]                                     # only runs published by t0 - 6 h
    hist = avail[(avail.time >= avail.issue) & (avail.time < t0)].sort_values("issue").groupby("time").v.last()
    for r in sorted(avail.issue.unique(), reverse=True):                  # newest run covering the horizon
        rr = avail[(avail.issue == r) & (avail.time >= t0) & (avail.time < hend)].set_index("time").v
        if len(rr) >= RH: break
    k = hourly(pd.concat([hist, rr]), start, hend)
    return y, k, pd.Timestamp(r)


# ---------------------------------------------------------------- flow inputs (from testA.py, unchanged rules)
def flow_history(D, fl):
    return fl[(fl.index >= FSTART) & (fl.index < D)].to_numpy(np.float32)   # value of D-1 known at 00 UTC of D


def precip_cov(D, site, arch, prevd):
    hist = prevd[site][(prevd[site].index >= FSTART) & (prevd[site].index < D)]
    av = arch[(arch.site == site) & (arch.issue <= D - H6)]
    for r in sorted(av.issue.unique(), reverse=True):
        rr = av[(av.issue == r) & (av.time >= D) & (av.time < D + pd.Timedelta(days=FH))]
        if len(rr) >= 24 * FH: break
    fut = rr.set_index("time").pr.resample("D").sum()
    s = pd.concat([hist, fut]).reindex(pd.date_range(FSTART, D + pd.Timedelta(days=FH - 1), freq="D"))
    return s.to_numpy(np.float32), pd.Timestamp(r)


def prev_daily(prev):
    return {s: g.set_index("time").pr.resample("D").sum(min_count=20) for s, g in prev.groupby("site")}


def flow_inputs(Ds, fl, arch, prev):
    prevd = prev_daily(prev)
    hs = [flow_history(D, fl) for D in Ds]
    L = max(len(h) for h in hs)
    ys = np.stack([np.pad(h, (L - len(h), 0), constant_values=np.nan) for h in hs])
    ks, runs, pfc = [], [], []
    for D in Ds:
        cr = [precip_cov(D, s, arch, prevd) for s in PSITES]
        c = [x[0] for x in cr]; runs.append(cr[0][1])
        n = len(c[0]); ks.append(np.stack([np.pad(x, (L + FH - n, 0), constant_values=np.nan) for x in c]))
        pfc.append(np.nanmean(np.stack([x[-FH:] for x in c]), axis=0))   # mean of the two sites, for display
    return ys, np.stack(ks), runs, pfc


# ---------------------------------------------------------------- model
_M = None
def model():
    global _M
    if _M is None:
        from timestral import TimestralForecaster
        torch.set_num_threads(5); torch.manual_seed(0)
        _M = TimestralForecaster.from_pretrained(MODEL_PATH, device="cpu")
    return _M


def pick_quantiles(qarr, levels):
    """qarr (..., T, n_levels) -> dict of the 5 requested quantiles, taken at their exact model levels."""
    lv = [round(float(x), 4) for x in levels]
    return {q: qarr[..., lv.index(q)] for q in QS}


def _run_jobs(jobs, m):
    """jobs: list of (y, H, k, chunk). Returns list of (quantiles, levels, ms per cycle)."""
    res = []
    with torch.no_grad():
        for y, H, k, chunk in jobs:
            B = y.shape[0]; chunk = chunk or B; outs = []; t = time.perf_counter()
            for i in range(0, B, chunk):
                kw = {} if k is None else {"known_covariates": k[i:i + chunk]}
                o = m.forecast(y[i:i + chunk], prediction_length=H, **kw)
                outs.append(o.quantiles[:, 0].detach().cpu().numpy()); levels = o.quantile_levels
            res.append((np.concatenate(outs), np.asarray(levels), (time.perf_counter() - t) * 1000.0 / B))
    return res


# Remote inference (used when this Mac is overloaded): inputs are built here, only the model call runs on INFER_HOST.
INFER_HOST = None
REMOTE_PY = "~/Projects/heatwave-advisor/.venv/bin/python"
REMOTE_RUNNER = """
import sys, time, numpy as np, torch
torch.set_num_threads(6); torch.manual_seed(0)
from timestral import TimestralForecaster
m = TimestralForecaster.from_pretrained("mistralai/Timestral-209M", device="cpu")
d = np.load(sys.argv[1]); out = {}
with torch.no_grad():
    for j in range(int(d["n"])):
        y, H, chunk = d[f"y{j}"], int(d[f"H{j}"]), int(d[f"chunk{j}"]); k = d[f"k{j}"] if f"k{j}" in d else None
        B = y.shape[0]; outs = []; t = time.perf_counter()
        for i in range(0, B, chunk):
            kw = {} if k is None else {"known_covariates": k[i:i + chunk]}
            o = m.forecast(y[i:i + chunk], prediction_length=H, **kw)
            outs.append(o.quantiles[:, 0].detach().cpu().numpy()); lv = o.quantile_levels
        out[f"q{j}"] = np.concatenate(outs); out[f"lv{j}"] = np.asarray(lv); out[f"ms{j}"] = (time.perf_counter() - t) * 1000.0 / B
        print("job", j, "done", flush=True)
np.savez(sys.argv[2], **out)
"""


def forecast_many(jobs):
    if INFER_HOST is None:
        return _run_jobs(jobs, model())
    import subprocess, tempfile, uuid
    tag = uuid.uuid4().hex[:8]; tmp = Path(tempfile.mkdtemp())
    arrs = {"n": len(jobs)}
    for j, (y, H, k, chunk) in enumerate(jobs):
        arrs[f"y{j}"] = y; arrs[f"H{j}"] = H; arrs[f"chunk{j}"] = chunk or y.shape[0]
        if k is not None: arrs[f"k{j}"] = k
    np.savez(tmp / "in.npz", **arrs); (tmp / "runner.py").write_text(REMOTE_RUNNER)
    rin, rrun, rout = f"/tmp/tf_{tag}_in.npz", f"/tmp/tf_{tag}_runner.py", f"/tmp/tf_{tag}_out.npz"
    subprocess.run(["scp", "-q", str(tmp / "in.npz"), f"{INFER_HOST}:{rin}"], check=True)
    subprocess.run(["scp", "-q", str(tmp / "runner.py"), f"{INFER_HOST}:{rrun}"], check=True)
    subprocess.run(["ssh", INFER_HOST, f"{REMOTE_PY} {rrun} {rin} {rout}"], check=True)
    subprocess.run(["scp", "-q", f"{INFER_HOST}:{rout}", str(tmp / "out.npz")], check=True)
    subprocess.run(["ssh", INFER_HOST, f"rm -f {rin} {rrun} {rout}"], check=False)
    d = np.load(tmp / "out.npz")
    return [(d[f"q{j}"], d[f"lv{j}"], float(d[f"ms{j}"])) for j in range(len(jobs))]


def forecast(y, H, k=None, chunk=None):
    """y (B, 1, T); k (B, C, T+H). Returns (B, H, n_levels) quantiles, the levels, and mean ms per cycle."""
    return forecast_many([(y, H, k, chunk)])[0]


# ---------------------------------------------------------------- scoring / output
def r3(a):
    return [None if (x is None or not np.isfinite(x)) else round(float(x), 3) for x in np.asarray(a, dtype=float)]


def blocks(x, step):
    x = np.asarray(x, dtype=float)
    return np.array([np.nanmean(x[step * i:step * (i + 1)]) if np.isfinite(x[step * i:step * (i + 1)]).any() else np.nan
                     for i in range(7)])


def score(cycles, step):
    def agg(sel):
        e, b, cov = [[] for _ in range(7)], [[] for _ in range(7)], [[] for _ in range(7)]
        for c in sel:
            a = np.array([np.nan if v is None else v for v in c["actual"]], float)
            q50, base = np.array(c["q50"], float), np.array(c["baseline"], float)
            q10, q90 = np.array(c["q10"], float), np.array(c["q90"], float)
            ab, fb, bb = blocks(a, step), blocks(q50, step), blocks(base, step)
            for d in range(7):
                if np.isfinite(ab[d]):
                    e[d].append(abs(fb[d] - ab[d]))
                    if np.isfinite(bb[d]): b[d].append(abs(bb[d] - ab[d]))
                sl = slice(step * d, step * (d + 1)); ok = np.isfinite(a[sl])
                if ok.any(): cov[d].extend(((a[sl][ok] >= q10[sl][ok]) & (a[sl][ok] <= q90[sl][ok])).tolist())
        f = lambda L: {str(d + 1): (round(float(np.mean(L[d])), 3) if L[d] else None) for d in range(7)}
        return f(e), f(b), f(cov)
    mae, bmae, cov = agg(cycles)
    heat = [c for c in cycles if HEAT[0] <= pd.Timestamp(c["origin_utc"]) <= HEAT[1]]
    hm, hb, _ = agg(heat)
    return {"n_cycles": len(cycles), "mae_by_day": mae, "baseline_mae_by_day": bmae, "coverage_q10_q90_by_day": cov,
            "heat_window_18_27_june": {"mae_by_day": hm, "baseline_mae_by_day": hb}}


def iso(t):
    return pd.Timestamp(t).tz_localize("UTC").strftime("%Y-%m-%dT%H:%M:%SZ") if pd.Timestamp(t).tz is None \
        else pd.Timestamp(t).tz_convert("UTC").strftime("%Y-%m-%dT%H:%M:%SZ")


def cycle_dict(origin, qd, i, actual, baseline, cov_key, cov_vals, run, ms):
    d = {"origin_utc": iso(origin), "target_start_utc": iso(origin)}
    for q, name in zip(QS, ["q10", "q25", "q50", "q75", "q90"]): d[name] = r3(qd[q][i])
    d["actual"] = r3(actual); d["baseline"] = r3(baseline); d[cov_key] = r3(cov_vals)
    d["weather_run_used_utc"] = iso(run); d["latency_ms"] = round(ms, 1)
    return d


def run_river(D):
    river, air = D["river"], D["air"]
    ins = [river_inputs(t0, river, air) for t0 in ORIGINS]
    y = np.stack([x[0] for x in ins])[:, None, :]; k = np.stack([x[1] for x in ins])[:, None, :]
    qa, lv, ms = forecast(y, RH, k, chunk=5)   # small chunks: 8192-step context is memory heavy
    qd = pick_quantiles(qa, lv)
    rv_all = river.set_index("time").v
    cycles = []
    for i, t0 in enumerate(ORIGINS):
        obs = hourly(rv_all, t0, t0 + pd.Timedelta(hours=RH))
        pers = np.full(RH, np.nanmean(y[i, 0, -24:]))
        cycles.append(cycle_dict(t0, qd, i, obs, pers, "input_air_temp_fc_c", k[i, 0, -RH:], ins[i][2], ms))
    meta = {"target": "river_temp_c", "unit": "degC", "series_key": "04051850", "plant_key": "saint_laurent",
            "model": "Timestral-209M", "step": "1h", "horizon_steps": RH, "context_steps": RCTX, "quantiles": QS,
            "issue_hour_utc": 0,
            "inputs": ["ECMWF 2 m air temperature forecast at Saint-Laurent-des-Eaux (ClickHouse source open_meteo_archived, "
                       "series_key edf_st_laurent_des_eaux_b, field temperature_2m), hourly over the 168 h horizon; its history "
                       "is stitched from earlier runs"],
            "causality": "River readings strictly before the issue time t0 (context up to 8192 h). Air temperature only from "
                         "forecast runs with issued_at <= t0 minus 6 h, newest such run covering the horizon (null runs such as "
                         "2026-06-23 00Z are skipped in favour of the previous run); covariate history stitched from earlier runs.",
            "baseline": "persistence: mean of the last 24 h (river)"}
    return meta, cycles


def run_flow(D):
    fl = D["fl"]
    Ds = [o.tz_localize(None) for o in ORIGINS]
    ys, ks, runs, pfc = flow_inputs(Ds, fl, D["arch"], D["prev"])
    qa, lv, ms = forecast(ys[:, None, :], FH, ks)
    qd = pick_quantiles(qa, lv)
    cycles = []
    for i, d0 in enumerate(Ds):
        obs = fl.reindex(pd.date_range(d0, d0 + pd.Timedelta(days=FH - 1))).to_numpy()
        cycles.append(cycle_dict(ORIGINS[i], qd, i, obs, np.full(FH, ys[i, -1]), "input_precip_fc_mm", pfc[i], runs[i], ms))
    meta = {"target": "flow_m3s", "unit": "m3/s", "series_key": "K435001010", "plant_key": "saint_laurent",
            "model": "Timestral-209M", "step": "1d", "horizon_steps": FH, "context_steps": int(ys.shape[1]), "quantiles": QS,
            "issue_hour_utc": 0,
            "inputs": ["Daily precipitation sums (mm) from the ECMWF forecast at Dampierre-en-Burly (ClickHouse source "
                       "open_meteo_archived, series_key edf_dampierre_en_burly, field precipitation)",
                       "Same at Belleville (series_key edf_belleville)",
                       "Precipitation history before the issue day from open_meteo_previous_runs at the same two sites",
                       "input_precip_fc_mm in each cycle is the mean of the two sites"],
            "causality": "Flow history from 2022-01-01 up to the day before the issue day (the daily value of D-1 is assumed "
                         "known at 00 UTC of D). Precipitation forecast only from runs with issued_at <= t0 minus 6 h, newest "
                         "such run covering the 7-day horizon; precipitation history only before t0.",
            "baseline": "persistence: last daily value (flow)"}
    return meta, cycles


def write(meta, cycles, step, name):
    meta = dict(meta, generated_at=pd.Timestamp.now(tz="UTC").strftime("%Y-%m-%dT%H:%M:%SZ"), script="forecasts/make_river_flow.py")
    doc = {"meta": meta, "cycles": cycles, "metrics": score(cycles, step)}
    with open(OUT / name, "w") as f: json.dump(doc, f, allow_nan=False)
    return doc


def main():
    import argparse
    global INFER_HOST
    ap = argparse.ArgumentParser()
    ap.add_argument("--infer-host", default=None, help="ssh host to run the Timestral call on (inputs are built locally)")
    ap.add_argument("--only", choices=["river", "flow"], default=None)
    a = ap.parse_args(); INFER_HOST = a.infer_host
    OUT.mkdir(exist_ok=True)
    t = time.perf_counter(); D = pull(); print(f"pulled in {time.perf_counter() - t:.0f}s", flush=True)
    for fn, step, name, key in ((run_flow, 1, "flow_m3s.json", "flow"), (run_river, 24, "river_temp_c.json", "river")):
        if a.only and a.only != key: continue
        t = time.perf_counter(); meta, cycles = fn(D); doc = write(meta, cycles, step, name)
        m = doc["metrics"]
        print(name, f"{time.perf_counter() - t:.0f}s", "mae", m["mae_by_day"], "base", m["baseline_mae_by_day"],
              "cov", m["coverage_q10_q90_by_day"], flush=True)


if __name__ == "__main__":
    main()

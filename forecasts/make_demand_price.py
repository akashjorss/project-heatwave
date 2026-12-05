"""Timestral-209M forecast pack: French national demand (MW) and day-ahead price (EUR/MWh).

Run from the repo root:
    .venv/bin/python forecasts/make_demand_price.py
Optional: --remote macmini runs only the Timestral inference over ssh (data pull, scoring and writing stay local).
Pulls from ClickHouse (read-only team login from .env), forecasts 45 daily cycles
(00:00 UTC, 2026-06-10 to 2026-07-24), scores them, runs a causality perturbation
test on 2 origins, and writes forecasts/demand_mw.json and forecasts/price_eur_mwh.json.
"""
import json, math, os, time
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import clickhouse_connect
from dotenv import load_dotenv


ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "forecasts"
WEIGHTS = os.path.expanduser("~/.cache/timestral/Timestral-209M")
C, H = 4096, 48
QL = [0.1, 0.25, 0.5, 0.75, 0.9]
CITIES = ["paris", "lyon", "toulouse", "bordeaux", "orleans", "golfech"]
ORIGINS = list(pd.date_range("2026-06-10", "2026-07-24", freq="D", tz="UTC"))
HEAT = ("2026-06-22", "2026-06-27")  # local (Europe/Paris) target days, inclusive
PULL_FROM = "2025-09-01"


def client():
    load_dotenv(ROOT / ".env")
    e = os.environ
    return clickhouse_connect.get_client(
        host=e["CLICKHOUSE_HOST"], port=int(e.get("CLICKHOUSE_PORT", "8443")),
        database=e.get("CLICKHOUSE_DATABASE", "project_heatwave"),
        username=e["CLICKHOUSE_TEAM_USER"], password=e["CLICKHOUSE_TEAM_PASSWORD"],
        secure=e.get("CLICKHOUSE_SECURE", "true").lower() == "true", send_receive_timeout=600)


def hourly(df, col):
    s = df.set_index(pd.to_datetime(df["t"], utc=True))[col].astype(float).sort_index()
    return s.resample("1h").mean()


def pull():
    c = client()
    def q(sql): return c.query_df(sql)
    load = q(f"""SELECT observed_at t, argMax(JSONExtract(payload,'Load','Nullable(Float64)'),ingested_at) v
        FROM source_records FINAL WHERE source='energy_charts_public_power' AND series_key='FR'
        AND observed_at>='{PULL_FROM}' GROUP BY t""")
    price = q(f"""SELECT observed_at t, argMax(JSONExtract(payload,'price','Nullable(Float64)'),ingested_at) v
        FROM source_records FINAL WHERE source='energy_charts_price' AND series_key='FR'
        AND observed_at>='{PULL_FROM}' GROUP BY t""")
    rte = q(f"""SELECT observed_at t, argMax(JSONExtract(payload,'prevision_j1','Nullable(Float64)'),ingested_at) v
        FROM source_records FINAL WHERE source='eco2mix-national-cons-def' AND observed_at>='2026-05-01' GROUP BY t""")
    cities = ",".join(f"'{x}'" for x in CITIES)
    w = q(f"""SELECT series_key loc, observed_at t,
        argMax(JSONExtract(payload,'temperature_2m','Nullable(Float64)'),ingested_at) obs,
        argMax(JSONExtract(payload,'temperature_2m_previous_day1','Nullable(Float64)'),ingested_at) fc1
        FROM source_records FINAL WHERE source='open_meteo_previous_runs' AND series_key IN ({cities})
        AND observed_at>='{PULL_FROM}' GROUP BY loc,t""")
    found = sorted(w["loc"].unique())
    assert found == sorted(CITIES), f"weather locations found: {found}"
    w["t"] = pd.to_datetime(w["t"], utc=True)
    return {"load": hourly(load, "v"), "price": hourly(price, "v"), "rte": hourly(rte, "v"),
            "temp_obs": w.groupby("t")["obs"].mean().astype(float).resample("1h").mean(),
            "temp_fc1": w.groupby("t")["fc1"].mean().astype(float).resample("1h").mean()}


def win_before(s, end, n):  # n hourly values strictly before `end`
    idx = pd.date_range(end - pd.Timedelta(hours=n), periods=n, freq="h")
    assert idx[-1] < end
    return s.reindex(idx).to_numpy(np.float32)


def fwd(s, start, n): return s.reindex(pd.date_range(start, periods=n, freq="h")).to_numpy(np.float32)


def price_start(t0):  # first UTC hour of local day D+1 (Europe/Paris), D = date of t0
    d1 = (t0.tz_convert("Europe/Paris").normalize() + pd.Timedelta(days=1)).normalize()
    return pd.Timestamp(d1.date(), tz="Europe/Paris").tz_convert("UTC")


# ---------- model inputs (the only place series values enter the model) ----------
def demand_inputs(D, origins):
    X = np.stack([win_before(D["load"], t0, C) for t0 in origins])[:, None, :]
    K = []
    for t0 in origins:
        f1 = fwd(D["temp_fc1"], t0, 24)              # day-1 forecast issued before t0
        K.append(np.concatenate([win_before(D["temp_obs"], t0, C), f1, f1]))  # day 2 repeats day 1
    return X, np.stack(K)[:, None, :]


def price_inputs(D, origins):
    return np.stack([win_before(D["price"], price_start(t0), C) for t0 in origins])[:, None, :]


RUNNER = r"""
import sys, time, json, numpy as np, torch
torch.set_num_threads(int(sys.argv[3]))
from timestral import TimestralForecaster
m = TimestralForecaster.from_pretrained(sys.argv[4], device="cpu")
QL = [0.1, 0.25, 0.5, 0.75, 0.9]
lv = list(getattr(m, "quantile_levels", None) or
          (0.01, 0.05) + tuple(round(0.1 + 0.05 * i, 2) for i in range(17)) + (0.95, 0.99))
qi = [min(range(len(lv)), key=lambda i: abs(lv[i] - x)) for x in QL]
assert all(abs(lv[i] - x) < 1e-6 for i, x in zip(qi, QL)), lv
z = np.load(sys.argv[1]); names = json.loads(str(z["__names__"])); out = {}
for n in names:
    kw = {"known_covariates": z[n + "__K"]} if (n + "__K") in z.files else {}
    s = time.time()
    with torch.no_grad():
        q = m.forecast(z[n + "__X"], prediction_length=int(z["__H__"]), **kw).quantiles[:, 0].detach().cpu().numpy()
    out[n] = q[:, :, qi]; out[n + "__ms"] = np.array((time.time() - s) * 1000 / len(z[n + "__X"]))
    print(n, round(time.time() - s, 1), "s", flush=True)
np.savez(sys.argv[2], **out)
"""


def infer(jobs, remote=None):
    """jobs: {name: (X, K or None)}. Runs Timestral locally (4 threads, local weights) or on `remote` via ssh
    (6 threads, HF cache id). Returns {name: (quantiles [B,48,5], ms per series)}."""
    import subprocess, tempfile
    tmp = Path(tempfile.mkdtemp())
    arrs = {"__names__": np.array(json.dumps(list(jobs))), "__H__": np.array(H)}
    for n, (X, K) in jobs.items():
        arrs[n + "__X"] = X
        if K is not None: arrs[n + "__K"] = K
    np.savez(tmp / "in.npz", **arrs); (tmp / "runner.py").write_text(RUNNER)
    if remote is None:
        import sys
        subprocess.run([sys.executable, str(tmp / "runner.py"), str(tmp / "in.npz"), str(tmp / "out.npz"), "4", WEIGHTS], check=True)
    else:
        rd = "/tmp/hw_demand_price"
        subprocess.run(["ssh", remote, f"mkdir -p {rd}"], check=True)
        subprocess.run(["scp", "-q", str(tmp / "in.npz"), str(tmp / "runner.py"), f"{remote}:{rd}/"], check=True)
        subprocess.run(["ssh", remote, f"cd {rd} && ~/Projects/heatwave-advisor/.venv/bin/python runner.py in.npz out.npz 6 "
                        "mistralai/Timestral-209M"], check=True)
        subprocess.run(["scp", "-q", f"{remote}:{rd}/out.npz", str(tmp / "out.npz")], check=True)
    z = np.load(tmp / "out.npz")
    return {n: (z[n], float(z[n + "__ms"])) for n in jobs}


PERT_ORIGINS = [ORIGINS[3], ORIGINS[14]]


def perturb_jobs(D):
    """For each test origin, shift every target value at/after its cutoff (t0 for demand, start of local D+1 for
    price, whose context legitimately includes local day D) and every plain temperature at/after t0 by +5000.
    Plus a control that shifts history before t0, which must change the forecast."""
    jobs = {}
    for i, t0 in enumerate(PERT_ORIGINS):
        P = dict(D)
        P["load"] = D["load"].where(D["load"].index < t0, D["load"] + 5000.0)
        P["temp_obs"] = D["temp_obs"].where(D["temp_obs"].index < t0, D["temp_obs"] + 5000.0)
        P["price"] = D["price"].where(D["price"].index < price_start(t0), D["price"] + 5000.0)
        jobs[f"pd{i}_a"] = demand_inputs(D, [t0]); jobs[f"pd{i}_b"] = demand_inputs(P, [t0])
        jobs[f"pp{i}_a"] = (price_inputs(D, [t0]), None); jobs[f"pp{i}_b"] = (price_inputs(P, [t0]), None)
    Q = dict(D); Q["load"] = D["load"] + 5000.0
    jobs["ctl_b"] = demand_inputs(Q, [PERT_ORIGINS[0]])
    return jobs


def perturb_check(R):
    res = {"origins": [t.isoformat() for t in PERT_ORIGINS],
           "demand_identical": [bool(np.array_equal(R[f"pd{i}_a"][0], R[f"pd{i}_b"][0])) for i in range(2)],
           "price_identical": [bool(np.array_equal(R[f"pp{i}_a"][0], R[f"pp{i}_b"][0])) for i in range(2)],
           "control_changes": not np.array_equal(R["pd0_a"][0], R["ctl_b"][0])}
    assert all(res["demand_identical"]) and all(res["price_identical"]) and res["control_changes"], res
    return res


# ---------- scoring ----------
def nanmae(p, y):
    p, y = np.asarray(p, float), np.asarray(y, float); k = ~np.isnan(p) & ~np.isnan(y)
    return float(np.mean(np.abs(p[k] - y[k]))) if k.any() else None


def cov(lo, hi, y):
    lo, hi, y = (np.asarray(a, float) for a in (lo, hi, y)); k = ~np.isnan(y)
    return float(np.mean((y[k] >= lo[k]) & (y[k] <= hi[k]))) if k.any() else None


def metrics(cyc, demand, step_mask=None):
    def stack(key): return np.array([[np.nan if v is None else v for v in c[key]] for c in cyc], float)
    q10, q50, q90, y, b = (stack(k) for k in ("q10", "q50", "q90", "actual", "baseline"))
    M = np.ones_like(q50, bool) if step_mask is None else step_mask
    d1 = np.zeros(H, bool); d1[:24] = True
    def sel(a, cols): return a[M & cols[None, :]]
    def peak():
        e = []
        for i in range(len(cyc)):
            k = M[i] & d1 & ~np.isnan(y[i])
            if k.any(): e.append(abs(q50[i][k].max() - y[i][k].max()))
        return float(np.mean(e)) if e else None
    out = {"n_cycles": int(M.any(axis=1).sum()),
           "mae_day1": nanmae(sel(q50, d1), sel(y, d1)), "mae_day2": nanmae(sel(q50, ~d1), sel(y, ~d1)),
           "baseline_mae_day1": nanmae(sel(b, d1), sel(y, d1)), "baseline_mae_day2": nanmae(sel(b, ~d1), sel(y, ~d1))}
    if demand:
        r = stack("rte_day_ahead_mw"); h21 = np.zeros(H, bool); h21[:22] = True
        out["rte_mae_day1_hours_0_21"] = nanmae(sel(r, h21), sel(y, h21))
        out["model_mae_day1_hours_0_21"] = nanmae(sel(q50, h21), sel(y, h21))
    out["peak_abs_error_day1"] = peak()
    out["coverage_q10_q90_day1"] = cov(sel(q10, d1), sel(q90, d1), sel(y, d1))
    out["coverage_q10_q90_day2"] = cov(sel(q10, ~d1), sel(q90, ~d1), sel(y, ~d1))
    return {k: (round(v, 3) if isinstance(v, float) else v) for k, v in out.items()}


def heat_mask(cyc, by_origin):
    """Demand: cycles issued 22 to 27 June (all 48 steps), as in the tested score.py.
    Price: steps whose local (Europe/Paris) target day is 22 to 27 June, as in the tested scoreB.py."""
    lo, hi = pd.Timestamp(HEAT[0]).date(), pd.Timestamp(HEAT[1]).date()
    M = []
    for c in cyc:
        if by_origin:
            d = pd.Timestamp(c["origin_utc"]).date(); M.append([lo <= d <= hi] * H)
        else:
            t = pd.date_range(c["target_start_utc"], periods=H, freq="h").tz_convert("Europe/Paris").date
            M.append([lo <= d <= hi for d in t])
    return np.array(M, bool)


def arr(a, nd): return [None if (v is None or (isinstance(v, float) and math.isnan(v))) else round(float(v), nd) for v in a]


def main():
    t_start = time.time()
    D = pull()
    gen = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")

    # demand
    X, K = demand_inputs(D, ORIGINS)
    assert not np.isnan(X).any() and not np.isnan(K).any(), "NaN in demand inputs"
    Xp = price_inputs(D, ORIGINS)
    assert not np.isnan(Xp).any(), "NaN in price context"
    jobs = {"demand": (X, K), "price": (Xp, None), **perturb_jobs(D)}
    R = infer(jobs, REMOTE)
    pt = perturb_check(R)
    print("perturbation test passed:", pt)
    q, lat = R["demand"]
    dcyc = []
    for i, t0 in enumerate(ORIGINS):
        tt = pd.date_range(t0, periods=H, freq="h")
        rte = fwd(D["rte"], t0, H).astype(float)
        rte[22:] = np.nan  # local day D+1 forecast is published on day D, after t0
        dcyc.append({"origin_utc": t0.strftime("%Y-%m-%dT%H:%M:%SZ"), "target_start_utc": tt[0].strftime("%Y-%m-%dT%H:%M:%SZ"),
                     **{f"q{int(x*100)}": arr(q[i, :, j], 1) for j, x in enumerate(QL)},
                     "actual": arr(D["load"].reindex(tt).to_numpy(), 1),
                     "baseline": arr(D["load"].reindex(tt - pd.Timedelta(hours=168)).to_numpy(), 1),
                     "rte_day_ahead_mw": arr(rte, 1), "input_temp_fc_c": arr(K[i, 0, C:], 2),
                     "latency_ms": round(lat, 1)})
    dm = metrics(dcyc, True); dm["heat_window_22_27_june"] = metrics(dcyc, True, heat_mask(dcyc, True))

    # price
    qp, latp = R["price"]
    pcyc = []
    for i, t0 in enumerate(ORIGINS):
        tt = pd.date_range(price_start(t0), periods=H, freq="h")
        lag = np.where(np.arange(H) < 24, 24, 48)  # same local hour on local day D
        base = np.array([D["price"].get(t - pd.Timedelta(hours=int(l)), np.nan) for t, l in zip(tt, lag)], float)
        pcyc.append({"origin_utc": t0.strftime("%Y-%m-%dT%H:%M:%SZ"), "target_start_utc": tt[0].strftime("%Y-%m-%dT%H:%M:%SZ"),
                     **{f"q{int(x*100)}": arr(qp[i, :, j], 2) for j, x in enumerate(QL)},
                     "actual": arr(D["price"].reindex(tt).to_numpy(), 2), "baseline": arr(base, 2),
                     "latency_ms": round(latp, 1)})
    pm = metrics(pcyc, False); pm["heat_window_22_27_june"] = metrics(pcyc, False, heat_mask(pcyc, False))

    common = {"series_key": "FR", "model": "Timestral-209M", "step": "1h", "horizon_steps": H, "context_steps": C,
              "quantiles": QL, "issue_hour_utc": 0, "generated_at": gen, "script": "forecasts/make_demand_price.py"}
    demand = {"meta": {"target": "demand_mw", "unit": "MW", **common,
        "inputs": ["Mean 2 m temperature over paris, lyon, toulouse, bordeaux, orleans, golfech: day-1 forecast "
                   "(temperature_2m_previous_day1, source open_meteo_previous_runs) for hours t0 to t0+23, "
                   "repeated for hours t0+24 to t0+47"],
        "causality": "Context is Energy-Charts Load (energy_charts_public_power, FR) strictly before t0, with plain observed "
                     "temperature_2m as covariate history strictly before t0; future covariates are day-1 forecasts issued "
                     "before t0, and day 2 repeats day 1 because no forecast issued before t0 covers it.",
        "baseline": "Same hour one week earlier (actual Load at target time minus 168 h); rte_day_ahead_mw is RTE prevision_j1 "
                    "(eco2mix-national-cons-def), given only for hours of local day D (steps 0 to 21), published before t0."},
        "cycles": dcyc, "metrics": dm}
    price = {"meta": {"target": "price_eur_mwh", "unit": "EUR/MWh", **common,
        "inputs": ["None: univariate on the Energy-Charts day-ahead price (energy_charts_price, FR)"],
        "causality": "At t0 = 00:00 UTC of day D the day-ahead prices of local day D (Europe/Paris) are already published, so the "
                     "context runs to the end of local day D and the 48 steps are the hours of local days D+1 and D+2.",
        "baseline": "Same local hour on local day D (known at t0)."},
        "cycles": pcyc, "metrics": pm}
    for name, obj in [("demand_mw.json", demand), ("price_eur_mwh.json", price)]:
        (OUT / name).write_text(json.dumps(obj, allow_nan=False, indent=1))
    print(json.dumps({"demand": dm, "price": pm}, indent=1))
    print("runtime_s", round(time.time() - t_start, 1))


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--remote", default=None, help="ssh host to run inference on (e.g. macmini); default local CPU, 4 threads")
    REMOTE = ap.parse_args().remote
    main()

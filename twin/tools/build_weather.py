"""Precipitation for the flow chart: twin/data/weather.json.

precip_mm: hourly, mean of three points on the Loire upstream of and at Saint-Laurent (Open-Meteo previous runs,
close to observations). cycles[].precip_fc: for each daily decision cycle (06:00 UTC), the forecast as published:
latest ECMWF run issued at least 6 h before the cycle (Open-Meteo single runs archive). Read-only queries.
"""
import json, sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

R = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(R / "scripts"))
from dotenv import load_dotenv
load_dotenv(R / ".env")
from ingest import clickhouse_client

KEYS = ("edf_st_laurent_des_eaux_b", "edf_dampierre_en_burly", "edf_belleville")
T0 = datetime(2026, 6, 14, tzinfo=timezone.utc)
N = 528
inl = ",".join(f"'{k}'" for k in KEYS)
with clickhouse_client() as c:
    obs = c.query(f"""SELECT observed_at, avg(JSONExtract(payload,'precipitation','Nullable(Float64)')), count()
        FROM source_records FINAL WHERE source='open_meteo_previous_runs' AND series_key IN ({inl})
        AND observed_at >= '2026-06-14 00:00:00' AND observed_at < '2026-07-06 00:00:00' GROUP BY observed_at ORDER BY observed_at""").result_rows
    fc = c.query(f"""SELECT issued_at, observed_at, avg(JSONExtract(payload,'precipitation','Nullable(Float64)'))
        FROM source_records FINAL WHERE source='open_meteo_archived' AND series_key IN ({inl})
        AND issued_at >= '2026-06-11 00:00:00' AND issued_at < '2026-07-06 00:00:00'
        AND observed_at >= '2026-06-14 00:00:00' AND observed_at < '2026-07-09 00:00:00' GROUP BY issued_at, observed_at ORDER BY issued_at, observed_at""").result_rows
idx = lambda d: int((d.replace(tzinfo=timezone.utc) - T0).total_seconds() // 3600)
precip = [None] * N
for t, v, n in obs:
    i = idx(t)
    if 0 <= i < N and v is not None: precip[i] = round(v, 2)
runs = {}
for iss, t, v in fc:
    if v is not None: runs.setdefault(iss.replace(tzinfo=timezone.utc), {})[idx(t)] = round(v, 2)
cycles = []
for d in range(22):
    as_of = T0 + timedelta(days=d, hours=6); ti = 6 + 24 * d
    ok = [r for r in runs if r <= as_of - timedelta(hours=6) and any(ti < k <= ti + 72 for k in runs[r])]
    if not ok: continue
    run = max(ok)
    ks = sorted(k for k in runs[run] if ti < k <= ti + 72)
    cycles.append({"as_of_utc": as_of.strftime("%Y-%m-%dT%H:%M:%SZ"), "t_idx": ti, "run_issued_utc": run.strftime("%Y-%m-%dT%H:%MZ"), "precip_fc": {"t_idx": ks, "mm": [runs[run][k] for k in ks]}})
out = {"meta": {"points": list(KEYS), "precip_mm": "hourly mean of the three points, Open-Meteo previous runs (GFS), close to observations, mm per hour",
                "precip_fc": "ECMWF run issued at least 6 h before the cycle, Open-Meteo single runs archive, mm per hour, same three points"},
       "precip_mm": precip, "cycles": cycles}
json.dump(out, open(R / "twin/data/weather.json", "w"), separators=(",", ":"))
print("hours with precip", sum(v is not None for v in precip), "total mm", round(sum(v or 0 for v in precip), 1), "| cycles", len(cycles), "| runs", len(runs),
      "| wet hours", sum(1 for v in precip if v and v > 0.1), "| example cycle", cycles[10]["as_of_utc"], cycles[10]["run_issued_utc"], len(cycles[10]["precip_fc"]["mm"]), round(sum(cycles[10]["precip_fc"]["mm"]), 1))

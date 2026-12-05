"""Rebuild flow/data/series.pkl and flow/data/remit.pkl from ClickHouse (read-only team login).

    .venv/bin/python flow/load_data.py

series.pkl: hourly river temperature (04051850), daily flow (K435001010), hourly consolidated demand,
hourly day-ahead price, and hourly national load since 2022 (Energy-Charts, for the holiday tool).
remit.pkl: every version of the nuclear outage notices that touch 10 June to 31 July 2026, plus the fleet list.
"""
import json
import pickle
from pathlib import Path

import clickhouse_connect
import pandas as pd
from dotenv import dotenv_values

HERE = Path(__file__).resolve().parent
e = dotenv_values(HERE.parent / ".env")
c = clickhouse_connect.get_client(host=e["CLICKHOUSE_HOST"], port=int(e["CLICKHOUSE_PORT"]), database=e["CLICKHOUSE_DATABASE"],
                                  username=e["CLICKHOUSE_TEAM_USER"], password=e["CLICKHOUSE_TEAM_PASSWORD"], secure=True,
                                  send_receive_timeout=600)
q = lambda s: c.query(s).result_rows  # noqa: E731
END = "2026-07-27"


def hourly(rows):
    return pd.Series([v for _, v in rows], index=pd.to_datetime([o for o, _ in rows], utc=True), dtype=float).sort_index().resample("1h").mean()


out = {}
out["rt"] = hourly(q(f"SELECT observed_at, JSONExtract(payload,'resultat','Nullable(Float64)') FROM source_records FINAL "
                     f"WHERE source='hubeau_river_temperature' AND series_key='04051850' AND observed_at<'{END}'"))
d = {}
for (p,) in q(f"SELECT payload FROM source_records FINAL WHERE source='hubeau_river_flow' AND series_key='K435001010' AND observed_at<'{END}'"):
    j = json.loads(p)
    if j.get("resultat_obs_elab") is not None:
        d[j["date_obs_elab"]] = j["resultat_obs_elab"] / 1000
out["flow"] = pd.Series(d).rename(index=lambda x: pd.Timestamp(x[:10], tz="UTC")).sort_index().asfreq("1D")
out["dem"] = hourly(q(f"SELECT observed_at, JSONExtract(payload,'consommation','Nullable(Float64)') FROM source_records FINAL "
                      f"WHERE source='eco2mix-national-cons-def' AND observed_at<'{END}'"))
out["price"] = hourly(q(f"SELECT observed_at, JSONExtract(payload,'price','Nullable(Float64)') FROM source_records FINAL "
                        f"WHERE source='energy_charts_price' AND observed_at>='2026-05-01' AND observed_at<'{END}'"))
out["load"] = hourly(q(f"SELECT observed_at, JSONExtract(payload,'Load','Nullable(Float64)') FROM source_records FINAL "
                       f"WHERE source='energy_charts_public_power' AND series_key='FR' AND observed_at<'{END}'"))
for k, v in out.items():
    print(k, v.index.min(), v.index.max(), len(v), int(v.notna().sum()))
pickle.dump(out, open(HERE / "data" / "series.pkl", "wb"))

rows = q("""SELECT payload FROM source_records FINAL WHERE source IN ('edf_remit_history','edf_remit_live')
  AND JSONExtractString(payload,'filiere')='Nucléaire' AND JSONExtractString(payload,'identifiant') IN (
  SELECT JSONExtractString(payload,'identifiant') FROM source_records FINAL WHERE source IN ('edf_remit_history','edf_remit_live')
  AND JSONExtractString(payload,'filiere')='Nucléaire' AND JSONExtractString(payload,'type') IN ('Planifiée','Fortuite')
  AND parseDateTime64BestEffortOrNull(JSONExtractString(payload,'date_de_fin'),3,'UTC') > '2026-06-10 00:00:00'
  AND parseDateTime64BestEffortOrNull(JSONExtractString(payload,'date_de_debut'),3,'UTC') < '2026-07-31 00:00:00'
  AND parseDateTime64BestEffortOrNull(JSONExtractString(payload,'date_de_publication'),3,'UTC') < '2026-07-27 00:00:00')""")
fleet = [json.loads(p) for (p,) in q("SELECT payload FROM source_records FINAL WHERE source='edf_nuclear_fleet'")]
recs = {}
for (p,) in rows:
    j = json.loads(p)
    recs.setdefault((j["identifiant"], j["numero_de_version"]), j)
print("notices", len(recs), "fleet", len(fleet))
pickle.dump({"notices": list(recs.values()), "fleet": fleet}, open(HERE / "data" / "remit.pkl", "wb"))

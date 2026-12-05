"""Pull hourly national nuclear output and net exchanges (eco2mix consolidated) for the tension rule."""
import pickle
from pathlib import Path
import pandas as pd, clickhouse_connect
from dotenv import dotenv_values
HERE = Path(__file__).resolve().parent
e = dotenv_values(HERE.parent / ".env")
c = clickhouse_connect.get_client(host=e["CLICKHOUSE_HOST"], port=int(e["CLICKHOUSE_PORT"]), database=e["CLICKHOUSE_DATABASE"],
                                  username=e["CLICKHOUSE_TEAM_USER"], password=e["CLICKHOUSE_TEAM_PASSWORD"], secure=True)
df = c.query_df("""SELECT toStartOfHour(observed_at) t,
       avg(JSONExtract(payload,'nucleaire','Nullable(Float64)')) nuclear_mw,
       avg(JSONExtract(payload,'consommation','Nullable(Float64)')) demand_mw,
       avg(JSONExtract(payload,'ech_physiques','Nullable(Float64)')) exchange_mw
FROM source_records FINAL WHERE source='eco2mix-national-cons-def'
  AND observed_at >= '2026-05-25' AND observed_at < '2026-07-10' GROUP BY t ORDER BY t""")
df["t"] = pd.to_datetime(df.t, utc=True); df = df.set_index("t")
print(df.describe().round(0).to_string()); print(df.loc["2026-06-24 10:00":"2026-06-24 12:00"])
pickle.dump(df, open(HERE / "data" / "grid.pkl", "wb"))

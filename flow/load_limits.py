"""Pull EDF's published thermal discharge rules per plant (edf_thermal_limits) into data/limits.json."""
import json
from pathlib import Path
import clickhouse_connect
from dotenv import dotenv_values
HERE = Path(__file__).resolve().parent
e = dotenv_values(HERE.parent / ".env")
c = clickhouse_connect.get_client(host=e["CLICKHOUSE_HOST"], port=int(e["CLICKHOUSE_PORT"]), database=e["CLICKHOUSE_DATABASE"],
                                  username=e["CLICKHOUSE_TEAM_USER"], password=e["CLICKHOUSE_TEAM_PASSWORD"], secure=True)
rows = c.query("SELECT payload FROM source_records FINAL WHERE source='edf_thermal_limits'").result_rows
KEYS = {"periode_de_lannee": "period", "debut_de_periode": "from", "fin_de_periode": "to", "fleuve_riviere": "water_body",
        "t_aval_c_temperature_du_fleuve_mesuree_a_la_station_aval": "downstream_temp_c",
        "difference_de_temperature_autorisee_c_echauffement_journalier_du_fleuve_autorise": "heating_c",
        "q_fleuve_m3s_debit_moyen_journalier_mesure_du_fleuve": "when_flow_m3s",
        "t_amont_c_temperature_du_fleuve_mesuree_a_la_station_amont": "when_upstream_temp_c",
        "t_rejet_c_temperature_du_rejet_mesuree": "discharge_temp_c", "conditions_particulieres": "special_conditions"}
MATCH = {"belleville": "BELLEVILLE", "blayais": "BLAYAIS", "bugey": "BUGEY", "cattenom": "CATTENOM", "chinon": "CHINON", "chooz": "CHOOZ",
         "civaux": "CIVAUX", "cruas": "CRUAS", "dampierre": "DAMPIERRE", "flamanville": "FLAMANVILLE", "golfech": "GOLFECH",
         "gravelines": "GRAVELINES", "nogent": "NOGENT", "paluel": "PALUEL", "penly": "PENLY", "st_alban": "ALBAN",
         "saint_laurent": "LAURENT", "tricastin": "TRICASTIN"}
out = {k: [] for k in MATCH}
for (p,) in rows:
    d = json.loads(p)
    for pk, pat in MATCH.items():
        if pat in d.get("centrale", "").upper():
            out[pk].append({v: d[k] for k, v in KEYS.items() if d.get(k) not in (None, "")})
json.dump(out, open(HERE / "data" / "limits.json", "w"), ensure_ascii=False, indent=1)
print({k: len(v) for k, v in out.items()}); print(json.dumps(out["golfech"], ensure_ascii=False)); print(json.dumps(out["nogent"], ensure_ascii=False)[:400])

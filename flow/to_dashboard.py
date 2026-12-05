"""Reshape the flow's raw output into the shapes the dashboard renders. No model call, no new numbers.

    .venv/bin/python flow/to_dashboard.py [raw.json] [out.json]

Changes, per cycle:
  - tension: level in lower case (low, medium, high) plus `indicators` [{label, value, unit}]
  - prescription.derogation_requests: adds recoverable_mw (most MW returned within 72 h), recoverable_mw_at_demand_peak
    and hours, status in lower case
  - prescription.plant_actions: a plant with a request gets action REQUEST_ASN_DEROGATION
  - branches: keyed by request_id, each with if_approved / if_rejected {headline, plant_actions, plant_report}
  - approval_summary: effect if every request is approved
"""
import copy
import json
import sys
from pathlib import Path

import pandas as pd

HERE = Path(__file__).resolve().parent
LEVEL = {"LOW": "low", "ELEVATED": "medium", "HIGH": "high"}


def hours_in_horizon(asof, start, until):
    a = pd.Timestamp(asof)
    s = max(pd.Timestamp(start), a)
    e = a + pd.Timedelta(hours=72) if until == "beyond 72 h" else pd.Timestamp(until)
    return max(0, int((e - s) / pd.Timedelta(hours=1)))


def reshape(x):
    x = copy.deepcopy(x)
    t = x["tension"]
    if "level_code" not in t:
        t["level_code"] = t["level"]
        t["level"] = LEVEL[t["level_code"]]
        t["indicators"] = [
            {"label": "Forecast peak demand (q90)", "value": t["peak_demand_q90_mw"], "unit": "MW"},
            {"label": "Published day-ahead peak price", "value": t["published_day_ahead_peak_eur_mwh"], "unit": "EUR/MWh"},
            {"label": "Nuclear offline for environmental reasons at the demand peak", "value": t["environmental_offline_at_peak_mw"], "unit": "MW"},
            {"label": "Nuclear offline at the demand peak, all causes", "value": t["nuclear_offline_at_peak_mw"], "unit": "MW"},
        ]
    pr = x["prescription"]
    reqs = pr.get("derogation_requests") or []
    old = x.get("branches") or {}
    if "if_approved" not in old and "if_rejected" not in old:
        return x  # already reshaped
    revised = {p["plant_key"]: p for p in ((old.get("if_approved") or {}).get("plant_reports") or [])}
    actions = {a["plant_key"]: a for a in pr["plant_actions"]}
    reports = {p["plant_key"]: p for p in x["plant_reports"]}
    branches = {}
    for q in reqs:
        pk = q["plant_key"]
        q["recoverable_mw"] = q["max_returns_mw_72h"]           # MW the derogation returns while it applies (72 h horizon)
        q["recoverable_mw_at_demand_peak"] = q["returns_mw_at_demand_peak"]
        q["hours"] = hours_in_horizon(x["as_of_utc"], q["from_utc"], q["until_utc"])
        q["status"] = "pending_human_approval"
        base = actions.get(pk, {})
        rep = reports.get(pk, {})
        if base:
            base["action"] = "REQUEST_ASN_DEROGATION"
            base["asn_derogation_prep"] = True
        after_mw = min(rep.get("installed_mw", 0), rep.get("min_available_mw_72h", 0) + q["max_returns_mw_72h"])
        rev = revised.get(pk)
        approved_action = {"plant_key": pk, "action": "OPERATE_UNDER_ASN_DEROGATION",
                           "recommended_power_pct": round(100 * after_mw / rep["installed_mw"]) if rep.get("installed_mw") else None,
                           "min_available_mw_72h": after_mw, "median_alternative_pct": None,
                           "lead_hours": base.get("lead_hours", 0), "asn_derogation_prep": False,
                           "rationale": rev["summary"] if rev else None}
        rejected_action = dict(base, action="FOLLOW_PUBLISHED_ENVIRONMENTAL_REDUCTION", asn_derogation_prep=False)
        units = ", ".join(q["units"])
        branches[q["request_id"]] = {
            "if_approved": {"headline": f"Derogation approved for {q['plant_name']}: {units} returns up to {q['recoverable_mw']} MW within 72 h "
                                        f"({q['recoverable_mw_at_demand_peak']} MW at the forecast demand peak).",
                            "plant_actions": [approved_action], "plant_report": rev},
            "if_rejected": {"headline": f"Request rejected: {q['plant_name']} keeps the published environmental reduction on {units} "
                                        f"({q['max_returns_mw_72h']} MW offline).",
                            "plant_actions": [rejected_action], "plant_report": rep or None},
        }
    x["branches"] = branches
    appr = old.get("if_approved")
    x["approval_summary"] = ({"if_all_approved": dict({k: appr[k] for k in ("returns_mw_at_demand_peak", "environmental_offline_at_peak_mw_before",
                                                                            "environmental_offline_at_peak_mw_after")},
                                                      max_returns_mw_72h=sum(q["max_returns_mw_72h"] for q in reqs))} if appr else None)
    return x


def main():
    raw = Path(sys.argv[1]) if len(sys.argv) > 1 else HERE / "out" / "advisories_raw.json"
    out = Path(sys.argv[2]) if len(sys.argv) > 2 else HERE / "out" / "advisories.json"
    d = json.load(open(raw))
    d["cycles"] = [reshape(c) for c in d["cycles"]]
    d["meta"]["dashboard_shape"] = "flow/to_dashboard.py applied: tension.level in lower case with indicators, branches keyed by request_id"
    s = json.dumps(d, ensure_ascii=False, separators=(",", ":"))
    open(out, "w").write(s)
    n_req = sum(len(c["prescription"].get("derogation_requests") or []) for c in d["cycles"])
    print(f"wrote {out} | cycles {len(d['cycles'])} | derogation requests {n_req} | em/en dashes {s.count(chr(8212))}/{s.count(chr(8211))} | {len(s)//1024} kB")


if __name__ == "__main__":
    main()

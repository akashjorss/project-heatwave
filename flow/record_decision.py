"""Record the operator's decision on a derogation request.

Writes the decision on the cycle's Langfuse trace as the categorical score `hitl_decision`, and appends
one line to flow/out/decisions.jsonl. The dashboard (or a person) calls it once per request:

    .venv/bin/python flow/record_decision.py --request-id asn_20260624_golfech --decision approved --note "evening peak"
"""
import argparse
import json
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv

HERE = Path(__file__).resolve().parent
load_dotenv(HERE.parent / ".env")

from langfuse import Langfuse  # noqa: E402


def find(doc, request_id):
    for c in doc["cycles"]:
        for q in c["prescription"].get("derogation_requests") or []:
            if q["request_id"] == request_id:
                return c, q
    return None, None


def record(request_id, decision, note="", operator="operator", file=None, trace_id=None):
    import sys

    root = HERE.parent
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    from heatwave.state import StateStore

    advisories_path = Path(file) if file else (
        HERE / "out" / "advisories_raw.json"
        if (HERE / "out" / "advisories_raw.json").exists()
        else root / "twin" / "data" / "advisories.json"
    )
    c, q = (None, None)
    if advisories_path.exists():
        c, q = find(json.load(open(advisories_path)), request_id)
    store = StateStore(root / ".state" / "heatwave.db")
    if c is None and not trace_id:
        # Also search live runs saved in SQLite StateStore!
        for live_c in store.get_latest_live_cycles().values():
            for lq in (live_c.get("prescription") or {}).get("derogation_requests") or []:
                if lq.get("request_id") == request_id:
                    c, q = live_c, lq
                    break
            if c is not None:
                break
    if c is None and not trace_id:
        raise SystemExit(f"request {request_id} not found")
    tid = trace_id or ((c or {}).get("trace") or {}).get("langfuse_trace_id")
    lf_ok, lf_err = False, None
    if tid:
        try:
            lf = Langfuse()
            lf.create_score(
                trace_id=tid,
                name="hitl_decision",
                value=decision,
                data_type="CATEGORICAL",
                comment=f"{request_id}: {decision} by {operator}" + (f". {note}" if note else ""),
                metadata={"request_id": request_id, "plant_key": q["plant_key"] if q else None, "operator": operator},
            )
            lf.flush()
            lf_ok = True
        except Exception as exc:
            lf_err = str(exc)[:200]
    line = store.record_decision(
        request_id=request_id,
        decision=decision,
        operator=operator,
        note=note,
        as_of_utc=c["as_of_utc"] if c else None,
        plant_key=q["plant_key"] if q else None,
        plant_name=q.get("plant_name") if q else None,
        units=q.get("units") if q else None,
        from_utc=q.get("from_utc") if q else None,
        until_utc=q.get("until_utc") if q else None,
        recoverable_mw_peak=(q.get("recoverable_mw_at_demand_peak") or q.get("returns_mw_at_demand_peak")) if q else None,
        max_recoverable_mw_72h=(q.get("recoverable_mw") or q.get("max_returns_mw_72h")) if q else None,
        langfuse_trace_id=tid,
        langfuse_synced=lf_ok,
        langfuse_error=lf_err,
    )
    return line


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--request-id", required=True)
    ap.add_argument("--decision", required=True, choices=["approved", "rejected", "revoked"])
    ap.add_argument("--note", default="")
    ap.add_argument("--operator", default="operator")
    ap.add_argument("--file", default=None)
    ap.add_argument("--trace-id", default=None, help="write on this trace instead of the one found in the file (for tests)")
    a = ap.parse_args()
    print(json.dumps(record(a.request_id, a.decision, a.note, a.operator, a.file, a.trace_id)))

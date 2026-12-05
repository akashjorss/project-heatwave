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
    doc = json.load(open(file or HERE / "out" / "advisories_raw.json"))
    c, q = find(doc, request_id)
    if c is None and not trace_id:
        raise SystemExit(f"request {request_id} not found")
    tid = trace_id or c["trace"]["langfuse_trace_id"]
    lf = Langfuse()
    lf.create_score(trace_id=tid, name="hitl_decision", value=decision, data_type="CATEGORICAL",
                    comment=f"{request_id}: {decision} by {operator}" + (f". {note}" if note else ""),
                    metadata={"request_id": request_id, "plant_key": q["plant_key"] if q else None, "operator": operator})
    lf.flush()
    line = {"recorded_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "request_id": request_id,
            "decision": decision, "operator": operator, "note": note, "langfuse_trace_id": tid,
            "as_of_utc": c["as_of_utc"] if c else None, "plant_key": q["plant_key"] if q else None}
    with open(HERE / "out" / "decisions.jsonl", "a") as f:
        f.write(json.dumps(line, ensure_ascii=False) + "\n")
    return line


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--request-id", required=True)
    ap.add_argument("--decision", required=True, choices=["approved", "rejected"])
    ap.add_argument("--note", default="")
    ap.add_argument("--operator", default="operator")
    ap.add_argument("--file", default=None)
    ap.add_argument("--trace-id", default=None, help="write on this trace instead of the one found in the file (for tests)")
    a = ap.parse_args()
    print(json.dumps(record(a.request_id, a.decision, a.note, a.operator, a.file, a.trace_id)))

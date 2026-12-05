"""Check every trace of the last flow run in Langfuse. Read-only.

    .venv/bin/python flow/verify_langfuse.py

For each decision cycle and stress test in flow/out/advisories_raw.json it fetches the trace and checks:
one root span, no orphan spans, the run's session id, every Mistral call recorded as a generation with
model, token usage and a linked prompt, one tool span per counterfactual the agent tested, and the
expected scores. Prints one line per trace and a summary; exits 1 if any check fails.
"""
import json
import sys
import time
from pathlib import Path

from dotenv import load_dotenv

HERE = Path(__file__).resolve().parent
load_dotenv(HERE.parent / ".env")

from langfuse import Langfuse  # noqa: E402

FIELDS = "core,basic,time,io,metadata,model,usage,prompt,metrics"
CYCLE_SCORES = {"asn_physics_compliance", "numbers_grounded", "derogation_requests_valid", "setpoint_decided_by_agent",
                "demand_band_coverage_24h", "river_temp_band_coverage_24h", "uncertainty_tradeoff_score"}


def fetch(lf, tid):
    for _ in range(5):
        try:
            obs = lf.api.observations.get_many(trace_id=tid, limit=100, fields=FIELDS).data
            if obs:
                return obs, lf.api.scores.get_many(trace_id=tid).data
        except Exception as e:  # rate limit or ingestion lag
            print("  retry:", repr(e)[:100], flush=True)
        time.sleep(4)
    return [], []


def main():
    doc = json.load(open(HERE / "out" / "advisories_raw.json"))
    session = doc["meta"]["langfuse"]["session_id"]
    lf = Langfuse()
    items = [("cycle", c["as_of_utc"][:10], c["trace"]["langfuse_trace_id"], len(c["plant_reports"][0]["counterfactuals_tested"]),
              c["trace"]["input_tokens"] + c["trace"]["output_tokens"]) for c in doc["cycles"]]
    items += [("stress", s["as_of_utc"][:10], s["langfuse_trace_id"],
               len(s["standard_rule"]["counterfactuals_tested"]) + len(s["under_derogation"]["counterfactuals_tested"]), None)
              for s in doc.get("stress_test", {}).get("cycles", [])]
    fails = 0
    tot = {"traces": 0, "observations": 0, "generations": 0, "tools": 0, "tokens": 0, "with_cost": 0}
    print(f"session {session} | {len(items)} traces")
    for kind, day, tid, n_cf, file_tokens in items:
        obs, scores = fetch(lf, tid)
        d = [o.dict() for o in obs]
        ids = {o["id"] for o in d}
        gens = [o for o in d if o["type"] == "GENERATION"]
        tools = [o for o in d if o["type"] == "TOOL" and "simulate_power_change" in (o.get("name") or "")]
        tokens = sum(int((g.get("usageDetails") or {}).get("total") or 0) for g in gens)
        names = {s.name for s in scores}
        problems = []
        if not obs:
            problems.append("trace not found")
        if sum(1 for o in d if not o.get("parentObservationId")) != 1:
            problems.append("root spans != 1")
        if any(o.get("parentObservationId") and o["parentObservationId"] not in ids for o in d):
            problems.append("orphan spans")
        ok_sessions = {session} if kind == "cycle" else set(doc["meta"]["langfuse"].get("what_if_session_ids") or [session])
        if len({o.get("sessionId") for o in d}) != 1 or not {o.get("sessionId") for o in d} <= ok_sessions:
            problems.append("session id missing or unexpected on some spans")
        if any(not (g.get("usageDetails") or {}).get("input") or not g.get("model") for g in gens):
            problems.append("generation without usage or model")
        if any(not g.get("promptName") for g in gens):
            problems.append("generation without linked prompt")
        if len(tools) != n_cf:
            problems.append(f"tool spans {len(tools)} != counterfactuals in file {n_cf}")
        need = CYCLE_SCORES if kind == "cycle" else {"asn_physics_compliance"}
        if need - names:
            problems.append(f"missing scores {sorted(need - names)}")
        if kind == "cycle" and file_tokens is not None and abs(tokens - file_tokens) > 0 and not (need - names):
            # the judge call is traced but not counted in the file's agent tokens, so Langfuse is a bit higher
            if tokens < file_tokens:
                problems.append(f"tokens in Langfuse {tokens} < tokens in file {file_tokens}")
        tot["traces"] += 1
        tot["observations"] += len(d)
        tot["generations"] += len(gens)
        tot["tools"] += len(tools)
        tot["tokens"] += tokens
        tot["with_cost"] += sum(1 for g in gens if g.get("totalCost") or g.get("calculatedTotalCost") or (g.get("costDetails") or {}).get("total"))
        fails += bool(problems)
        print(f"{kind:6s} {day} obs {len(d):3d} gen {len(gens):2d} tool {len(tools):2d} tokens {tokens:6d} scores {len(names)} "
              + ("OK" if not problems else "FAIL: " + "; ".join(problems)))
    print("summary:", json.dumps(tot), "| failed traces:", fails)
    print("cost: Langfuse computed a cost for", tot["with_cost"], "of", tot["generations"], "generations",
          "(0 means the project has no price set for the model)")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()

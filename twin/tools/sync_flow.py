"""One-command data sync for the dashboard: flow and forecast outputs into twin/data/, then rebuild dist/.

    .venv/bin/python twin/tools/sync_flow.py              # use flow/out/advisories.json, or reshape advisories_raw.json if only that is the final pack
    .venv/bin/python twin/tools/sync_flow.py --with-sim   # if that file is not the full replay pack yet, use the
                                                          # previous run plus the 13 July simulation (forecast review)

Steps: copy the advisories (validated, written atomically), extend the replay window and the Timestral
forecasts to 18 July (extend_window.main), rebuild the single offline file (build_html.py).
"""
import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

TWIN = Path(__file__).resolve().parents[1]
REPO = TWIN.parent
OUT = REPO / "flow" / "out"


def load(p):
    return json.loads(Path(p).read_text())


def write_atomic(path, obj):
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
    with os.fdopen(fd, "w") as f:
        json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, path)


def reshape(raw, dst):
    subprocess.run([sys.executable, str(REPO / "flow" / "to_dashboard.py"), str(raw), str(dst)], check=True, cwd=str(REPO))
    return load(dst)


def advisories(with_sim, expected_session=None):
    adv_path = OUT / "advisories.json"
    raw = OUT / "advisories_raw.json"
    doc = load(adv_path) if adv_path.exists() else {}
    session = ((doc.get("meta") or {}).get("langfuse") or {}).get("session_id")

    # Prefer reshaping advisories_raw.json when it is newer than advisories.json or matches --session.
    raw_matches = False
    if raw.exists():
        raw_session = ((load(raw).get("meta") or {}).get("langfuse") or {}).get("session_id")
        if expected_session and session != expected_session and raw_session == expected_session:
            raw_matches = True
        elif not adv_path.exists() or raw.stat().st_mtime > adv_path.stat().st_mtime:
            raw_matches = True
        if raw_matches:
            with tempfile.TemporaryDirectory() as td:
                doc = reshape(raw, Path(td) / "adv.json")
            session = raw_session
            print("advisories: reshaped flow/out/advisories_raw.json with flow/to_dashboard.py")

    ready = (session == expected_session) if expected_session else bool(doc.get("cycles"))
    if not ready and with_sim:
        base = load(OUT / "prev_run" / "advisories.json") if (OUT / "prev_run" / "advisories.json").exists() else doc
        sim_raw = OUT / "simulation_2026-07-13_raw.json"
        if sim_raw.exists():
            with tempfile.TemporaryDirectory() as td:
                sim = reshape(sim_raw, Path(td) / "sim.json")
            keep = {c["as_of_utc"] for c in sim["cycles"]}
            base["cycles"] = sorted([c for c in base["cycles"] if c["as_of_utc"] not in keep] + sim["cycles"], key=lambda c: c["t_idx"])
            base.setdefault("meta", {})["dashboard_note"] = "previous run plus the 13 July simulation (development data)"
        doc = base
    cyc = doc.get("cycles") or []
    if not cyc or any("t_idx" not in c or "prescription" not in c for c in cyc):
        raise SystemExit("advisories file has no usable cycles")
    write_atomic(TWIN / "data" / "advisories.json", doc)
    n_rev = sum(1 for c in cyc if (c.get("forecast_review") or {}).get("corrections"))
    status_lbl = "READY" if ready else f"session mismatch (expected {expected_session!r})"
    print(f"advisories: {len(cyc)} cycles, {cyc[0]['as_of_utc']} to {cyc[-1]['as_of_utc']}, forecast reviews with corrections: {n_rev}, "
          f"stress test: {'yes' if doc.get('stress_test') else 'no'}, session {session!r} ({status_lbl})")
    return ready


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--session", default=None, help="optional expected Langfuse session_id to enforce")
    ap.add_argument("--with-sim", action="store_true", help="if expected session is absent, merge the 13 July simulation into the previous run")
    a = ap.parse_args()
    ready = advisories(a.with_sim, expected_session=a.session)
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import extend_window
    extend_window.main()
    subprocess.run([sys.executable, str(TWIN / "tools" / "build_html.py")], check=True, cwd=str(TWIN))
    if not ready:
        print("note: flow/out/advisories.json did not match --session; rerun this command once ready.")


if __name__ == "__main__":
    main()

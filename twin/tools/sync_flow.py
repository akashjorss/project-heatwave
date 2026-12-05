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
READY_SESSION = "heatwave-replay-final-20261205b"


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


def advisories(with_sim):
    doc = load(OUT / "advisories.json")
    session = ((doc.get("meta") or {}).get("langfuse") or {}).get("session_id")
    ready = session == READY_SESSION
    raw = OUT / "advisories_raw.json"
    if not ready and raw.exists() and ((load(raw).get("meta") or {}).get("langfuse") or {}).get("session_id") == READY_SESSION:
        with tempfile.TemporaryDirectory() as td:  # the pack finished but is not reshaped yet: reshape it here, flow/ is left as it is
            doc = reshape(raw, Path(td) / "adv.json")
        session, ready = READY_SESSION, True
        print("advisories: reshaped flow/out/advisories_raw.json (final pack) with flow/to_dashboard.py")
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
    print(f"advisories: {len(cyc)} cycles, {cyc[0]['as_of_utc']} to {cyc[-1]['as_of_utc']}, forecast reviews with corrections: {n_rev}, "
          f"stress test: {'yes' if doc.get('stress_test') else 'no'}, session {session!r} ({'READY' if ready else 'not the final pack yet'})")
    return ready


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--with-sim", action="store_true", help="if the final pack is not ready, merge the 13 July simulation into the previous run")
    a = ap.parse_args()
    ready = advisories(a.with_sim)
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import extend_window
    extend_window.main()
    subprocess.run([sys.executable, str(TWIN / "tools" / "build_html.py")], check=True, cwd=str(TWIN))
    if not ready:
        print("note: flow/out/advisories.json is not the final replay pack yet; rerun this command when it is.")


if __name__ == "__main__":
    main()

"""End-to-end Starlette TestClient API & SSE tests for heatwave/server.py."""

from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from starlette.testclient import TestClient

from heatwave.server import create_app

ROOT = Path(__file__).resolve().parents[1]


class ServerApiTests(unittest.TestCase):
    def setUp(self) -> None:
        # Keep unit tests hermetic so they never write test scores to a real Langfuse project
        self._env_patch = mock.patch.dict(
            os.environ,
            {"LANGFUSE_PUBLIC_KEY": "", "LANGFUSE_SECRET_KEY": ""},
            clear=False,
        )
        self._env_patch.start()

    def tearDown(self) -> None:
        self._env_patch.stop()

    def test_health_security_cors_and_static_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            app = create_app(root=ROOT, data_mode="local", state_db=Path(td) / "hw.db")
            with TestClient(app) as client:
                h = client.get("/api/health")
                self.assertEqual(h.status_code, 200)
                hj = h.json()
                self.assertTrue(hj["ok"])
                self.assertEqual(hj["data_source"], "local_snapshot")
                self.assertEqual(h.headers.get("cache-control"), "no-store")

                # Localhost CORS allowed, arbitrary origin denied
                ok_cors = client.options(
                    "/api/health",
                    headers={"Origin": "http://127.0.0.1:8777", "Access-Control-Request-Method": "GET"},
                )
                self.assertEqual(ok_cors.headers.get("access-control-allow-origin"), "http://127.0.0.1:8777")

                bad_cors = client.options(
                    "/api/health",
                    headers={"Origin": "https://evil.example", "Access-Control-Request-Method": "GET"},
                )
                self.assertIsNone(bad_cors.headers.get("access-control-allow-origin"))

                # Sensitive / tool files must NEVER be served
                for forbidden in ("/tools/build_html.py", "/tools/sync_flow.py", "/data/secret.json", "/.env", "/README.md"):
                    self.assertEqual(client.get(forbidden).status_code, 404, f"{forbidden} should be blocked")

                # Root redirects to /src/index.html preserving query string
                redir = client.get("/", follow_redirects=False)
                self.assertEqual(redir.status_code, 302)
                self.assertEqual(redir.headers["location"], "/src/index.html")
                redir_qs = client.get("/?view=twin&i=710", follow_redirects=False)
                self.assertEqual(redir_qs.status_code, 302)
                self.assertEqual(redir_qs.headers["location"], "/src/index.html?view=twin&i=710")

                # GET /api/decisions without request_id must return HTTP 200 (1-tuple regression)
                dec_all = client.get("/api/decisions")
                self.assertEqual(dec_all.status_code, 200)
                self.assertEqual(dec_all.json()["current"], {})
                self.assertEqual(dec_all.json()["history"], [])

                # agent_model reflects flow/config.yaml default (mistral-large-4)
                self.assertEqual(hj["agent_model"], "mistral-large-4")

    def test_demand_load_endpoint_exposes_canonical_offset(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            app = create_app(root=ROOT, data_mode="local", state_db=Path(td) / "hw.db")
            with TestClient(app) as client:
                r = client.get("/api/data/demand-load")
                self.assertEqual(r.status_code, 200)
                j = r.json()
                self.assertEqual(j["series"], "energy_charts_public_power.Load")
                self.assertEqual(len(j["load_mw"]), len(j["t"]))
                self.assertGreater(j["cons_def_offset"]["mean_cons_def_minus_load_mw"], 500.0)

    def test_live_run_sse_stream_overlay_and_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "hw.db"
            # Without MISTRAL_API_KEY, use_llm=True returns clear 400 instead of silently faking LLM output
            with mock.patch.dict(os.environ, {"MISTRAL_API_KEY": ""}, clear=False):
                app = create_app(root=ROOT, data_mode="local", state_db=db)
                with TestClient(app) as client:
                    bad = client.post("/api/runs", json={"target": "2026-07-13", "use_llm": True})
                    self.assertEqual(bad.status_code, 400)

                    start = client.post(
                        "/api/runs",
                        json={"target": "2026-07-13", "use_llm": False, "run_timestral": False},
                    )
                    self.assertEqual(start.status_code, 202)
                    run_id = start.json()["run_id"]

                    # Consume full SSE stream until terminal complete event
                    with client.stream("GET", f"/api/runs/{run_id}/events") as resp:
                        self.assertEqual(resp.status_code, 200)
                        body = "".join(resp.iter_text())
                    self.assertIn("event: step", body)
                    self.assertIn("event: complete", body)

                    # Extract complete payload JSON
                    blocks = [b for b in body.replace("\r\n", "\n").split("\n\n") if "event: complete" in b]
                    self.assertEqual(len(blocks), 1)
                    data_line = next(l[5:].strip() for l in blocks[0].splitlines() if l.startswith("data:"))
                    done_ev = json.loads(data_line)
                    self.assertEqual(done_ev["data"]["cycle"]["origin_kind"], "live_run")
                    self.assertTrue(done_ev["data"]["cycle"]["critic"]["approved_for_hitl"])

                    # Merged /data/advisories.json & /api/cycles contain the live cycle
                    adv = client.get("/data/advisories.json").json()
                    self.assertEqual(adv["meta"]["live_runs_count"], 1)
                    c13 = next(c for c in adv["cycles"] if c["as_of_utc"] == "2026-07-13T06:00:00Z")
                    self.assertEqual(c13["origin_kind"], "live_run")
                    self.assertEqual(c13["run_id"], run_id)

                    # Legacy /api/live GET reports the completed run
                    lg = client.get("/api/live").json()
                    self.assertEqual(lg["state"], "done")
                    self.assertEqual(lg["date"], "2026-07-13")

            # Restart server against same SQLite DB -> live cycle survives reload!
            app2 = create_app(root=ROOT, data_mode="local", state_db=db)
            with TestClient(app2) as client2:
                adv2 = client2.get("/api/cycles").json()
                self.assertEqual(adv2["meta"]["live_runs_count"], 1)

    def test_hitl_decision_replan_persist_and_revoke(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "hw.db"
            app = create_app(root=ROOT, data_mode="local", state_db=db)
            with TestClient(app) as client:
                # Approve Golfech 2026-06-24 request with on-demand re-plan
                r_ok = client.post(
                    "/api/decisions",
                    json={
                        "request_id": "asn_20260624_golfech",
                        "decision": "approved",
                        "operator": "duty_officer_1",
                        "note": "peak load margin",
                        "replan": True,
                    },
                )
                self.assertEqual(r_ok.status_code, 200)
                j_ok = r_ok.json()
                self.assertTrue(j_ok["ok"])
                self.assertEqual(j_ok["recorded"]["decision"], "approved")
                self.assertIsNotNone(j_ok["replan"])
                self.assertEqual(j_ok["replan"]["plant_key"], "golfech")

                # Invalid decision rejected
                self.assertEqual(
                    client.post("/api/decisions", json={"request_id": "asn_20260624_golfech", "decision": "maybe"}).status_code,
                    400,
                )

                # Revoke (server-backed Undo)
                r_rev = client.post(
                    "/api/decisions/asn_20260624_golfech/revoke",
                    json={"operator": "duty_officer_1", "note": "undo test"},
                )
                self.assertEqual(r_rev.status_code, 200)
                self.assertEqual(r_rev.json()["current"], {})

                # Full append-only audit trail retained in GET /api/decisions
                all_d = client.get("/api/decisions?request_id=asn_20260624_golfech").json()
                self.assertEqual(all_d["current"], {})
                self.assertEqual([h["decision"] for h in all_d["history"]], ["revoked", "approved"])


if __name__ == "__main__":
    unittest.main()

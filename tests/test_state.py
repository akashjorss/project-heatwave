"""Unit tests for durable SQLite WAL StateStore, revoke semantics, and causal carryover."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from heatwave.data_store import load_dotenv_once
from heatwave.state import StateStore


class StateStoreTests(unittest.TestCase):
    def test_load_dotenv_ignores_malformed_whitespace_duplicate_api_key(self) -> None:
        import os
        from unittest import mock

        with tempfile.TemporaryDirectory() as td:
            env = Path(td) / ".env"
            env.write_text(
                'MISTRAL_API_KEY="valid_token_abc123"\n'
                'MISTRAL_API_KEY="password to unlock default: "\n'
                'APP_NOTE="spaces are allowed on non-token keys"\n',
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("MISTRAL_API_KEY", None)
                os.environ.pop("APP_NOTE", None)
                load_dotenv_once(env)
                self.assertEqual(os.environ.get("MISTRAL_API_KEY"), "valid_token_abc123")
                self.assertEqual(os.environ.get("APP_NOTE"), "spaces are allowed on non-token keys")

    def test_decisions_persist_across_reopen_and_revoke_is_append_only(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "heatwave.db"
            s1 = StateStore(db)
            ev1 = s1.record_decision(
                request_id="asn_20260624_golfech",
                decision="approved",
                operator="alice",
                note="high evening peak",
                as_of_utc="2026-06-24T06:00:00Z",
                plant_key="golfech",
                plant_name="CNPE Golfech",
                units=["GOLFECH 1"],
                from_utc="2026-06-24T06:00:00Z",
                until_utc="2026-06-26T22:00:00Z",
                recoverable_mw_peak=1310.0,
            )
            self.assertEqual(ev1["decision"], "approved")

            # Re-open fresh handle to verify durability
            s2 = StateStore(db)
            cur = s2.get_current_decisions()
            self.assertIn("asn_20260624_golfech", cur)
            self.assertEqual(cur["asn_20260624_golfech"]["operator"], "alice")

            # Causal carryover: active on 2026-06-25, NOT active before 2026-06-24 (no backward leak!),
            # and NOT active after until_utc (2026-06-27)
            self.assertEqual(len(s2.get_active_derogations("2026-06-23T06:00:00Z")), 0)
            self.assertEqual(len(s2.get_active_derogations("2026-06-25T06:00:00Z")), 1)
            self.assertEqual(len(s2.get_active_derogations("2026-06-27T06:00:00Z")), 0)

            # Revoke removes from current & active, but preserves full append-only history + JSONL
            s2.record_decision(
                request_id="asn_20260624_golfech",
                decision="revoked",
                operator="alice",
                note="conditions improved",
                as_of_utc="2026-06-24T06:00:00Z",
                plant_key="golfech",
            )
            self.assertEqual(s2.get_current_decisions(), {})
            self.assertEqual(s2.get_active_derogations("2026-06-25T06:00:00Z"), [])
            hist = s2.get_decision_history("asn_20260624_golfech")
            self.assertEqual([h["decision"] for h in hist], ["revoked", "approved"])

            lines = [json.loads(l) for l in s2.jsonl_path.read_text(encoding="utf-8").splitlines() if l.strip()]
            self.assertEqual(len(lines), 2)
            self.assertEqual(lines[-1]["decision"], "revoked")

    def test_live_runs_persist_and_return_latest_per_timestamp(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = StateStore(Path(td) / "heatwave.db")
            store.create_run(run_id="r1", as_of_utc="2026-07-13T06:00:00Z", mode="replay", data_source="local_snapshot")
            store.complete_run(run_id="r1", status="done", elapsed_s=1.2, cycle={"as_of_utc": "2026-07-13T06:00:00Z", "headline": "first"})
            store.create_run(run_id="r2", as_of_utc="2026-07-13T06:00:00Z", mode="replay", data_source="local_snapshot")
            store.complete_run(run_id="r2", status="done", elapsed_s=0.9, cycle={"as_of_utc": "2026-07-13T06:00:00Z", "headline": "second"})

            latest = store.get_latest_live_cycles()
            self.assertEqual(latest["2026-07-13T06:00:00Z"]["headline"], "second")
            self.assertEqual(latest["2026-07-13T06:00:00Z"]["origin_kind"], "live_run")


if __name__ == "__main__":
    unittest.main()

import os
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from mistralai.client.models import TextChunk, ThinkChunk

from agent.connection import AgentConnections, _require_environment
from agent.orchestrator import FleetOrchestrator
from agent.regulatory_rules import RegulatoryRuleBook
from agent.sentinel import RiverSentinel


def make_span():
    span = MagicMock()
    span.__enter__.return_value = span
    return span


class ConnectionTests(unittest.TestCase):
    def test_missing_environment_is_reported(self):
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(RuntimeError, "MISTRAL_API_KEY"):
                _require_environment(("MISTRAL_API_KEY",))

    def test_complete_records_usage_and_returns_final_text(self):
        langfuse = MagicMock()
        span = make_span()
        langfuse.start_as_current_observation.return_value = span
        mistral = MagicMock()
        mistral.chat.complete.return_value = SimpleNamespace(
            choices=[SimpleNamespace(
                message=SimpleNamespace(content=[
                    ThinkChunk(thinking=[TextChunk(text="Raisonnement interne")]),
                    TextChunk(text="Note finale"),
                ]),
                finish_reason="stop",
            )],
            usage=SimpleNamespace(prompt_tokens=20, completion_tokens=10),
        )
        connections = AgentConnections(mistral=mistral, langfuse=langfuse)

        answer = connections.complete("test-generation", "system", "user")

        self.assertEqual(answer, "Note finale")
        mistral.chat.complete.assert_called_once()
        span.update.assert_any_call(usage_details={"input": 20, "output": 10})
        span.update.assert_any_call(
            output="Note finale", metadata={"finish_reason": "stop"}
        )

    def test_truncated_response_raises_explicit_error(self):
        langfuse = MagicMock()
        langfuse.start_as_current_observation.return_value = make_span()
        mistral = MagicMock()
        mistral.chat.complete.return_value = SimpleNamespace(
            choices=[SimpleNamespace(
                message=SimpleNamespace(content=[TextChunk(text="Partiel")]),
                finish_reason="length",
            )],
            usage=SimpleNamespace(prompt_tokens=20, completion_tokens=1000),
        )

        with self.assertRaisesRegex(ValueError, "tronquée"):
            AgentConnections(mistral=mistral, langfuse=langfuse).complete(
                "test-generation", "system", "user"
            )


class AgentTests(unittest.TestCase):
    def test_sentinel_requires_a_plant_key(self):
        connections = MagicMock()
        with self.assertRaisesRegex(ValueError, "plant_key"):
            RiverSentinel(connections).analyze({
                "as_of_utc": "2026-12-05T08:00:00Z",
                "temperature_c": 25,
            })
        connections.complete.assert_not_called()

    def test_sentinel_attaches_rules_for_plant_and_marks_them_demo_only(self):
        connections = MagicMock()
        connections.complete.return_value = "Analyse de démonstration"
        sentinel = RiverSentinel(connections, RegulatoryRuleBook())

        answer = sentinel.analyze({
            "plant_key": "golfech",
            "as_of_utc": "2026-12-05T08:00:00Z",
            "observations": {"temperature_c": 26},
        })

        self.assertEqual(answer, "Analyse de démonstration")
        prompt_input = connections.complete.call_args.kwargs["user_input"]
        self.assertIn('"demo_only": true', prompt_input)
        self.assertIn('"human_validation_required": true', prompt_input)
        self.assertIn('"applicable_rules"', prompt_input)
        self.assertIn("GOL-01", prompt_input)

    def test_rulebook_keeps_uncertain_and_expired_rules_separate(self):
        rules = RegulatoryRuleBook().for_plant("fessenheim", "2026-12-05")

        self.assertEqual(rules["applicable_rules"], [])
        self.assertEqual(len(rules["uncertain_rules"]), 1)
        self.assertTrue(rules["human_validation_required"])

    def test_rulebook_rejects_unknown_plant(self):
        with self.assertRaisesRegex(ValueError, "Aucune règle"):
            RegulatoryRuleBook().for_plant("unknown_site", "2026-12-05")

    def test_orchestrator_calls_sentinel_then_synthesizes(self):
        connections = MagicMock()
        connections.complete.return_value = "Prescription de démonstration"
        sentinel = MagicMock()
        sentinel.analyze.side_effect = ["Rapport Golfech", "Rapport Tricastin"]
        orchestrator = FleetOrchestrator(connections, sentinel=sentinel)
        contexts = [
            {"plant_key": "golfech", "observations": {"temp_c": 26}},
            {"plant_key": "tricastin", "observations": {"temp_c": 27}},
        ]

        result = orchestrator.run(contexts, {"demand_mw": {"q50": 59000}})

        self.assertEqual(result, "Prescription de démonstration")
        self.assertEqual(sentinel.analyze.call_count, 2)
        prompt_input = connections.complete.call_args.kwargs["user_input"]
        self.assertIn("Rapport Golfech", prompt_input)
        self.assertIn("Rapport Tricastin", prompt_input)

    def test_orchestrator_rejects_duplicate_plant_keys(self):
        orchestrator = FleetOrchestrator(MagicMock(), sentinel=MagicMock())
        with self.assertRaisesRegex(ValueError, "uniques"):
            orchestrator.run(
                [{"plant_key": "golfech"}, {"plant_key": "golfech"}],
                {},
            )

    def test_sentinel_injects_official_deterministic_edf_rules(self):
        connections = MagicMock()
        connections.complete.return_value = "Rapport Golfech déterministe"
        sentinel = RiverSentinel(connections, RegulatoryRuleBook())

        sentinel.analyze({
            "plant_key": "golfech",
            "as_of_utc": "2022-07-18T09:30:00Z",
            "river_temperature_c": {"q50": 27.1},
        })

        prompt_input = connections.complete.call_args.kwargs["user_input"]
        self.assertIn('"official_deterministic_rules"', prompt_input)
        self.assertIn("18 septembre 2006", prompt_input)
        self.assertIn('"epex_day_ahead_open_for_h14"', prompt_input)

    def test_orchestrator_runs_deterministic_critic_and_scores_trace(self):
        connections = MagicMock()
        connections.complete.return_value = "Synthèse validée"
        sentinel = MagicMock()
        sentinel.analyze.return_value = "Rapport Bugey"
        orchestrator = FleetOrchestrator(connections, sentinel=sentinel)

        orchestrator.run(
            [{"plant_key": "bugey", "as_of_utc": "2022-07-13T10:00:00Z"}],
            {"demand_mw": {"q50": 54000}},
        )

        self.assertIsNotNone(orchestrator.last_critic_result)
        self.assertTrue(orchestrator.last_critic_result.passed)
        warnings_str = " | ".join(orchestrator.last_critic_result.warnings)
        self.assertIn("TRIBUTARY_PROXY_WARNING", warnings_str)
        self.assertIn("FRENCH_PUBLIC_HOLIDAY", warnings_str)
        connections.langfuse.score_current_trace.assert_called_once()
        self.assertEqual(
            connections.langfuse.score_current_trace.call_args.kwargs["name"],
            "asn_physics_compliance",
        )


if __name__ == "__main__":
    unittest.main()

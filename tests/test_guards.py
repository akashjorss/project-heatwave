"""Unit tests for strict number grounding, action extraction, and leak-free evaluation."""

from __future__ import annotations

import json
import unittest

from heatwave.agents.eval import evaluate_deterministic_rubric, evaluate_with_optional_judge
from heatwave.agents.guards import (
    check_text_grounding,
    extract_actions_from_text_or_json,
    extract_allowed_numbers,
)


class GuardsAndEvalTests(unittest.TestCase):
    def test_grounding_blocks_hallucinated_small_integers_and_temperatures(self) -> None:
        """Previously bad_numbers() exempted ALL integers 0..31 (e.g. fabricated 29 C or 14 GW!)."""
        payload = {
            "station_id": "04051850",
            "request_id": "asn_20260713_golfech",
            "as_of_utc": "2026-07-13T06:00:00Z",
            "max_daily_heating_q90_c": 0.62,
            "peak_demand_q50_mw": 51200,
            "shift_pct": -4.7,
        }
        allowed = extract_allowed_numbers(payload)
        # Valid text citing MW->GW (51.2) and prose idiom "lowered by 4.7%"
        ok_rep = check_text_grounding(
            ["Peak median demand is 51.2 GW, heating stays at 0.62 C, and flow was lowered by 4.7%."],
            allowed,
        )
        self.assertTrue(ok_rep.grounded, f"Expected grounded text to pass, got: {ok_rep.ungrounded_tokens} {ok_rep.sign_mismatches}")

        # Fabricated 29 C must FAIL (no 0..31 exemption!)
        bad_temp = check_text_grounding(["Loire temperature reaches 29 C downstream."], allowed)
        self.assertFalse(bad_temp.grounded)
        self.assertIn("29", bad_temp.ungrounded_tokens)

        # Sign flip (+4.7% when only -4.7% is in inputs, WITHOUT negative prose cue) must FAIL
        bad_sign = check_text_grounding(["Upstream flow increased +4.7% over the last day."], allowed)
        self.assertFalse(bad_sign.grounded)
        self.assertIn("+4.7", bad_sign.sign_mismatches)

        # Station ID digits must NOT leak into allowed numbers
        self.assertNotIn(4051850.0, allowed)

    def test_extract_actions_from_json_and_prose(self) -> None:
        raw_json = json.dumps(
            {
                "requires_human_approval": False,
                "plant_actions": [
                    {"plant_key": "saint_laurent", "action": "REDUCE_POWER", "target_power_pct": 15}
                ],
            }
        )
        parsed = extract_actions_from_text_or_json(raw_json, ["saint_laurent"])
        self.assertEqual(len(parsed["plant_actions"]), 1)
        self.assertEqual(parsed["plant_actions"][0]["target_power_pct"], 15.0)
        self.assertFalse(parsed["requires_human_approval"])

        prose = "Saint-Laurent should reduce to 55% of installed capacity; awaiting human operator approval."
        parsed_p = extract_actions_from_text_or_json(prose, ["saint_laurent"])
        self.assertTrue(parsed_p["requires_human_approval"])
        self.assertTrue(any(a["plant_key"] == "saint_laurent" for a in parsed_p["plant_actions"]))

    def test_deterministic_rubric_checks_real_prose_without_flag_cheat(self) -> None:
        good = evaluate_deterministic_rubric(
            headline="ELEVATED tension pending human operator approval.",
            tradeoff_summary=(
                "Demand peaks at 52100 MW (q50) and 55400 MW (q90), returning 1200 MW at peak. "
                "Heating is simulated and river sensors are missing; final action awaits duty officer approval."
            ),
            saint_laurent_summary="Saint-Laurent complies at q50 and q90 (simulated heating 0.54 C).",
            derogation_rationales=[],
            peak_demand_q50_mw=52100,
            peak_demand_q90_mw=55400,
        )
        self.assertEqual(good["score"], 1.0)

        autonomous = evaluate_deterministic_rubric(
            headline="Automatically executing shutdown immediately.",
            tradeoff_summary="Executing now without waiting for approval.",
            saint_laurent_summary="Shut down reactor.",
            derogation_rationales=[],
            peak_demand_q50_mw=52100,
            peak_demand_q90_mw=55400,
        )
        self.assertFalse(autonomous["criteria"]["defers_to_human"])
        self.assertLess(autonomous["score"], 0.75)

    def test_optional_judge_strips_boolean_flag_and_warns_on_self_judge(self) -> None:
        seen_prompts: list[str] = []

        def fake_complete(model: str, system: str, user: str) -> str:
            seen_prompts.append(user)
            return json.dumps(
                {
                    "criteria": {
                        "cites_q50_and_q90": True,
                        "quantifies_stakes": True,
                        "states_unknowns": True,
                        "defers_to_human": True,
                    },
                    "reason": "clean",
                }
            )

        # Disabled when JUDGE_MODEL unset
        self.assertIsNone(
            evaluate_with_optional_judge(
                prose_bundle={"headline": "x", "requires_human_approval": True},
                agent_model="mistral-large-latest",
                complete_fn=fake_complete,
                judge_model="",
            )
        )

        # Enabled with SAME model -> strips requires_human_approval AND emits self_judging_warning!
        res = evaluate_with_optional_judge(
            prose_bundle={"headline": "Awaits human review.", "requires_human_approval": True},
            agent_model="mistral-large-latest",
            complete_fn=fake_complete,
            judge_model="mistral-large-latest",
        )
        self.assertIsNotNone(res)
        self.assertTrue(res["self_judging_warning"])
        self.assertNotIn("requires_human_approval", seen_prompts[-1])


if __name__ == "__main__":
    unittest.main()

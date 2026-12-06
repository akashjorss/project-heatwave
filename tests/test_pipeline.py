"""Integration tests for the unified honest DecisionPipeline (offline + mocked LLM dissent)."""

from __future__ import annotations

import json
from pathlib import Path
import threading
from types import SimpleNamespace
import unittest

from heatwave.agents.pipeline import (
    DecisionPipeline,
    RunCancelledError,
    replan_plant_under_derogation,
    reshape_cycle_for_dashboard,
)
from heatwave.data_store import LocalSnapshotStore

ROOT = Path(__file__).resolve().parents[1]


class _MockMistralClient:
    """Scripted mock Mistral client testing genuine agent dissent without forced coercion."""

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.chat = SimpleNamespace(complete=self._complete)

    def _complete(self, *, model: str, messages: list[dict], tools=None, **_kwargs):
        self.calls.append({"model": model, "n_messages": len(messages), "has_tools": bool(tools)})
        user_txt = "\n".join(str(m.get("content", "")) for m in messages if m.get("role") == "user")
        tool_msgs = [m for m in messages if m.get("role") == "tool"]

        def _resp(content: str = "", tool_calls=None):
            msg = SimpleNamespace(content=content, tool_calls=tool_calls)
            return SimpleNamespace(
                choices=[SimpleNamespace(message=msg)],
                usage=SimpleNamespace(prompt_tokens=100, completion_tokens=40),
            )

        def _tc(cid: str, name: str, args: dict):
            return SimpleNamespace(id=cid, function=SimpleNamespace(name=name, arguments=json.dumps(args)))

        # 1. Flow review agent: calls check_flow_forecast, THEN consciously DECLINES to apply a shift!
        if "checking the Timestral daily river flow forecast" in user_txt:
            if not tool_msgs:
                return _resp(tool_calls=[_tc("tc_fl_1", "check_flow_forecast", {})])
            return _resp(
                json.dumps(
                    {
                        "flow_review": "Upstream stations show mixed signals; keeping the raw Timestral flow forecast with 0% shift.",
                        "shift_pct": 0,
                        "confidence": "medium",
                    }
                )
            )

        # 2. Demand review agent: inspects calendar AND day_type_effect, then consciously DECLINES holiday scaling!
        if "reviewing the raw Timestral demand forecast" in user_txt:
            if not tool_msgs:
                return _resp(tool_calls=[_tc("tc_cal_1", "get_calendar", {"start_date": "2026-07-13", "days": 4})])
            if len(tool_msgs) == 1:
                return _resp(tool_calls=[_tc("tc_eff_1", "get_day_type_effect", {"date": "2026-07-14"})])
            return _resp(
                json.dumps(
                    {
                        "forecast_review": "Reviewed causal holiday ratios; heatwave cooling demand may offset the dip, so keeping the raw Timestral demand forecast unadjusted.",
                        "corrections": [],
                        "confidence": "medium",
                    }
                )
            )

        # 3. Saint-Laurent simulation agent: calls simulate_power_change(100, 1) and reports
        if "simulate_power_change" in user_txt:
            if not tool_msgs:
                return _resp(tool_calls=[_tc("tc_sl_1", "simulate_power_change", {"power_pct": 100, "start_hour_offset": 1})])
            sim_res = json.loads(tool_msgs[-1]["content"])
            h50 = sim_res.get("max_daily_heating_q50_c", 0.0)
            h90 = sim_res.get("max_daily_heating_q90_c", 0.0)
            lim = sim_res.get("limit_daily_mean_heating_c", 1.0)
            return _resp(
                json.dumps(
                    {
                        "decision": {"power_pct": 100, "start_hour_offset": 1, "action": "MAINTAIN_CURRENT_PLAN"},
                        "summary": f"Simulated daily heating peaks at {h50} C (q50) and {h90} C (q90), complying below the {lim} C limit.",
                        "key_risks": ["Heating is simulated, not measured upstream."],
                    }
                )
            )

        # 4. Notice-only plant report
        if "derogation_case" in user_txt or "notice-only" in user_txt.lower() or "published REMIT environmental" in user_txt:
            return _resp(
                json.dumps(
                    {
                        "summary": "Following published REMIT environmental curtailment; no 2026 public river sensor available.",
                        "derogation_case": "Candidate awaits duty officer review under ASN rules.",
                        "key_risks": ["No 2026 river temperature sensor."],
                    }
                )
            )

        # 5. National orchestrator (includes all required OrchestratorDecisionOutput keys)
        return _resp(
            json.dumps(
                {
                    "headline": "Maintaining published fleet plans pending human operator review.",
                    "saint_laurent_rationale": "Saint-Laurent remains within the 1.0 C daily mean river heating limit.",
                    "tradeoff_summary": (
                        "Forecast demand peaks over the horizon are assessed across median (q50) and upper tail (q90) "
                        "scenarios. Saint-Laurent heating is simulated and awaits human operator approval."
                    ),
                    "derogation_requests": [],
                    "no_request_reason": "Conservative hold pending operator assessment.",
                    "plant_rationales": {},
                }
            )
        )


class PipelineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.store = LocalSnapshotStore(root=ROOT)

    def test_deterministic_cycles_pass_critic_across_june_and_mid_july(self) -> None:
        pipe = DecisionPipeline(store=self.store, use_llm=False, enable_langfuse=False, root=ROOT)

        # 2026-07-05: no double-shift on Loire flow, no public holiday within 72h
        c05 = reshape_cycle_for_dashboard(pipe.run_cycle("2026-07-05", run_timestral=False))
        self.assertTrue(c05["critic"]["approved_for_hitl"], f"Blocking: {c05['critic']['blocking_issues']}")
        self.assertIsNone(c05["flow_forecast_review"]["correction"])
        self.assertFalse(c05["critic"]["deterministic_checks"]["french_public_holiday_within_72h"])

        # 2026-07-13: inside 6-18 July (previously ran 0 cycles!), dynamic Bastille Day flag TRUE
        c13 = reshape_cycle_for_dashboard(pipe.run_cycle("2026-07-13", run_timestral=False))
        self.assertTrue(c13["critic"]["approved_for_hitl"], f"Blocking: {c13['critic']['blocking_issues']}")
        self.assertTrue(c13["critic"]["deterministic_checks"]["french_public_holiday_within_72h"])
        self.assertTrue(c13["critic"]["deterministic_checks"]["french_bridge_day_within_72h"])
        self.assertEqual(len(c13["forecast_review"]["corrections"]), 2)
        self.assertEqual(c13["evaluation"]["deterministic_rubric"]["score"], 1.0)

    def test_q50_and_q90_schedules_are_solved_independently_under_low_flow_stress(self) -> None:
        pipe = DecisionPipeline(store=self.store, use_llm=False, enable_langfuse=False, root=ROOT)
        # flow_factor=0.50 on 2026-06-24 puts min_flow_q10=15.4 m3/s (above 15 m3/s clamp) vs q50=16.7 m3/s
        cyc = pipe.run_cycle("2026-06-24", run_timestral=False, flow_factor=0.50)
        sl = next(p for p in cyc["plant_reports"] if p["plant_key"] == "saint_laurent")
        q90_pct = sl["decision"]["highest_compliant_power_pct"]
        q50_pct = sl["decision"]["highest_compliant_q50_pct"]
        self.assertLess(q90_pct, 100.0, "Low flow stress (0.50x) should require curtailment at q90")
        self.assertGreater(q50_pct, q90_pct, f"q50 ({q50_pct}%) should be solved independently from tighter q90 ({q90_pct}%)")
        self.assertEqual(sl["options"]["q90_compliant"]["power_pct"], q90_pct)
        self.assertEqual(sl["options"]["q50_median"]["power_pct"], q50_pct)
        self.assertLess(sl["options"]["q50_median"]["lost_mwh"], sl["options"]["q90_compliant"]["lost_mwh"])

    def test_active_derogation_carryover_suppresses_duplicate_request(self) -> None:
        pipe = DecisionPipeline(store=self.store, use_llm=False, enable_langfuse=False, root=ROOT)
        c24 = pipe.run_cycle("2026-06-24", run_timestral=False)
        reqs24 = c24["prescription"]["derogation_requests"]
        self.assertTrue(any(r["plant_key"] == "golfech" for r in reqs24), f"Expected Golfech req on 06-24, got {reqs24}")
        g_req = next(r for r in reqs24 if r["plant_key"] == "golfech")

        # Carry approved Golfech derogation forward into a re-run on the same window -> suppressed!
        carried = [
            {
                "request_id": g_req["request_id"],
                "plant_key": "golfech",
                "plant_name": g_req["plant_name"],
                "units": g_req["units"],
                "from_utc": g_req["from_utc"],
                "until_utc": g_req["until_utc"],
            }
        ]
        c24_after = pipe.run_cycle("2026-06-24", run_timestral=False, active_derogations=carried)
        reqs_after = c24_after["prescription"]["derogation_requests"]
        self.assertFalse(
            any(r["plant_key"] == "golfech" for r in reqs_after),
            f"Duplicate Golfech derogation should be suppressed when carried over: {reqs_after}",
        )
        self.assertEqual(len(c24_after["active_derogations_applied"]), 1)

        # On-demand re-plan when operator approves Golfech request
        rep = replan_plant_under_derogation(
            request_obj=g_req,
            as_of_utc=c24["as_of_utc"],
            store=self.store,
            use_llm=False,
            root=ROOT,
        )
        self.assertEqual(rep["plant_key"], "golfech")
        self.assertIn("summary", rep)
        self.assertGreater(
            rep["after_derogation_min_available_mw_72h"],
            rep["before_derogation_min_available_mw_72h"],
        )
        self.assertIsNotNone(c24["trace"].get("session_id"))
        self.assertEqual(c24["trace"].get("model"), "deterministic")

    def test_cancellation_aborts_cleanly(self) -> None:
        pipe = DecisionPipeline(store=self.store, use_llm=False, enable_langfuse=False, root=ROOT)
        ev = threading.Event()
        ev.set()
        with self.assertRaises(RunCancelledError):
            pipe.run_cycle("2026-07-13", run_timestral=False, cancel_event=ev)

    def test_llm_agent_can_genuinely_decline_supported_demand_correction_without_coercion(self) -> None:
        mock = _MockMistralClient()
        pipe = DecisionPipeline(store=self.store, mistral_client=mock, use_llm=True, enable_langfuse=False, root=ROOT)
        cyc = pipe.run_cycle("2026-07-13", run_timestral=False)
        fr = cyc["forecast_review"]
        self.assertEqual(fr["corrections"], [], "Agent declined demand correction and MUST NOT be forced to apply one")
        self.assertEqual(fr["agreement_with_heuristic"], "declined_by_agent")


if __name__ == "__main__":
    unittest.main()

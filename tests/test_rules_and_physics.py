"""Unit tests for ASN/EDF regulatory rules (R1-R6), physics fixes (B1-B7), and ADRs D2/D3."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import unittest

import pandas as pd

from heatwave.forecaster import build_calendar_covariates
from heatwave.mcp_server import handle_rpc
from heatwave.physics import (
    PLANTS,
    ForecastStep,
    PowerOrder,
    evaluate_scheduled_plan,
    find_optimal_schedule,
)
from heatwave.registry import PLANT_REGISTRY, check_french_holidays
from heatwave.rules import (
    PLANT_KEY_TO_EDF_CENTRALE,
    check_cce_eligibility,
    check_maneuver_sobriety,
    compute_site_remit_ceiling_mw,
    deduplicate_remit_notices,
    is_epex_day_ahead,
    is_french_holiday,
    load_all_thermal_rules,
    load_fleet_units,
    requires_remit_umm,
    resolve_plant_rules,
    run_deterministic_critic,
    validate_site_commitment,
)


def _make_steps(
    start_iso: str,
    n: int,
    t_up: list[float],
    flow: float,
    prices: list[float] | None = None,
    air: float = 35.0,
) -> list[ForecastStep]:
    t0 = datetime.fromisoformat(start_iso.replace("Z", "+00:00"))
    out = []
    for k in range(n):
        ts = (t0 + timedelta(hours=k + 1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        p = prices[k] if prices else 250.0
        out.append(
            ForecastStep(
                step=k + 1,
                h=k + 1,
                temp_q10=t_up[k] - 0.3,
                temp_q50=t_up[k],
                temp_q90=t_up[k] + 0.3,
                flow_q10=flow * 0.95,
                flow_q50=flow,
                flow_q90=flow * 1.05,
                price_q50=p,
                air_temp_c=air,
                timestamp=ts,
            )
        )
    return out


class RegulatoryRulesAndPhysicsTests(unittest.TestCase):
    def test_catalog_loads_all_51_rules_57_units_and_9_river_plants(self) -> None:
        rules = load_all_thermal_rules()
        units = load_fleet_units()
        self.assertEqual(len(rules), 51)
        self.assertEqual(sum(len(v) for v in units.values()), 57)
        self.assertEqual(len(PLANT_KEY_TO_EDF_CENTRALE), 18)

        # ADR-D3: all 9 Tier-1 + Tier-2 river plants calibrated in both PLANTS and PLANT_REGISTRY
        expected_9 = {
            "golfech", "saint_laurent", "tricastin",
            "bugey", "cruas", "belleville", "dampierre", "chinon", "civaux",
        }
        self.assertTrue(expected_9.issubset(set(PLANTS.keys())))
        self.assertTrue(expected_9.issubset(set(PLANT_REGISTRY.keys())))
        for pk in expected_9:
            # UI compatibility invariant: max_downstream_temp_c must be a finite float for ui/js/app.js
            self.assertIsInstance(PLANTS[pk].max_downstream_temp_c, float)
            self.assertTrue(PLANT_REGISTRY[pk].physics_calibrated)

    def test_bug_b1_saint_laurent_loire_has_no_t_aval_cap(self) -> None:
        # ASN 2015-DC-0498: no T_aval cap; only ΔT <= 1.0 C daily mean
        res_summer = resolve_plant_rules("saint_laurent", "2026-07-15T12:00:00Z", t_up_c=27.8, flow_m3s=120.0)
        self.assertIsNone(res_summer.normal.max_t_down)
        self.assertEqual(res_summer.normal.max_delta_t.value, 1.0)
        self.assertEqual(res_summer.normal.max_delta_t.op, "<=")

        # Winter exception: T_amont < 15 C AND Q < 100 m3/s -> ΔT < 1.5 C
        res_winter = resolve_plant_rules("saint_laurent", "2026-01-15T12:00:00Z", t_up_c=8.0, flow_m3s=80.0)
        self.assertEqual(res_winter.normal.max_delta_t.value, 1.5)
        self.assertEqual(res_winter.normal.max_delta_t.op, "<")

        # Physics evaluation at T_up = 27.8 C, Q = 150 m3/s -> ΔT ~ 0.45 C <= 1.0 C -> ZERO legal breach!
        steps = _make_steps("2026-07-15T00:00:00Z", 24, [27.8] * 24, flow=150.0)
        ev = evaluate_scheduled_plan(
            0, steps, 94.0, 94.0, 0, 100.0, [], PLANTS["saint_laurent"], as_of_utc="2026-07-14T08:00:00Z"
        )
        self.assertFalse(any(pt.breach_q50 for pt in ev.trajectory))
        self.assertFalse(any(pt.breach_q90 for pt in ev.trajectory))
        self.assertLess(ev.risk_pct, 10)

    def test_bug_b2_golfech_seasonality_and_30c_cce(self) -> None:
        summer = resolve_plant_rules("golfech", "2022-07-18T12:00:00Z", t_up_c=27.0, flow_m3s=70.0)
        self.assertEqual(summer.normal.max_t_down.value, 28.0)
        self.assertEqual(summer.normal.max_t_down.op, "<")
        self.assertEqual(summer.normal.max_delta_t.value, 1.25)
        self.assertEqual(summer.normal.max_delta_t.op, "<")
        self.assertIsNotNone(summer.cce)
        self.assertEqual(summer.cce.max_t_down.value, 30.0)
        self.assertEqual(summer.cce.max_delta_t.value, 1.25)

        winter = resolve_plant_rules("golfech", "2022-11-15T12:00:00Z", t_up_c=12.0, flow_m3s=150.0)
        self.assertEqual(winter.normal.max_delta_t.value, 2.0)

    def test_bug_b3_and_adr_d2_moyen_24h_and_solar_trough_modulation(self) -> None:
        # Diurnal spike: 3 afternoon hours push hourly T_down > 28.0 C, while 24h mean stays ~27.1 C
        temps = [25.8] * 12 + [27.5, 27.6, 27.5] + [25.8] * 9
        steps_ok = _make_steps("2022-07-18T00:00:00Z", 24, temps, flow=110.0)
        ev_ok = evaluate_scheduled_plan(0, steps_ok, 94.0, 94.0, 0, 100.0, [], PLANTS["golfech"])
        self.assertTrue(any(pt.hourly_vigilance_q90 for pt in ev_ok.trajectory))
        self.assertFalse(any(pt.breach_q90 for pt in ev_ok.trajectory))

        # ADR-D2: Hot day with cheap midday solar EPEX (40 EUR) vs expensive evening peak (540 EUR)
        prices = [220, 200, 180, 180, 190, 220, 280, 320, 240, 120, 45, 40,
                  40, 45, 55, 90, 200, 380, 520, 540, 510, 440, 320, 250]
        hot_temps = [27.15] * 24
        steps_hot = _make_steps("2022-07-18T00:00:00Z", 24, hot_temps, flow=70.0, prices=prices, air=39.0)
        res = find_optimal_schedule(
            cur_idx=0,
            forecast=steps_hot,
            cur_elec_pct=94.0,
            cur_therm_pct=94.0,
            cur_delay_h=0,
            cur_target_pct=100.0,
            scheduled_orders=[],
            plant=PLANTS["golfech"],
            as_of_utc="2022-07-17T08:00:00Z",
        )
        solar_cands = [c for c in res["candidates"] if c.get("schedule_type") == "SOLAR_TROUGH_MODULATION"]
        self.assertTrue(len(solar_cands) >= 1, f"Expected solar-trough candidate, got {res['candidates']}")

    def test_bug_b4_remit_deduplication_causality_and_site_cap(self) -> None:
        as_of = "2022-07-18T10:00:00Z"
        notices = [
            # Version 1 superseded by version 2 (available 0 -> 1310 MW)
            {"remit_id": "R1", "version_num": 1, "status": "Active", "issued_at": "2022-07-10T08:00:00Z",
             "start_at": "2022-07-15T00:00:00Z", "end_at": "2022-07-25T00:00:00Z", "unit_name": "GOLFECH 1", "available_mw": 600.0},
            {"remit_id": "R1", "version_num": 2, "status": "Active", "issued_at": "2022-07-12T08:00:00Z",
             "start_at": "2022-07-15T00:00:00Z", "end_at": "2022-07-25T00:00:00Z", "unit_name": "GOLFECH 1", "available_mw": 0.0},
            # Cancelled notice must be ignored
            {"remit_id": "R2", "version_num": 1, "status": "Annulée", "issued_at": "2022-07-17T08:00:00Z",
             "start_at": "2022-07-18T00:00:00Z", "end_at": "2022-07-20T00:00:00Z", "unit_name": "GOLFECH 2", "available_mw": 0.0},
            # Future notice (issued after as_of) must be ignored causally
            {"remit_id": "R3", "version_num": 1, "status": "Active", "issued_at": "2022-07-18T12:00:00Z",
             "start_at": "2022-07-18T14:00:00Z", "end_at": "2022-07-20T00:00:00Z", "unit_name": "GOLFECH 2", "available_mw": 0.0},
        ]
        active = deduplicate_remit_notices(notices, as_of)
        self.assertEqual(len(active), 1)
        self.assertEqual(active[0]["remit_id"], "R1")
        self.assertEqual(active[0]["version_num"], 2)

        cap = compute_site_remit_ceiling_mw("golfech", notices, as_of)
        self.assertEqual(cap["installed_mw"], 2620.0)
        self.assertEqual(cap["available_mw"], 1310.0)

        # Halving available_mw_override halves Golfech ΔT
        steps = _make_steps("2022-07-18T10:00:00Z", 12, [26.0] * 12, flow=80.0)
        ev_full = evaluate_scheduled_plan(0, steps, 95.0, 95.0, 0, 100.0, [], PLANTS["golfech"])
        ev_half = evaluate_scheduled_plan(
            0, steps, 95.0, 95.0, 0, 100.0, [], PLANTS["golfech"], available_mw_override=1310.0
        )
        self.assertAlmostEqual(ev_half.max_dt_q90, ev_full.max_dt_q90 / 2.0, delta=0.08)

    def test_bug_b5_pwr_commitment_forbidden_zones_xenon_and_sobriety(self) -> None:
        # Golfech P_min = 260 MW per unit -> 150 MW is forbidden
        bad_g = validate_site_commitment("golfech", 150.0)
        self.assertFalse(bad_g["is_valid"])
        self.assertEqual(bad_g["snapped_mw"], 0.0)
        self.assertTrue(bad_g["triggers_xenon_lockout"])

        # Civaux N4 P_min = 370 MW (24.7%) -> 300 MW is forbidden (old 20% rule would miss this!)
        bad_c = validate_site_commitment("civaux", 300.0)
        self.assertFalse(bad_c["is_valid"])
        ok_c = validate_site_commitment("civaux", 400.0)
        self.assertTrue(ok_c["is_valid"])
        self.assertTrue(ok_c["triggers_xenon_lockout"])  # 1 of 2 units decoupled

        # Maneuver sobriety: 24h normal cooldown, 8h emergency override at risk >= 75%
        ok_norm, _ = check_maneuver_sobriety([10], 20, risk_pct=50)
        self.assertFalse(ok_norm)
        ok_emerg, _ = check_maneuver_sobriety([10], 20, risk_pct=80)
        self.assertTrue(ok_emerg)

    def test_bug_b6_exact_epex_1200_paris_gate_and_cce_eligibility(self) -> None:
        # Summer CEST = UTC+2 -> 12:00 Paris = 10:00 UTC on J-1 (2022-07-17)
        self.assertTrue(is_epex_day_ahead("2022-07-17T09:55:00Z", "2022-07-18T14:00:00Z"))
        self.assertFalse(is_epex_day_ahead("2022-07-17T10:05:00Z", "2022-07-18T14:00:00Z"))
        self.assertTrue(is_epex_day_ahead("2022-07-17T10:05:00Z", "2022-07-19T14:00:00Z"))

        # CCE blocked on relaxed grid, allowed when tight and CCE resolves breach
        ok_relaxed, _ = check_cce_eligibility(True, True, False, offline_nuclear_gw=10.0, peak_epex_eur=180.0, reserve_margin_gw=9.0)
        self.assertFalse(ok_relaxed)
        ok_tight, _ = check_cce_eligibility(True, True, False, offline_nuclear_gw=26.0, peak_epex_eur=520.0, reserve_margin_gw=3.2)
        self.assertTrue(ok_tight)
        self.assertTrue(requires_remit_umm(1310.0, 1100.0, duration_h=4))
        self.assertFalse(requires_remit_umm(1310.0, 1250.0, duration_h=4))

    def test_holidays_covariates_critic_gate_and_mcp_tool(self) -> None:
        self.assertTrue(is_french_holiday(date(2022, 7, 14)))  # Bastille Day
        self.assertTrue(is_french_holiday(date(2026, 8, 15)))  # Assumption
        self.assertTrue(is_french_holiday(date(2026, 5, 14)))  # Ascension 2026 (moveable)
        self.assertFalse(is_french_holiday(date(2022, 7, 18)))

        idx = pd.date_range("2022-07-13T00:00:00Z", periods=48, freq="1h", tz="UTC")
        cal = build_calendar_covariates(idx)
        self.assertEqual(cal.shape, (4, 48))
        self.assertGreater(cal[3].sum(), 20.0)  # July 14 flagged

        hits = check_french_holidays("2026-05-13T12:00:00Z", horizon_h=48)
        self.assertTrue(any(h["date"] == "2026-05-14" for h in hits))

        # Deterministic critic blocks missing HITL, ineligible CCE, forbidden P_min, and missing REMIT UMM
        reports = [{
            "plant_key": "golfech", "tier": 1, "installed_mw": 2620.0,
            "available_mw_after_remit": 1310.0, "cce_eligible": False, "cce_reason": "Grid relaxed",
        }]
        bad_presc = {
            "requires_human_approval": False,
            "plant_actions": [{
                "plant_key": "golfech", "action": "SCHEDULE_DAY_AHEAD_MODULATION",
                "recommended_power_pct": 5.0,  # 131 MW -> forbidden (<260 MW)
                "asn_derogation_prep": True,
                "remit_umm_draft": "",
            }],
        }
        crit = run_deterministic_critic("2022-07-18T09:30:00Z", reports, bad_presc)
        self.assertFalse(crit.passed)
        joined = " | ".join(crit.blocking_issues)
        self.assertIn("HITL_VIOLATION", joined)
        self.assertIn("INELIGIBLE_CCE_DEROGATION", joined)
        self.assertIn("FORBIDDEN_PWR_ZONE", joined)
        self.assertIn("MISSING_REMIT_UMM", joined)
        self.assertIn("MISSING_Q50_RANGE", joined)

        # MCP server automatically exposes Tool 6 evaluate_regulatory_compliance
        mcp_resp = handle_rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        tool_names = {t["name"] for t in mcp_resp["result"]["tools"]}
        self.assertIn("evaluate_regulatory_compliance", tool_names)


if __name__ == "__main__":
    unittest.main()

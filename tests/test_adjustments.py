"""Unit tests for deterministic forecast review adjustments (no double-shift, dynamic holidays)."""

from __future__ import annotations

from datetime import date
from pathlib import Path
import unittest

import pandas as pd

from heatwave.adjustments import (
    apply_demand_factor,
    apply_flow_shift,
    calendar_flags_for_horizon,
    day_type,
    estimate_upstream_flow_signal,
)
from heatwave.data_store import LocalSnapshotStore

ROOT = Path(__file__).resolve().parents[1]


class AdjustmentsTests(unittest.TestCase):
    def test_french_calendar_day_types(self) -> None:
        self.assertEqual(day_type(date(2026, 7, 14)), "public_holiday")   # Bastille Day (Tuesday)
        self.assertEqual(day_type(date(2026, 7, 13)), "bridge_day")       # Monday pont before Tuesday 14 Jul
        self.assertEqual(day_type(date(2026, 5, 14)), "public_holiday")   # Ascension Thursday 2026
        self.assertEqual(day_type(date(2026, 5, 15)), "bridge_day")       # Friday pont after Ascension
        self.assertEqual(day_type(date(2026, 7, 5)), "weekend")           # Sunday
        self.assertEqual(day_type(date(2026, 6, 24)), "working_day")      # Wednesday

    def test_dynamic_calendar_flags_detect_bastille_day_and_bridge_day(self) -> None:
        flags_jul05, meta_jul05 = calendar_flags_for_horizon("2026-07-05T06:00:00Z", horizon_h=72)
        self.assertFalse(meta_jul05["has_public_holiday"])
        self.assertIn("no_public_holiday_within_72h", flags_jul05)

        flags_jul13, meta_jul13 = calendar_flags_for_horizon("2026-07-13T06:00:00Z", horizon_h=72)
        self.assertTrue(meta_jul13["has_public_holiday"])
        self.assertTrue(meta_jul13["has_bridge_day"])
        self.assertTrue(any("2026-07-14" in f for f in flags_jul13))
        self.assertTrue(any("2026-07-13" in f for f in flags_jul13))

    def test_2026_07_05_loire_flow_prevents_double_shift(self) -> None:
        """Audit finding: on 2026-07-05 upstream moved -4.7% AND Timestral already implied ~-4.4%."""
        store = LocalSnapshotStore(root=ROOT)
        # Check exact residual computation when Timestral already predicts the ~-4.4% drop
        target_hist = store.get_upstream_flows(["K435001010"], "2026-07-01T00:00:00Z", "2026-07-05T00:00:00Z")["K435001010"]
        last_obs = float(target_hist.iloc[-1])
        already_lowered_fc = last_obs * (1.0 - 0.044)
        sig = estimate_upstream_flow_signal(store, already_lowered_fc, "2026-07-05T06:00:00Z")
        self.assertFalse(sig["supports_correction"], f"Double-shift should be blocked, got: {sig}")
        self.assertLess(abs(sig["uncaptured_residual_pct"]), 2.0)

        # Contrast: if Timestral had forecast flat (0% move), residual IS ~-4.7% and supports correction!
        sig_flat = estimate_upstream_flow_signal(store, last_obs, "2026-07-05T06:00:00Z")
        self.assertTrue(sig_flat["supports_correction"], f"Flat forecast should flag uncaptured drop: {sig_flat}")
        self.assertLess(sig_flat["uncaptured_residual_pct"], -3.0)

    def test_apply_flow_shift_decays_exponentially_past_flat_window(self) -> None:
        n = 72
        q = {"q10": [30.0] * n, "q50": [40.0] * n, "q90": [50.0] * n}
        shifted, info = apply_flow_shift(
            q,
            shift_pct=-10.0,
            supported_range={"from": -12.0, "to": -2.0},
            flat_hours=48,
            decay_tau_h=24.0,
        )
        self.assertTrue(info["applied"])
        # Flat -10% across hours 0..47
        self.assertAlmostEqual(shifted["q50"][0], 36.0, places=3)
        self.assertAlmostEqual(shifted["q50"][47], 36.0, places=3)
        # Decays smoothly back toward unshifted 40.0 after hour 48
        self.assertGreater(shifted["q50"][71], shifted["q50"][47])
        self.assertLess(shifted["q50"][71], 40.0)
        # Quantile ordering stays monotonic
        for i in range(n):
            self.assertLessEqual(shifted["q10"][i], shifted["q50"][i])
            self.assertLessEqual(shifted["q50"][i], shifted["q90"][i])

    def test_apply_demand_factor_bounds_and_min_hours(self) -> None:
        ts = pd.date_range("2026-07-13T07:00:00Z", periods=48, freq="1h", tz="UTC")
        q = {"q10": [45000.0] * 48, "q50": [50000.0] * 48, "q90": [55000.0] * 48}
        out, info = apply_demand_factor(ts, q, "2026-07-14", 0.90, ratio_min=0.86, ratio_max=0.95)
        self.assertTrue(info["applied"])
        # Only Europe/Paris 2026-07-14 hours changed
        paris_days = [t.tz_convert("Europe/Paris").strftime("%Y-%m-%d") for t in ts]
        for i, d in enumerate(paris_days):
            expected = 45000.0 if d == "2026-07-14" else 50000.0
            self.assertAlmostEqual(out["q50"][i], expected, places=1)

        # Out-of-bounds factor rejected with ValueError
        with self.assertRaises(ValueError):
            apply_demand_factor(ts, q, "2026-07-14", 0.50, ratio_min=0.86, ratio_max=0.95)


if __name__ == "__main__":
    unittest.main()

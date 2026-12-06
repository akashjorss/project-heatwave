"""Strict causality and leakage regression tests for Project Heatwave.

Uses future-perturbation invariance: shifting any historical observation at timestamp >= origin_utc
by +5000 must leave causal context arrays, weather covariate arrays, snapshot queries, REMIT notice
sets, and historical holiday ratio estimates bit-identical.
"""

from __future__ import annotations

from pathlib import Path
import re
import unittest

import numpy as np
import pandas as pd

from heatwave.adjustments import estimate_calendar_demand_effect
from heatwave.data_store import LocalSnapshotStore
from heatwave.forecaster import (
    build_causal_series_context,
    build_causal_weather_cov,
    forward_fill_only,
)

ROOT = Path(__file__).resolve().parents[1]


class CausalityTests(unittest.TestCase):
    def test_forward_fill_never_leaks_future_values_backward(self) -> None:
        arr = np.array([np.nan, np.nan, 21.0, np.nan, 25.0], dtype=np.float32)
        out = forward_fill_only(arr)
        self.assertTrue(np.isnan(out[0]))
        self.assertTrue(np.isnan(out[1]))
        self.assertEqual(float(out[2]), 21.0)
        self.assertEqual(float(out[3]), 21.0)
        self.assertEqual(float(out[4]), 25.0)

    def test_series_context_is_strictly_invariant_to_future_perturbation(self) -> None:
        idx = pd.date_range("2026-06-20T00:00:00Z", periods=120, freq="1h", tz="UTC")
        base = pd.Series(np.linspace(18.0, 28.0, len(idx)), index=idx)
        perturbed = base.copy()
        origin = pd.Timestamp("2026-06-23T06:00:00Z")
        perturbed.loc[perturbed.index >= origin] += 5000.0

        c_base = build_causal_series_context(base, origin, context_steps=48, freq="1h")
        c_pert = build_causal_series_context(perturbed, origin, context_steps=48, freq="1h")
        np.testing.assert_array_equal(c_base, c_pert)
        # Origin value itself MUST be excluded (< origin, not <= origin)
        self.assertAlmostEqual(float(c_base[-1]), float(base.loc[origin - pd.Timedelta(hours=1)]), places=5)

    def test_weather_cov_never_leaks_observed_values_past_origin(self) -> None:
        idx = pd.date_range("2026-06-20T00:00:00Z", periods=120, freq="1h", tz="UTC")
        origin = pd.Timestamp("2026-06-23T06:00:00Z")
        hist = pd.Series(np.linspace(15.0, 35.0, len(idx)), index=idx)
        hist_pert = hist.copy()
        hist_pert.loc[hist_pert.index >= origin] += 5000.0

        fc_idx = pd.date_range(origin, periods=24, freq="1h", tz="UTC")
        fc = pd.Series(np.linspace(22.0, 30.0, len(fc_idx)), index=fc_idx)

        cov_base = build_causal_weather_cov(hist, fc, origin, context_steps=48, horizon_steps=24, freq="1h")
        cov_pert = build_causal_weather_cov(hist_pert, fc, origin, context_steps=48, horizon_steps=24, freq="1h")
        self.assertIsNotNone(cov_base)
        self.assertIsNotNone(cov_pert)
        np.testing.assert_array_equal(cov_base, cov_pert)
        # Missing past prefix must NOT be backfilled from future forecast!
        hist_nan = pd.Series(np.nan, index=idx)
        hist_nan.iloc[50:] = 20.0
        cov_nan = build_causal_weather_cov(hist_nan, fc, origin, context_steps=48, horizon_steps=24, freq="1h")
        self.assertIsNotNone(cov_nan)
        self.assertTrue(np.isnan(cov_nan[0]))

    def test_local_snapshot_store_slices_strictly_before_end_and_dedups_remit(self) -> None:
        store = LocalSnapshotStore(root=ROOT)
        asof = pd.Timestamp("2026-06-24T06:00:00Z")
        rt = store.get_river_temp("04051850", asof - pd.Timedelta(hours=72), asof)
        self.assertFalse(rt.empty)
        self.assertTrue((rt.index < asof).all(), "Observed river temp must be strictly < as_of_utc")

        notices = store.get_remit_notices(asof)
        self.assertTrue(len(notices) > 0)
        ids = [n["identifiant"] for n in notices]
        self.assertEqual(len(ids), len(set(ids)), "REMIT notices must be deduplicated by identifiant")
        for n in notices:
            self.assertLessEqual(n["_pub"], asof, f"Future REMIT notice leaked: {n['identifiant']} pub={n['_pub']}")
            self.assertNotIn(n["status"], ("Annulée", "Supprimée"))

    def test_calendar_demand_estimator_excludes_recent_and_future_days(self) -> None:
        store = LocalSnapshotStore(root=ROOT)
        asof = "2026-07-13T06:00:00Z"
        eff_base = estimate_calendar_demand_effect(store, "2026-07-14", asof)
        self.assertEqual(eff_base["day_type"], "public_holiday")
        # All cited historical examples must be strictly <= as_of - 8 days
        cutoff = (pd.Timestamp(asof) - pd.Timedelta(days=8)).date()
        for ex in eff_base.get("examples") or []:
            self.assertLessEqual(pd.Timestamp(ex["date"]).date(), cutoff)

    def test_eval_scripts_and_tools_do_not_contain_leaked_covariates_or_naive_sql(self) -> None:
        for rel in ("scripts/check_timestral_reliability.py", "scripts/backtest.py"):
            txt = (ROOT / rel).read_text(encoding="utf-8")
            self.assertNotRegex(
                txt,
                r"JSONExtract[^(]*\(\s*payload\s*,\s*'shortwave_radiation'\s*\)",
                f"{rel} must not extract observed shortwave_radiation as a future covariate",
            )
            self.assertNotIn("_ffill_bfill", txt, f"{rel} must not use bidirectional backfill")

        tools_txt = (ROOT / "heatwave/tools.py").read_text(encoding="utf-8")
        self.assertNotIn("JSONExtractFloat", tools_txt, "heatwave/tools.py must use Nullable(Float64)")
        for i, line in enumerate(tools_txt.splitlines(), 1):
            if "FROM source_records" in line:
                self.assertIn("FINAL", line, f"heatwave/tools.py:{i} missing FINAL deduplication")


if __name__ == "__main__":
    unittest.main()

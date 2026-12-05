import unittest

from heatwave.physics_mcp_server import evaluate_plant_schedules, list_supported_plants


def forecast_steps(count=4):
    return [
        {
            "step": step,
            "h": step,
            "temp_q10": 20.0,
            "temp_q50": 21.0,
            "temp_q90": 22.0,
            "flow_q10": 500.0,
            "flow_q50": 550.0,
            "flow_q90": 600.0,
            "price_q50": 50.0,
            "air_temp_c": 20.0,
        }
        for step in range(1, count + 1)
    ]


def evaluate(**overrides):
    arguments = {
        "plant_key": "golfech",
        "forecast_steps": forecast_steps(),
        "cur_idx": 0,
        "cur_elec_pct": 85.0,
        "cur_therm_pct": 85.0,
        "cur_delay_h": 0,
        "cur_target_pct": 85.0,
    }
    arguments.update(overrides)
    return evaluate_plant_schedules(**arguments)


class PhysicsMcpServerTests(unittest.TestCase):
    def test_lists_engine_plant_models(self):
        plants = list_supported_plants()

        self.assertIn("golfech", {plant["key"] for plant in plants})
        self.assertTrue(all("min_site_continuous_pct" in plant for plant in plants))

    def test_evaluates_candidates_without_enabling_execution(self):
        result = evaluate()

        self.assertEqual(result["plant"], "CNPE Golfech")
        self.assertIn("recommended", result)
        self.assertEqual(len(result["recommended_trajectory"]), 4)
        self.assertTrue(result["requires_human_approval"])
        self.assertFalse(result["execution_enabled"])

    def test_rejects_unknown_plant(self):
        with self.assertRaisesRegex(ValueError, "Plant key inconnu"):
            evaluate(plant_key="unknown")

    def test_rejects_misordered_temperature_quantiles(self):
        steps = forecast_steps()
        steps[0]["temp_q10"] = 23.0
        with self.assertRaisesRegex(ValueError, "quantiles de température"):
            evaluate(forecast_steps=steps)

    def test_rejects_subminimum_nonzero_scheduled_target(self):
        orders = [{"exec_h": 3, "target_pct": 1.0, "booked_at_h": 0}]
        with self.assertRaisesRegex(ValueError, "minimum continu"):
            evaluate(scheduled_orders=orders)


if __name__ == "__main__":
    unittest.main()

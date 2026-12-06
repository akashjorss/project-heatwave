"""MCP tools exposing the deterministic Project Heatwave physics engine."""

from __future__ import annotations

from dataclasses import asdict
import math
from typing import Any
from typing_extensions import NotRequired, TypedDict

from mcp.server.fastmcp import FastMCP

from heatwave.physics import ForecastStep, PLANTS, PowerOrder, find_optimal_schedule

mcp = FastMCP("project-heatwave-physics")


class ForecastStepInput(TypedDict):
    step: int
    h: int
    temp_q10: float
    temp_q50: float
    temp_q90: float
    flow_q10: float
    flow_q50: float
    flow_q90: float
    price_q50: float
    air_temp_c: float
    price_q10: NotRequired[float | None]
    price_q90: NotRequired[float | None]
    timestamp: NotRequired[str | None]


class PowerOrderInput(TypedDict):
    exec_h: int
    target_pct: float
    booked_at_h: int
    source: NotRequired[str]


def _finite_number(value: object, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field_name} doit être numérique.")
    if not math.isfinite(value):
        raise ValueError(f"{field_name} doit être une valeur finie.")
    return float(value)


def _validate_percent(value: float, field_name: str, min_site_pct: float | None = None) -> None:
    if not 0.0 <= value <= 100.0:
        raise ValueError(f"{field_name} doit être compris entre 0 et 100.")
    if min_site_pct is not None and 0.0 < value < min_site_pct:
        raise ValueError(
            f"{field_name} doit être égal à 0 ou supérieur/égal au minimum "
            f"continu du site ({min_site_pct} %)."
        )


def _forecast_models(steps: list[ForecastStepInput]) -> list[ForecastStep]:
    if not steps:
        raise ValueError("forecast_steps doit contenir au moins une heure de prévision.")

    required_fields = {
        "step",
        "h",
        "temp_q10",
        "temp_q50",
        "temp_q90",
        "flow_q10",
        "flow_q50",
        "flow_q90",
        "price_q50",
        "air_temp_c",
    }
    forecasts = []
    previous_h: int | None = None
    for index, step in enumerate(steps, start=1):
        missing_fields = required_fields - step.keys()
        if missing_fields:
            raise ValueError(
                f"forecast_steps[{index - 1}] incomplet: "
                f"{', '.join(sorted(missing_fields))}."
            )
        if isinstance(step["step"], bool) or step["step"] != index:
            raise ValueError("Les champs step doivent être contigus et commencer à 1.")
        if isinstance(step["h"], bool) or not isinstance(step["h"], int):
            raise ValueError(f"forecast_steps[{index - 1}].h doit être un entier.")
        if previous_h is not None and step["h"] <= previous_h:
            raise ValueError("Les heures h des prévisions doivent être strictement croissantes.")
        previous_h = step["h"]

        numeric_values = {
            field_name: _finite_number(step[field_name], f"forecast_steps[{index - 1}].{field_name}")
            for field_name in required_fields - {"step", "h"}
        }
        for optional_field in ("price_q10", "price_q90"):
            value = step.get(optional_field)
            if value is not None:
                numeric_values[optional_field] = _finite_number(
                    value, f"forecast_steps[{index - 1}].{optional_field}"
                )
        timestamp = step.get("timestamp")
        if timestamp is not None and not isinstance(timestamp, str):
            raise ValueError(f"forecast_steps[{index - 1}].timestamp doit être une chaîne.")

        if not (
            numeric_values["temp_q10"]
            <= numeric_values["temp_q50"]
            <= numeric_values["temp_q90"]
        ):
            raise ValueError("Les quantiles de température doivent respecter q10 <= q50 <= q90.")
        if not (
            0.0 < numeric_values["flow_q10"]
            <= numeric_values["flow_q50"]
            <= numeric_values["flow_q90"]
        ):
            raise ValueError("Les quantiles de débit doivent être positifs et respecter q10 <= q50 <= q90.")
        if "price_q10" in numeric_values and numeric_values["price_q10"] > numeric_values["price_q50"]:
            raise ValueError("Le quantile de prix q10 ne peut pas dépasser q50.")
        if "price_q90" in numeric_values and numeric_values["price_q50"] > numeric_values["price_q90"]:
            raise ValueError("Le quantile de prix q90 ne peut pas être inférieur à q50.")

        forecasts.append(ForecastStep(
            step=step["step"],
            h=step["h"],
            temp_q10=numeric_values["temp_q10"],
            temp_q50=numeric_values["temp_q50"],
            temp_q90=numeric_values["temp_q90"],
            flow_q10=numeric_values["flow_q10"],
            flow_q50=numeric_values["flow_q50"],
            flow_q90=numeric_values["flow_q90"],
            price_q50=numeric_values["price_q50"],
            air_temp_c=numeric_values["air_temp_c"],
            price_q10=numeric_values.get("price_q10"),
            price_q90=numeric_values.get("price_q90"),
            timestamp=timestamp,
        ))
    return forecasts


def _power_orders(
    orders: list[PowerOrderInput] | None,
    min_site_pct: float,
) -> list[PowerOrder]:
    power_orders = []
    for index, order in enumerate(orders or []):
        required_fields = {"exec_h", "target_pct", "booked_at_h"}
        missing_fields = required_fields - order.keys()
        if missing_fields:
            raise ValueError(
                f"scheduled_orders[{index}] incomplet: {', '.join(sorted(missing_fields))}."
            )
        for field_name in ("exec_h", "booked_at_h"):
            if isinstance(order[field_name], bool) or not isinstance(order[field_name], int):
                raise ValueError(f"scheduled_orders[{index}].{field_name} doit être un entier.")
        target_pct = _finite_number(order["target_pct"], f"scheduled_orders[{index}].target_pct")
        _validate_percent(target_pct, f"scheduled_orders[{index}].target_pct", min_site_pct)
        source = order.get("source", "Agent")
        if not isinstance(source, str):
            raise ValueError(f"scheduled_orders[{index}].source doit être une chaîne.")
        power_orders.append(PowerOrder(
            exec_h=order["exec_h"],
            target_pct=target_pct,
            booked_at_h=order["booked_at_h"],
            source=source,
        ))
    return power_orders


@mcp.tool()
def list_supported_plants() -> list[dict[str, Any]]:
    """List plant models and built-in physical/regulatory parameters supported by this engine."""
    plants = []
    for plant in PLANTS.values():
        plant_data = asdict(plant)
        plant_data["min_site_continuous_pct"] = plant.min_site_continuous_pct
        plants.append(plant_data)
    return plants


@mcp.tool()
def evaluate_plant_schedules(
    plant_key: str,
    forecast_steps: list[ForecastStepInput],
    cur_idx: int,
    cur_elec_pct: float,
    cur_therm_pct: float,
    cur_delay_h: int,
    cur_target_pct: float,
    scheduled_orders: list[PowerOrderInput] | None = None,
    max_acceptable_risk_pct: int = 22,
) -> dict[str, Any]:
    """Evaluate power schedule candidates; this tool never issues or executes a setpoint."""
    if plant_key not in PLANTS:
        raise ValueError(
            f"Plant key inconnu: {plant_key!r}. Clés prises en charge: {', '.join(PLANTS)}."
        )
    plant = PLANTS[plant_key]
    if isinstance(cur_idx, bool) or not isinstance(cur_idx, int) or cur_idx < 0:
        raise ValueError("cur_idx doit être un entier positif ou nul.")
    if isinstance(cur_delay_h, bool) or not isinstance(cur_delay_h, int) or cur_delay_h < 0:
        raise ValueError("cur_delay_h doit être un entier positif ou nul.")
    if (
        isinstance(max_acceptable_risk_pct, bool)
        or not isinstance(max_acceptable_risk_pct, int)
        or not 0 <= max_acceptable_risk_pct <= 100
    ):
        raise ValueError("max_acceptable_risk_pct doit être un entier entre 0 et 100.")

    current_elec = _finite_number(cur_elec_pct, "cur_elec_pct")
    current_therm = _finite_number(cur_therm_pct, "cur_therm_pct")
    current_target = _finite_number(cur_target_pct, "cur_target_pct")
    _validate_percent(current_elec, "cur_elec_pct")
    _validate_percent(current_therm, "cur_therm_pct")
    _validate_percent(current_target, "cur_target_pct", plant.min_site_continuous_pct)

    forecast = _forecast_models(forecast_steps)
    orders = _power_orders(scheduled_orders, plant.min_site_continuous_pct)
    result = find_optimal_schedule(
        cur_idx=cur_idx,
        forecast=forecast,
        cur_elec_pct=current_elec,
        cur_therm_pct=current_therm,
        cur_delay_h=cur_delay_h,
        cur_target_pct=current_target,
        scheduled_orders=orders,
        plant=plant,
        max_acceptable_risk_pct=max_acceptable_risk_pct,
    )
    return {
        **result,
        "requires_human_approval": True,
        "execution_enabled": False,
        "model_notice": (
            "Résultats issus des paramètres intégrés dans heatwave.physics.PLANTS. "
            "Les règles YAML de démonstration ne sont pas interprétées par ce moteur."
        ),
    }


def main() -> None:
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()

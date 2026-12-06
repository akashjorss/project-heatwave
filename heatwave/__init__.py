"""Project Heatwave core package: river/reactor physics, ASN regulatory rules, and forecasting."""

from heatwave.data_store import get_data_store
from heatwave.physics import (
    PLANTS,
    PlantSpec,
    PowerOrder,
    ScheduleEvaluation,
    compute_carnot_max_pct,
    compute_delta_t,
    evaluate_scheduled_plan,
    find_max_compliant_setpoint,
    find_optimal_schedule,
    simulate_plant_counterfactual,
    step_reactor_dynamics,
)
from heatwave.rules import (
    DeterministicCriticResult,
    ResolvedPlantRules,
    check_cce_eligibility,
    check_maneuver_sobriety,
    compute_site_remit_ceiling_mw,
    deduplicate_remit_notices,
    is_epex_day_ahead,
    is_french_holiday,
    requires_remit_umm,
    resolve_plant_rules,
    run_deterministic_critic,
    validate_site_commitment,
)
from heatwave.state import StateStore

__all__ = [
    "DeterministicCriticResult",
    "PLANTS",
    "PlantSpec",
    "PowerOrder",
    "ResolvedPlantRules",
    "ScheduleEvaluation",
    "StateStore",
    "check_cce_eligibility",
    "check_maneuver_sobriety",
    "compute_carnot_max_pct",
    "compute_delta_t",
    "compute_site_remit_ceiling_mw",
    "deduplicate_remit_notices",
    "evaluate_scheduled_plan",
    "find_max_compliant_setpoint",
    "find_optimal_schedule",
    "get_data_store",
    "is_epex_day_ahead",
    "is_french_holiday",
    "requires_remit_umm",
    "resolve_plant_rules",
    "run_deterministic_critic",
    "simulate_plant_counterfactual",
    "step_reactor_dynamics",
    "validate_site_commitment",
]

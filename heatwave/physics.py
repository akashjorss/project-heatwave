"""Deterministic nuclear power plant, river thermal rejection, and market physics engine.

Bridges Timestral upstream probabilistic forecasts (T_up, flow Q, air temp, EPEX SPOT)
with regulated downstream river temperature (T_down, delta_T) and Day-Ahead vs. Intraday
market economics. Designed to be called directly as a deterministic tool by Mistral Large 4
agents so the LLM never hallucinates thermodynamics.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import math
from typing import Any, Sequence


@dataclass(frozen=True)
class PlantSpec:
    """Physical and regulatory parameters for a French river-cooled nuclear power plant."""

    key: str
    name: str
    river: str
    cooling_type: str  # "closed_tower" | "open_circuit"
    units: int
    max_power_mw: float
    min_unit_pct: float  # ~20% Pn per active unit
    max_downstream_temp_c: float
    max_delta_t_c: float
    vigilance_flow_m3s: float
    thermal_coeff_k: float
    min_flow_clamp_m3s: float = 35.0
    tower_air_threshold_c: float = 33.0
    tower_air_penalty_per_c: float = 0.012
    ramp_down_pct_per_h: float = 25.0  # REP load-following (~0.42% Pn/min)
    ramp_up_pct_per_h: float = 6.5  # IPG-constrained ramp-up
    dispatch_delay_h: int = 1
    day_ahead_notice_h: int = 12
    thermal_lag_tau_h: float = 2.0
    intraday_imbalance_factor: float = 0.55
    asn_breach_fine_eur_per_h: float = 185_000.0
    temp_station_id: str = ""
    flow_station_id: str = ""
    lat: float = 0.0
    lon: float = 0.0
    exceptional_max_downstream_c: float | None = None
    low_flow_delta_t_threshold_m3s: float | None = None
    low_flow_max_delta_t_c: float | None = None
    # False when the plant's rules only limit the river heating (delta_T) and set no
    # absolute downstream temperature; max_downstream_temp_c is then not enforced.
    downstream_cap_applies: bool = True
    # "upstream": the temperature series is T_up and delta_T is added to get T_down.
    # "downstream": the station sits below the outfall, so the series already is T_down.
    temp_station_position: str = "upstream"

    @property
    def min_site_continuous_pct(self) -> float:
        """Lowest stable non-zero site power (%): 1 unit at min technical load, others offline."""
        return round(self.min_unit_pct / max(1, self.units), 1)

    def max_delta_t_for_flow(self, flow_m3s: float) -> float:
        if (
            self.low_flow_delta_t_threshold_m3s is not None
            and self.low_flow_max_delta_t_c is not None
            and flow_m3s < self.low_flow_delta_t_threshold_m3s
        ):
            return self.low_flow_max_delta_t_c
        return self.max_delta_t_c


# Reference calibrations for the 3 Tier-1 main-river French CNPEs
PLANTS: dict[str, PlantSpec] = {
    "golfech": PlantSpec(
        key="golfech",
        name="CNPE Golfech",
        river="Garonne",
        cooling_type="closed_tower",
        units=2,
        max_power_mw=2620.0,  # 2 x 1310 MW (P'4)
        min_unit_pct=20.0,
        max_downstream_temp_c=28.0,
        max_delta_t_c=1.25,
        vigilance_flow_m3s=85.0,
        thermal_coeff_k=0.0318,
        min_flow_clamp_m3s=35.0,
        temp_station_id="05152000",
        flow_station_id="O614001001",
        lat=44.106,
        lon=0.845,
        exceptional_max_downstream_c=29.0,
    ),
    "saint_laurent": PlantSpec(
        key="saint_laurent",
        name="CNPE Saint-Laurent-des-Eaux",
        river="Loire",
        cooling_type="closed_tower",
        units=2,
        max_power_mw=1830.0,  # 2 x 915 MW (CP2)
        min_unit_pct=20.0,
        # EDF open data (edf_thermal_limits) lists no downstream temperature cap for
        # Saint-Laurent, only the heating limit below; the value is kept for callers that
        # expect a number and is switched off by downstream_cap_applies=False.
        max_downstream_temp_c=28.0,
        max_delta_t_c=1.0,
        vigilance_flow_m3s=80.0,
        # 15.8 / 1830: both units at full output heat the Loire by 15.8 / Q degC. Calibrated on
        # the peak heating EDF reported for 2025 (0.574 degC, at 27.5 m3/s at Orleans), the same
        # calibration as twin/data/model.json. The earlier 0.035 gave about 2 degC at 34 m3/s,
        # above the 1 degC limit on 111 of 122 days of June to September 2026, a summer in which
        # EDF published no environmental outage notice for this plant.
        thermal_coeff_k=0.00863,
        min_flow_clamp_m3s=15.0,  # Orleans fell to 22 m3/s in summer 2026
        temp_station_id="04051850",
        flow_station_id="K435001010",
        lat=47.720,
        lon=1.577,
        exceptional_max_downstream_c=29.0,
        downstream_cap_applies=False,
        temp_station_position="downstream",  # Muides-sur-Loire is about 7 km below the plant
    ),
    "tricastin": PlantSpec(
        key="tricastin",
        name="CNPE Tricastin",
        river="Rhône (Canal de Donzère-Mondragon)",
        cooling_type="open_circuit",
        units=4,
        max_power_mw=3660.0,  # 4 x 915 MW (CP1)
        min_unit_pct=20.0,
        max_downstream_temp_c=28.0,
        max_delta_t_c=4.0,  # Official EDF rule: <= 4 C if Q >= 480 m3/s
        vigilance_flow_m3s=480.0,
        thermal_coeff_k=0.42,  # Open-circuit direct condenser rejection (calibrated for Rhône canal)
        min_flow_clamp_m3s=250.0,
        tower_air_penalty_per_c=0.0,  # Open circuit: no evaporative cooling tower air-temp penalty
        temp_station_id="06121500",
        flow_station_id="V453001002",
        lat=44.329,
        lon=4.732,
        exceptional_max_downstream_c=29.0,
        low_flow_delta_t_threshold_m3s=480.0,
        low_flow_max_delta_t_c=6.0,  # Official EDF rule: <= 6 C if Q < 480 m3/s
    ),
}


@dataclass(frozen=True)
class PowerOrder:
    """Scheduled power setpoint change."""

    exec_h: int
    target_pct: float
    booked_at_h: int
    source: str = "Agent"

    @property
    def lead_hours(self) -> int:
        return self.exec_h - self.booked_at_h

    def is_day_ahead(self, plant: PlantSpec) -> bool:
        return self.lead_hours >= plant.day_ahead_notice_h


@dataclass
class ForecastStep:
    """Single hourly probabilistic upstream forecast step passed to the physics engine."""

    step: int  # 1..H
    h: int  # absolute hour index
    temp_q10: float
    temp_q50: float
    temp_q90: float
    flow_q10: float
    flow_q50: float
    flow_q90: float
    price_q50: float
    air_temp_c: float
    price_q10: float | None = None
    price_q90: float | None = None
    timestamp: str | None = None


@dataclass
class TrajectoryPoint:
    step: int
    h: int
    p_elec_pct: float
    p_therm_pct: float
    max_cap_pct: float
    active_target_pct: float
    t_down_q50: float
    t_down_q90: float
    delta_t_q50: float
    delta_t_q90: float
    breach_q50: bool
    breach_q90: bool


@dataclass
class ScheduleEvaluation:
    """Full physical, regulatory, and economic evaluation of a candidate power schedule."""

    label: str
    power_pct: float
    lead_hours: int
    is_day_ahead: bool
    max_t_down_q50: float
    max_t_down_q90: float
    max_dt_q90: float
    peak_step: int
    first_risk_step: int | None
    risk_pct: int
    total_elec_mwh: float
    lost_mwh: float
    lost_revenue_eur: float
    intraday_penalty_eur: float
    total_cost_eur: float
    trajectory: list[TrajectoryPoint] = field(default_factory=list)

    def to_summary_dict(self) -> dict[str, Any]:
        return {
            "label": self.label,
            "power_pct": self.power_pct,
            "lead_hours": self.lead_hours,
            "is_day_ahead": self.is_day_ahead,
            "max_t_down_q50_c": round(self.max_t_down_q50, 2),
            "max_t_down_q90_c": round(self.max_t_down_q90, 2),
            "max_delta_t_q90_c": round(self.max_dt_q90, 2),
            "peak_step_h": self.peak_step,
            "first_risk_step_h": self.first_risk_step,
            "asn_risk_pct": self.risk_pct,
            "total_elec_mwh": round(self.total_elec_mwh, 1),
            "lost_mwh": round(self.lost_mwh, 1),
            "lost_revenue_eur": round(self.lost_revenue_eur, 0),
            "intraday_penalty_eur": round(self.intraday_penalty_eur, 0),
            "total_cost_eur": round(self.total_cost_eur, 0),
        }


def compute_carnot_max_pct(water_temp_c: float, air_temp_c: float) -> float:
    """Summer Carnot condenser-vacuum derating + 1.5% RTE 50 Hz frequency reserve."""
    derate = 1.5 + max(0.0, water_temp_c - 15.0) * 0.22 + max(0.0, air_temp_c - 20.0) * 0.08
    return round(max(92.0, min(100.0, 100.0 - derate)), 1)


def compute_delta_t(
    power_therm_pct: float,
    flow_m3s: float,
    air_temp_c: float,
    plant: PlantSpec,
) -> float:
    """Compute downstream river temperature rise delta_T (deg C) from thermal power & flow."""
    p_mw = (max(0.0, power_therm_pct) / 100.0) * plant.max_power_mw
    air_factor = 1.0 + max(0.0, air_temp_c - plant.tower_air_threshold_c) * plant.tower_air_penalty_per_c
    return (plant.thermal_coeff_k * p_mw * air_factor) / max(plant.min_flow_clamp_m3s, flow_m3s)


def step_reactor_dynamics(
    p_elec: float,
    p_therm: float,
    target_pct: float,
    delay_rem: int,
    max_cap_pct: float,
    plant: PlantSpec,
) -> tuple[float, float, int]:
    """Advance reactor electrical output and first-order thermal rejection inertia by 1 hour."""
    eff_target = min(target_pct, max_cap_pct)
    next_delay = delay_rem
    next_elec = min(p_elec, max_cap_pct)

    if next_delay > 0:
        next_delay -= 1
    else:
        diff = eff_target - next_elec
        rate = plant.ramp_down_pct_per_h if diff < 0 else plant.ramp_up_pct_per_h
        if abs(diff) <= rate:
            next_elec = eff_target
        else:
            next_elec = next_elec + math.copysign(rate, diff)

    alpha = 1.0 - math.exp(-1.0 / plant.thermal_lag_tau_h)
    next_therm = p_therm + alpha * (next_elec - p_therm)
    return next_elec, next_therm, next_delay


def merge_order_into_schedule(
    existing_orders: Sequence[PowerOrder],
    new_order: PowerOrder,
) -> list[PowerOrder]:
    """Replace any scheduled orders at or after new_order.exec_h."""
    kept = [o for o in existing_orders if o.exec_h < new_order.exec_h]
    kept.append(new_order)
    kept.sort(key=lambda o: o.exec_h)
    return kept


def evaluate_scheduled_plan(
    cur_idx: int,
    forecast: Sequence[ForecastStep],
    cur_elec_pct: float,
    cur_therm_pct: float,
    cur_delay_h: int,
    cur_target_pct: float,
    orders: Sequence[PowerOrder],
    plant: PlantSpec,
    label: str = "Schedule",
    power_pct: float | None = None,
    lead_hours: int = 0,
) -> ScheduleEvaluation:
    """Roll out reactor dynamics, downstream T_down cones, ASN risk, and market costs."""
    sorted_orders = sorted((o for o in orders if o.exec_h >= cur_idx), key=lambda o: o.exec_h)

    p_elec = cur_elec_pct
    p_therm = cur_therm_pct
    delay_rem = cur_delay_h
    active_target = cur_target_pct
    intraday_debt_h = 0
    committed_pct = cur_target_pct
    intraday_pen_eur = 0.0

    # Apply immediate order at cur_idx if present
    for o in sorted_orders:
        if o.exec_h == cur_idx:
            if o.target_pct < active_target and o.lead_hours < plant.day_ahead_notice_h:
                committed_pct = max(committed_pct, active_target)
                intraday_debt_h = max(intraday_debt_h, plant.day_ahead_notice_h - o.lead_hours)
            if o.target_pct != active_target:
                delay_rem = plant.dispatch_delay_h
            active_target = o.target_pct

    traj: list[TrajectoryPoint] = []
    max_t_down_q50 = 0.0
    max_t_down_q90 = 0.0
    max_dt_q90 = 0.0
    peak_step = 1
    first_risk_step: int | None = None
    max_step_prob = 0.0
    total_elec_mwh = 0.0
    max_avail_mwh = 0.0
    lost_revenue_eur = 0.0

    for f in forecast:
        sim_h = cur_idx + f.step
        cap = compute_carnot_max_pct(f.temp_q50, f.air_temp_c)

        for o in sorted_orders:
            if o.exec_h == sim_h:
                if o.target_pct < active_target and o.lead_hours < plant.day_ahead_notice_h:
                    committed_pct = min(cap, active_target)
                    intraday_debt_h = max(intraday_debt_h, plant.day_ahead_notice_h - o.lead_hours)
                if o.target_pct != active_target:
                    delay_rem = plant.dispatch_delay_h
                active_target = o.target_pct

        p_elec, p_therm, delay_rem = step_reactor_dynamics(
            p_elec, p_therm, active_target, delay_rem, cap, plant
        )

        if intraday_debt_h > 0:
            intraday_debt_h -= 1
            shortfall_mw = (max(0.0, min(committed_pct, cap) - p_elec) / 100.0) * plant.max_power_mw
            intraday_pen_eur += shortfall_mw * f.price_q50 * plant.intraday_imbalance_factor

        # A downstream station already measures the heated river, so delta_T is not added again.
        station_downstream = plant.temp_station_position == "downstream"

        # Median downstream temperature (T_up_q50 + delta_T at Q_q50)
        dt_q50 = compute_delta_t(p_therm, f.flow_q50, f.air_temp_c, plant)
        t_down_q50 = f.temp_q50 if station_downstream else f.temp_q50 + dt_q50

        # Conservative tail downstream temperature (T_up_q90 + delta_T at Q_q10)
        dt_q90 = compute_delta_t(p_therm, f.flow_q10, f.air_temp_c, plant)
        t_down_q90 = f.temp_q90 if station_downstream else f.temp_q90 + dt_q90

        dt_limit = plant.max_delta_t_for_flow(f.flow_q10)
        cap_on = plant.downstream_cap_applies
        breach_q50 = (cap_on and t_down_q50 > plant.max_downstream_temp_c) or (dt_q50 > dt_limit)
        breach_q90 = (cap_on and t_down_q90 > plant.max_downstream_temp_c) or (dt_q90 > dt_limit)

        if t_down_q90 > max_t_down_q90:
            max_t_down_q90 = t_down_q90
            peak_step = f.step
        max_t_down_q50 = max(max_t_down_q50, t_down_q50)
        max_dt_q90 = max(max_dt_q90, dt_q90)

        # Calibrated Gaussian-tail breach probability estimate from (q50, q90)
        sigma_t = max(0.08, (t_down_q90 - t_down_q50) / 1.28155)
        z_temp = (plant.max_downstream_temp_c - t_down_q50) / sigma_t
        p_temp = 0.5 * math.erfc(z_temp / math.sqrt(2.0)) if cap_on else 0.0
        sigma_dt = max(0.03, (dt_q90 - dt_q50) / 1.28155)
        z_dt = (dt_limit - dt_q50) / sigma_dt
        p_dt = 0.5 * math.erfc(z_dt / math.sqrt(2.0))
        step_prob = max(p_temp, p_dt)

        if step_prob >= 0.30 and first_risk_step is None:
            first_risk_step = f.step
        max_step_prob = max(max_step_prob, step_prob)

        cap_mw = (cap / 100.0) * plant.max_power_mw
        prod_mw = (p_elec / 100.0) * plant.max_power_mw
        total_elec_mwh += prod_mw
        max_avail_mwh += cap_mw
        lost_revenue_eur += max(0.0, cap_mw - prod_mw) * f.price_q50

        traj.append(
            TrajectoryPoint(
                step=f.step,
                h=sim_h,
                p_elec_pct=round(p_elec, 2),
                p_therm_pct=round(p_therm, 2),
                max_cap_pct=cap,
                active_target_pct=active_target,
                t_down_q50=round(t_down_q50, 2),
                t_down_q90=round(t_down_q90, 2),
                delta_t_q50=round(dt_q50, 2),
                delta_t_q90=round(dt_q90, 2),
                breach_q50=breach_q50,
                breach_q90=breach_q90,
            )
        )

    risk_pct = int(round(min(99.0, max(1.0, max_step_prob * 100.0))))
    lost_mwh = max(0.0, max_avail_mwh - total_elec_mwh)
    eff_power_pct = active_target if power_pct is None else power_pct

    return ScheduleEvaluation(
        label=label,
        power_pct=eff_power_pct,
        lead_hours=lead_hours,
        is_day_ahead=(lead_hours >= plant.day_ahead_notice_h),
        max_t_down_q50=max_t_down_q50,
        max_t_down_q90=max_t_down_q90,
        max_dt_q90=max_dt_q90,
        peak_step=peak_step,
        first_risk_step=first_risk_step,
        risk_pct=risk_pct,
        total_elec_mwh=total_elec_mwh,
        lost_mwh=lost_mwh,
        lost_revenue_eur=lost_revenue_eur,
        intraday_penalty_eur=intraday_pen_eur,
        total_cost_eur=lost_revenue_eur + intraday_pen_eur,
        trajectory=traj,
    )


def find_optimal_schedule(
    cur_idx: int,
    forecast: Sequence[ForecastStep],
    cur_elec_pct: float,
    cur_therm_pct: float,
    cur_delay_h: int,
    cur_target_pct: float,
    scheduled_orders: Sequence[PowerOrder],
    plant: PlantSpec,
    max_acceptable_risk_pct: int = 22,
) -> dict[str, Any]:
    """Evaluate current plan and search continuous optimal Day-Ahead vs Intraday schedules.

    Returns a structured dict designed to be consumed directly by Mistral Large 4 agents
    (Orchestrator, Critic, Drafter) so every recommendation is backed by exact physics.
    """
    active_orders = [o for o in scheduled_orders if o.exec_h >= cur_idx]
    end_plan_target = active_orders[-1].target_pct if active_orders else cur_target_pct

    eval_current = evaluate_scheduled_plan(
        cur_idx, forecast, cur_elec_pct, cur_therm_pct, cur_delay_h, cur_target_pct,
        active_orders, plant, label="Current schedule", power_pct=cur_target_pct, lead_hours=0,
    )

    mode = "NOMINAL"
    recommended = eval_current
    candidates: list[ScheduleEvaluation] = [eval_current]
    requires_hitl = False

    if eval_current.risk_pct >= 38 and eval_current.first_risk_step is not None:
        # 4h physical lead (1h dispatch + ~2h REP ramp + thermal lag)
        ideal_lead = max(0, min(30, eval_current.first_risk_step - 4))
        tag = f"H+{ideal_lead}h ({'Day-Ahead' if ideal_lead >= plant.day_ahead_notice_h else 'Intraday'})"

        def make_plan(pct: float, lead: int, lbl: str) -> ScheduleEvaluation:
            ord_new = PowerOrder(exec_h=cur_idx + lead, target_pct=pct, booked_at_h=cur_idx, source="Optimizer")
            return evaluate_scheduled_plan(
                cur_idx, forecast, cur_elec_pct, cur_therm_pct, cur_delay_h, cur_target_pct,
                merge_order_into_schedule(active_orders, ord_new),
                plant, label=lbl, power_pct=pct, lead_hours=lead,
            )

        min_cont = int(math.ceil(plant.min_site_continuous_pct))
        optimal: ScheduleEvaluation | None = None
        start_pct = min(95, int(math.floor(end_plan_target)) - 2)
        for pct in range(start_pct, min_cont - 1, -5):
            ev = make_plan(float(pct), ideal_lead, f"{pct}% at {tag}")
            if ev.risk_pct <= max_acceptable_risk_pct:
                optimal = ev
                for fine in range(min(int(end_plan_target) - 1, pct + 4), pct, -1):
                    ev_fine = make_plan(float(fine), ideal_lead, f"{fine}% at {tag}")
                    if ev_fine.risk_pct <= max_acceptable_risk_pct:
                        optimal = ev_fine
                        break
                break
        if optimal is None:
            optimal = make_plan(0.0, ideal_lead, f"Shutdown 0% at {tag}")

        opt_p = optimal.power_pct
        median_p = min(100.0, opt_p + 12.0)
        safer_p = max(0.0, opt_p - 10.0) if opt_p >= min_cont + 10 else 0.0

        p_median = make_plan(median_p, ideal_lead, f"{int(median_p)}% at {tag} (q50-oriented)") if median_p > opt_p else eval_current
        p_safer = make_plan(safer_p, ideal_lead, f"{int(safer_p)}% at {tag} (conservative)")
        p_immediate = make_plan(opt_p, 0, f"{int(opt_p)}% immediate (Intraday)")

        candidates = [p_median, optimal, p_safer, p_immediate] if ideal_lead > 0 else [p_median, optimal, p_safer, eval_current]
        recommended = optimal
        mode = "CRITICAL" if (eval_current.risk_pct >= 70 or ideal_lead < plant.day_ahead_notice_h) else "WARNING"
        requires_hitl = (eval_current.first_risk_step <= 32) and (recommended.power_pct <= end_plan_target - 5)

    elif end_plan_target < 98.0:
        best_up: ScheduleEvaluation | None = None
        for up_target in [100, 90, 82, 74, 65]:
            if up_target < end_plan_target + 8:
                continue
            for lead in (0, 6, 12, 18, 24):
                last_exec = active_orders[-1].exec_h if active_orders else cur_idx
                exec_h = max(cur_idx + lead, last_exec + 4)
                actual_lead = exec_h - cur_idx
                if actual_lead > 30:
                    continue
                ord_up = PowerOrder(exec_h=exec_h, target_pct=float(up_target), booked_at_h=cur_idx, source="Optimizer")
                ev = evaluate_scheduled_plan(
                    cur_idx, forecast, cur_elec_pct, cur_therm_pct, cur_delay_h, cur_target_pct,
                    merge_order_into_schedule(active_orders, ord_up),
                    plant, label=f"Ramp up to {up_target}% at H+{actual_lead}h",
                    power_pct=float(up_target), lead_hours=actual_lead,
                )
                if ev.risk_pct <= 20:
                    best_up = ev
                    break
            if best_up is not None:
                break
        if best_up is not None:
            mode = "RAMP_UP"
            recommended = best_up
            candidates = [best_up, eval_current]
            requires_hitl = best_up.lead_hours <= 18

    return {
        "plant": plant.name,
        "river": plant.river,
        "mode": mode,
        "requires_hitl": requires_hitl,
        "current": eval_current.to_summary_dict(),
        "recommended": recommended.to_summary_dict(),
        "candidates": [c.to_summary_dict() for c in candidates],
        "recommended_trajectory": [
            {
                "step": pt.step,
                "p_elec_pct": pt.p_elec_pct,
                "p_therm_pct": pt.p_therm_pct,
                "t_down_q50": pt.t_down_q50,
                "t_down_q90": pt.t_down_q90,
                "delta_t_q90": pt.delta_t_q90,
            }
            for pt in recommended.trajectory
        ],
    }

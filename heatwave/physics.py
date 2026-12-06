"""Deterministic nuclear power plant, river thermal rejection, and market physics engine.

Bridges Timestral upstream probabilistic forecasts (T_up, flow Q, air temp, EPEX SPOT)
with regulated downstream river temperature (T_down, delta_T), official ASN 24h daily-mean
(`moyen`) vs hourly (`max`) rules, PWR discrete P_min/Xenon constraints, and Day-Ahead vs.
Intraday market economics (including midday solar-trough modulation).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
import math
from typing import Any, Sequence
from zoneinfo import ZoneInfo

from heatwave.rules import (
    PARIS_TZ,
    check_maneuver_sobriety,
    is_epex_day_ahead,
    resolve_plant_rules,
    validate_site_commitment,
)


@dataclass(frozen=True)
class PlantSpec:
    """Physical and regulatory parameters for a French river-cooled nuclear power plant.

    Note: `max_downstream_temp_c` is always a finite float (a chart reference value),
    while `has_legal_t_down_cap=False` disables
    downstream-temperature legal breach checks on Loire plants whose ASN decrees only cap ΔT.
    """

    key: str
    name: str
    river: str
    cooling_type: str  # "closed_tower" | "open_circuit"
    units: int
    max_power_mw: float
    min_unit_pct: float  # ~20% Pn per active unit (24.7% on 1500 MW N4 units)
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
    exceptional_max_delta_t_c: float | None = None
    low_flow_delta_t_threshold_m3s: float | None = None
    low_flow_max_delta_t_c: float | None = None
    low_flow_requires_t_up_below_c: float | None = None
    has_legal_t_down_cap: bool = True
    tier: int = 1
    unit_min_mw: float = 260.0
    stat_mode: str = "moyen"  # "moyen" (24h daily mean) | "max" (instantaneous hourly)
    strict_inequality: bool = False  # True for "<" (Golfech, Nogent), False for "<="
    legal_ref: str = ""
    calibration_status: str = "uncalibrated_default"
    temp_station_is_downstream: bool = False

    @property
    def min_site_continuous_pct(self) -> float:
        """Lowest stable non-zero site power (%): 1 unit at min technical load, others offline."""
        return round(self.min_unit_pct / max(1, self.units), 1)

    def max_delta_t_for_flow(self, flow_m3s: float, t_up_c: float | None = None) -> float:
        if (
            self.low_flow_delta_t_threshold_m3s is not None
            and self.low_flow_max_delta_t_c is not None
            and flow_m3s < self.low_flow_delta_t_threshold_m3s
        ):
            if self.low_flow_requires_t_up_below_c is None:
                return self.low_flow_max_delta_t_c
            if t_up_c is not None and t_up_c < self.low_flow_requires_t_up_below_c:
                return self.low_flow_max_delta_t_c
        return self.max_delta_t_c


# Calibrated specs for Tier-1 (main-river) + Tier-2 (tributary-proxy) French river CNPEs (ADR-D3)
PLANTS: dict[str, PlantSpec] = {
    "golfech": PlantSpec(
        key="golfech",
        name="CNPE Golfech",
        river="Garonne",
        cooling_type="closed_tower",
        units=2,
        max_power_mw=2620.0,  # 2 x 1310 MW (P'4)
        min_unit_pct=19.8,
        max_downstream_temp_c=28.0,
        max_delta_t_c=1.25,
        vigilance_flow_m3s=85.0,
        thermal_coeff_k=0.0318,
        min_flow_clamp_m3s=35.0,
        temp_station_id="05152000",
        flow_station_id="O614001001",
        lat=44.106,
        lon=0.845,
        exceptional_max_downstream_c=30.0,  # Official Arrêté 18/09/2006 CCE limit
        exceptional_max_delta_t_c=1.25,
        has_legal_t_down_cap=True,
        tier=1,
        unit_min_mw=260.0,
        stat_mode="moyen",
        strict_inequality=True,
        legal_ref="Arrêté ministériel du 18 septembre 2006",
    ),
    "saint_laurent": PlantSpec(
        key="saint_laurent",
        name="CNPE Saint-Laurent-des-Eaux",
        river="Loire",
        cooling_type="closed_tower",
        units=2,
        max_power_mw=1830.0,  # 2 x 915 MW (CP2)
        min_unit_pct=19.7,
        max_downstream_temp_c=28.0,  # Chart reference line only; Loire has no legal T_aval cap
        max_delta_t_c=1.0,
        vigilance_flow_m3s=100.0,
        # 15.8 / 1830: both units at full output heat the Loire by 15.8 / Q degC, calibrated on the
        # peak heating EDF reported for 2025 (0.574 degC at 27.5 m3/s at Orleans). With 0.035 the
        # 1 degC limit was exceeded on 111 of 122 days of June to September 2026, a summer in
        # which EDF published no environmental outage notice for this plant.
        thermal_coeff_k=0.00863,
        min_flow_clamp_m3s=15.0,  # Orleans fell to 22 m3/s in summer 2026
        temp_station_id="04051850",
        flow_station_id="K435001010",
        lat=47.720,
        lon=1.577,
        exceptional_max_downstream_c=None,
        exceptional_max_delta_t_c=None,
        low_flow_delta_t_threshold_m3s=100.0,
        low_flow_max_delta_t_c=1.5,
        low_flow_requires_t_up_below_c=15.0,
        has_legal_t_down_cap=False,  # ASN 2015-DC-0498 regulates ΔT <= 1.0 C daily mean only
        tier=1,
        unit_min_mw=180.0,
        stat_mode="moyen",
        strict_inequality=False,
        legal_ref="Arrêté du 19 mars 2015 / Décision ASN n° 2015-DC-0498",
        calibration_status="edf_2025_peak_calibrated",
        temp_station_is_downstream=True,
    ),
    "tricastin": PlantSpec(
        key="tricastin",
        name="CNPE Tricastin",
        river="Rhône (Canal de Donzère-Mondragon)",
        cooling_type="open_circuit",
        units=4,
        max_power_mw=3753.0,  # 915 + 947 + 944 + 947 MW (EDF catalog)
        min_unit_pct=19.2,
        max_downstream_temp_c=28.0,
        max_delta_t_c=4.0,  # Official EDF rule: <= 4 C if Q >= 480 m3/s
        vigilance_flow_m3s=480.0,
        thermal_coeff_k=0.42,  # Open-circuit direct condenser rejection
        min_flow_clamp_m3s=250.0,
        tower_air_penalty_per_c=0.0,
        temp_station_id="06121500",
        flow_station_id="V453001002",
        lat=44.329,
        lon=4.732,
        exceptional_max_downstream_c=29.0,
        exceptional_max_delta_t_c=3.0,
        low_flow_delta_t_threshold_m3s=480.0,
        low_flow_max_delta_t_c=6.0,  # Official EDF rule: <= 6 C if Q < 480 m3/s
        has_legal_t_down_cap=True,
        tier=1,
        unit_min_mw=180.0,
        stat_mode="moyen",
        strict_inequality=False,
        legal_ref="Arrêté du 8 juillet 2008 / Décision ASN n° 2008-DC-0102 modifiée 2023-DC-00762",
        calibration_status="uncalibrated_open_circuit_default",
        temp_station_is_downstream=True,
    ),
    # Tier-2 river-cooled CNPEs (tributary temperature proxies; ADR-D3)
    "bugey": PlantSpec(
        key="bugey",
        name="CNPE Bugey",
        river="Rhône",
        cooling_type="open_circuit",
        units=4,
        max_power_mw=3580.0,  # 2 x 910 (open) + 2 x 880 (closed towers)
        min_unit_pct=20.1,
        max_downstream_temp_c=26.0,  # Summer May 1-Sep 15: <= 26 C (winter <= 24 C)
        max_delta_t_c=5.0,
        vigilance_flow_m3s=300.0,
        thermal_coeff_k=0.22,  # Mixed open/closed fleet average
        min_flow_clamp_m3s=150.0,
        tower_air_penalty_per_c=0.006,
        temp_station_id="06800000",
        flow_station_id="V163002002",
        lat=45.798,
        lon=5.271,
        exceptional_max_downstream_c=27.0,
        exceptional_max_delta_t_c=1.0,
        has_legal_t_down_cap=True,
        tier=2,
        unit_min_mw=180.0,
        stat_mode="moyen",
        legal_ref="Arrêté du 22 septembre 2022 / Décision ASN n° 2022-DC-0727",
    ),
    "cruas": PlantSpec(
        key="cruas",
        name="CNPE Cruas-Meysse",
        river="Rhône",
        cooling_type="closed_tower",
        units=4,
        max_power_mw=3660.0,  # 4 x 915 MW
        min_unit_pct=19.7,
        max_downstream_temp_c=28.0,
        max_delta_t_c=1.0,
        vigilance_flow_m3s=400.0,
        thermal_coeff_k=0.032,
        min_flow_clamp_m3s=180.0,
        temp_station_id="06594900",
        flow_station_id="V401001002",
        lat=44.633,
        lon=4.756,
        exceptional_max_downstream_c=29.0,
        exceptional_max_delta_t_c=1.0,
        has_legal_t_down_cap=True,
        tier=2,
        unit_min_mw=180.0,
        stat_mode="moyen",
        legal_ref="Arrêté du 28 avril 2016 / Décision ASN n° 2016-DC-0548",
    ),
    "belleville": PlantSpec(
        key="belleville",
        name="CNPE Belleville",
        river="Loire",
        cooling_type="closed_tower",
        units=2,
        max_power_mw=2620.0,  # 2 x 1310 MW
        min_unit_pct=19.8,
        max_downstream_temp_c=28.0,  # Reference only; Loire ΔT-bound
        max_delta_t_c=1.0,
        vigilance_flow_m3s=100.0,
        thermal_coeff_k=0.033,
        min_flow_clamp_m3s=30.0,
        temp_station_id="04068550",
        flow_station_id="K408001001",
        lat=47.509,
        lon=2.876,
        low_flow_delta_t_threshold_m3s=100.0,
        low_flow_max_delta_t_c=1.5,
        low_flow_requires_t_up_below_c=15.0,
        has_legal_t_down_cap=False,
        tier=2,
        unit_min_mw=260.0,
        stat_mode="moyen",
        legal_ref="Arrêté du 4 mars 2014 / Décision ASN n° 2014-DC-0414",
        calibration_status="uncalibrated_closed_tower_default",
    ),
    "dampierre": PlantSpec(
        key="dampierre",
        name="CNPE Dampierre-en-Burly",
        river="Loire",
        cooling_type="closed_tower",
        units=4,
        max_power_mw=3624.0,  # 890 + 922 + 922 + 890 MW
        min_unit_pct=19.9,
        max_downstream_temp_c=28.0,  # Reference only; Loire ΔT-bound
        max_delta_t_c=1.0,
        vigilance_flow_m3s=100.0,
        thermal_coeff_k=0.032,
        min_flow_clamp_m3s=30.0,
        temp_station_id="04049625",
        flow_station_id="K418001010",
        lat=47.733,
        lon=2.517,
        low_flow_delta_t_threshold_m3s=100.0,
        low_flow_max_delta_t_c=1.5,
        low_flow_requires_t_up_below_c=15.0,
        has_legal_t_down_cap=False,
        tier=2,
        unit_min_mw=180.0,
        stat_mode="moyen",
        legal_ref="Arrêté du 16 août 2022 / Décision ASN n° 2022-DC-0732",
        calibration_status="uncalibrated_closed_tower_default",
    ),
    "chinon": PlantSpec(
        key="chinon",
        name="CNPE Chinon B",
        river="Loire",
        cooling_type="closed_tower",
        units=4,
        max_power_mw=3620.0,  # 4 x 905 MW
        min_unit_pct=19.9,
        max_downstream_temp_c=28.0,  # Reference only; Loire ΔT-bound
        max_delta_t_c=1.0,
        vigilance_flow_m3s=100.0,
        thermal_coeff_k=0.032,
        min_flow_clamp_m3s=35.0,
        temp_station_id="04072150",
        flow_station_id="K683002001",
        lat=47.231,
        lon=0.171,
        low_flow_delta_t_threshold_m3s=100.0,
        low_flow_max_delta_t_c=1.5,
        low_flow_requires_t_up_below_c=15.0,
        has_legal_t_down_cap=False,
        tier=2,
        unit_min_mw=180.0,
        stat_mode="moyen",
        legal_ref="Arrêté du 27 novembre 2015 / Décision ASN n° 2015-DC-0527",
        calibration_status="uncalibrated_closed_tower_default",
    ),
    "civaux": PlantSpec(
        key="civaux",
        name="CNPE Civaux",
        river="Vienne",
        cooling_type="closed_tower",
        units=2,
        max_power_mw=2990.0,  # 2 x 1495 MW (N4)
        min_unit_pct=24.7,  # 370 / 1495 MW official EDF P_min
        max_downstream_temp_c=25.0,  # T_amont < 25: T_aval <= 25, ΔT <= 2; >= 25: ΔT <= 0
        max_delta_t_c=2.0,
        vigilance_flow_m3s=35.0,
        thermal_coeff_k=0.028,
        min_flow_clamp_m3s=15.0,
        temp_station_id="04096430",
        flow_station_id="L140061001",
        lat=46.457,
        lon=0.653,
        exceptional_max_downstream_c=28.0,
        exceptional_max_delta_t_c=1.0,
        has_legal_t_down_cap=True,
        tier=2,
        unit_min_mw=370.0,
        stat_mode="moyen",
        legal_ref="Arrêté du 23 juin 2009 / Décision ASN n° 2009-DC-0139",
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
    t_down_24h_q50: float = 0.0
    t_down_24h_q90: float = 0.0
    delta_t_24h_q90: float = 0.0
    hourly_vigilance_q90: bool = False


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
    max_hourly_t_down_q90: float = 0.0
    cce_breach_q50: bool = False
    cce_breach_q90: bool = False
    xenon_lockout_triggered: bool = False
    schedule_type: str = "FLAT_DAY_AHEAD"
    legal_ref: str = ""

    def to_summary_dict(self) -> dict[str, Any]:
        return {
            "label": self.label,
            "power_pct": self.power_pct,
            "lead_hours": self.lead_hours,
            "is_day_ahead": self.is_day_ahead,
            "schedule_type": self.schedule_type,
            "max_t_down_q50_c": round(self.max_t_down_q50, 2),
            "max_t_down_q90_c": round(self.max_t_down_q90, 2),
            "max_hourly_t_down_q90_c": round(self.max_hourly_t_down_q90, 2),
            "max_delta_t_q90_c": round(self.max_dt_q90, 2),
            "peak_step_h": self.peak_step,
            "first_risk_step_h": self.first_risk_step,
            "asn_risk_pct": self.risk_pct,
            "cce_breach_q50": self.cce_breach_q50,
            "cce_breach_q90": self.cce_breach_q90,
            "xenon_lockout_triggered": self.xenon_lockout_triggered,
            "total_elec_mwh": round(self.total_elec_mwh, 1),
            "lost_mwh": round(self.lost_mwh, 1),
            "lost_revenue_eur": round(self.lost_revenue_eur, 0),
            "intraday_penalty_eur": round(self.intraday_penalty_eur, 0),
            "total_cost_eur": round(self.total_cost_eur, 0),
            "legal_ref": self.legal_ref,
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


def _exceeds(val: float, limit: float, strict: bool) -> bool:
    return (val >= limit) if strict else (val > limit)


def _step_is_day_ahead(
    order: PowerOrder,
    step_ts: str | None,
    as_of_utc: datetime | str | None,
    plant: PlantSpec,
) -> bool:
    if as_of_utc is not None and step_ts is not None:
        return is_epex_day_ahead(as_of_utc, step_ts)
    return order.lead_hours >= plant.day_ahead_notice_h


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
    available_mw_override: float | None = None,
    as_of_utc: datetime | str | None = None,
    schedule_type: str | None = None,
) -> ScheduleEvaluation:
    """Roll out reactor dynamics, 24h daily-mean & hourly T_down cones, ASN/CCE risk, and EUR costs."""
    sorted_orders = sorted((o for o in orders if o.exec_h >= cur_idx), key=lambda o: o.exec_h)

    remit_cap_pct = 100.0
    if available_mw_override is not None and plant.max_power_mw > 0:
        remit_cap_pct = max(0.0, min(100.0, 100.0 * available_mw_override / plant.max_power_mw))

    p_elec = min(cur_elec_pct, remit_cap_pct)
    p_therm = min(cur_therm_pct, remit_cap_pct)
    delay_rem = cur_delay_h
    active_target = min(cur_target_pct, remit_cap_pct)
    intraday_debt_h = 0
    committed_pct = active_target
    intraday_pen_eur = 0.0
    any_order_day_ahead = lead_hours >= plant.day_ahead_notice_h

    first_ts = forecast[0].timestamp if forecast else None
    for o in sorted_orders:
        if o.exec_h == cur_idx:
            is_da = _step_is_day_ahead(o, first_ts, as_of_utc, plant)
            any_order_day_ahead = is_da
            if o.target_pct < active_target and not is_da:
                committed_pct = max(committed_pct, active_target)
                intraday_debt_h = max(intraday_debt_h, max(1, plant.day_ahead_notice_h - o.lead_hours))
            if o.target_pct != active_target:
                delay_rem = plant.dispatch_delay_h
            active_target = min(o.target_pct, remit_cap_pct)

    # First pass: simulate hourly electrical, thermal, and river trajectories
    raw_steps: list[dict[str, Any]] = []
    total_elec_mwh = 0.0
    max_avail_mwh = 0.0
    lost_revenue_eur = 0.0

    for f in forecast:
        sim_h = cur_idx + f.step
        cap = min(compute_carnot_max_pct(f.temp_q50, f.air_temp_c), remit_cap_pct)

        for o in sorted_orders:
            if o.exec_h == sim_h:
                is_da = _step_is_day_ahead(o, f.timestamp, as_of_utc, plant)
                any_order_day_ahead = is_da
                if o.target_pct < active_target and not is_da:
                    committed_pct = min(cap, active_target)
                    intraday_debt_h = max(intraday_debt_h, max(1, plant.day_ahead_notice_h - o.lead_hours))
                if o.target_pct != active_target:
                    delay_rem = plant.dispatch_delay_h
                active_target = min(o.target_pct, remit_cap_pct)

        p_elec, p_therm, delay_rem = step_reactor_dynamics(
            p_elec, p_therm, active_target, delay_rem, cap, plant
        )

        if intraday_debt_h > 0:
            intraday_debt_h -= 1
            shortfall_mw = (max(0.0, min(committed_pct, cap) - p_elec) / 100.0) * plant.max_power_mw
            intraday_pen_eur += shortfall_mw * f.price_q50 * plant.intraday_imbalance_factor

        dt_q50 = compute_delta_t(p_therm, f.flow_q50, f.air_temp_c, plant)
        t_down_q50 = f.temp_q50 + dt_q50

        # Conservative tail coupling: high T_up (q90) + low river flow Q (q10)
        dt_q90 = compute_delta_t(p_therm, f.flow_q10, f.air_temp_c, plant)
        t_down_q90 = f.temp_q90 + dt_q90

        cap_mw = (cap / 100.0) * plant.max_power_mw
        prod_mw = (p_elec / 100.0) * plant.max_power_mw
        total_elec_mwh += prod_mw
        max_avail_mwh += cap_mw
        lost_revenue_eur += max(0.0, cap_mw - prod_mw) * f.price_q50

        raw_steps.append(
            {
                "f": f,
                "sim_h": sim_h,
                "p_elec": p_elec,
                "p_therm": p_therm,
                "cap": cap,
                "active_target": active_target,
                "dt_q50": dt_q50,
                "t_down_q50": t_down_q50,
                "dt_q90": dt_q90,
                "t_down_q90": t_down_q90,
            }
        )

    # Second pass: evaluate legal compliance (24h rolling/horizon mean for `moyen`, hourly for `max`)
    n_steps = len(raw_steps)
    win = min(24, max(1, n_steps))
    traj: list[TrajectoryPoint] = []
    max_t_down_q50 = 0.0
    max_t_down_q90 = 0.0
    max_hourly_t_down_q90 = 0.0
    max_dt_q90 = 0.0
    peak_step = 1
    first_risk_step: int | None = None
    max_step_prob = 0.0
    cce_breach_q50 = False
    cce_breach_q90 = False

    for idx, row in enumerate(raw_steps):
        f = row["f"]
        # Trailing window up to 24h (anchored to full horizon when <24h, sliding 24h when >=24h)
        if n_steps <= 24:
            w_slice = raw_steps
        else:
            lo = max(0, idx - win + 1)
            w_slice = raw_steps[lo : idx + 1] if (idx + 1) >= win else raw_steps[:win]

        t_down_24h_q50 = sum(x["t_down_q50"] for x in w_slice) / len(w_slice)
        t_down_24h_q90 = sum(x["t_down_q90"] for x in w_slice) / len(w_slice)
        dt_24h_q50 = sum(x["dt_q50"] for x in w_slice) / len(w_slice)
        dt_24h_q90 = sum(x["dt_q90"] for x in w_slice) / len(w_slice)

        # Resolve official ASN rules dynamically when timestamp is available
        norm_t_limit: float | None = plant.max_downstream_temp_c if plant.has_legal_t_down_cap else None
        norm_dt_limit: float = plant.max_delta_t_for_flow(f.flow_q10, f.temp_q50)
        norm_strict = plant.strict_inequality
        cce_t_limit = plant.exceptional_max_downstream_c
        cce_dt_limit = plant.exceptional_max_delta_t_c

        if f.timestamp is not None:
            try:
                resolved = resolve_plant_rules(plant.key, f.timestamp, t_up_c=f.temp_q50, flow_m3s=f.flow_q10)
                norm_t_limit = resolved.normal.max_t_down.value if resolved.normal.max_t_down else None
                if resolved.normal.max_delta_t is not None:
                    norm_dt_limit = resolved.normal.max_delta_t.value
                    norm_strict = resolved.normal.max_delta_t.op == "<"
                if resolved.cce is not None:
                    cce_t_limit = resolved.cce.max_t_down.value if resolved.cce.max_t_down else None
                    eff_cce_dt = resolved.effective_cce_max_delta_t
                    cce_dt_limit = eff_cce_dt.value if eff_cce_dt else None
                else:
                    cce_t_limit = None
                    cce_dt_limit = None
            except ValueError:
                pass

        # Choose regulated metric: 24h mean for `moyen` river plants vs 1h instantaneous for `max`
        eval_t_q50 = t_down_24h_q50 if plant.stat_mode == "moyen" else row["t_down_q50"]
        eval_t_q90 = t_down_24h_q90 if plant.stat_mode == "moyen" else row["t_down_q90"]
        eval_dt_q50 = dt_24h_q50 if plant.stat_mode == "moyen" else row["dt_q50"]
        eval_dt_q90 = dt_24h_q90 if plant.stat_mode == "moyen" else row["dt_q90"]

        t_breach_q50 = norm_t_limit is not None and _exceeds(eval_t_q50, norm_t_limit, norm_strict)
        t_breach_q90 = norm_t_limit is not None and _exceeds(eval_t_q90, norm_t_limit, norm_strict)
        dt_breach_q50 = _exceeds(eval_dt_q50, norm_dt_limit, norm_strict)
        dt_breach_q90 = _exceeds(eval_dt_q90, norm_dt_limit, norm_strict)

        breach_q50 = t_breach_q50 or dt_breach_q50
        breach_q90 = t_breach_q90 or dt_breach_q90

        hourly_vig = (
            (norm_t_limit is not None and _exceeds(row["t_down_q90"], norm_t_limit, norm_strict))
            or _exceeds(row["dt_q90"], norm_dt_limit, norm_strict)
        )

        # Evaluate CCE regime in parallel
        if cce_t_limit is not None or cce_dt_limit is not None:
            if (cce_t_limit is not None and eval_t_q50 > cce_t_limit) or (
                cce_dt_limit is not None and eval_dt_q50 > cce_dt_limit
            ):
                cce_breach_q50 = True
            if (cce_t_limit is not None and eval_t_q90 > cce_t_limit) or (
                cce_dt_limit is not None and eval_dt_q90 > cce_dt_limit
            ):
                cce_breach_q90 = True
        else:
            # No CCE rule exists (e.g. Loire) -> CCE cannot relax normal breach
            cce_breach_q50 = cce_breach_q50 or breach_q50
            cce_breach_q90 = cce_breach_q90 or breach_q90

        if eval_t_q90 > max_t_down_q90:
            max_t_down_q90 = eval_t_q90
            peak_step = f.step
        max_t_down_q50 = max(max_t_down_q50, eval_t_q50)
        max_hourly_t_down_q90 = max(max_hourly_t_down_q90, row["t_down_q90"])
        max_dt_q90 = max(max_dt_q90, eval_dt_q90)

        # Calibrated Gaussian-tail breach probability estimate from (q50, q90)
        if norm_t_limit is not None:
            sigma_t = max(0.08, (eval_t_q90 - eval_t_q50) / 1.28155)
            z_temp = (norm_t_limit - eval_t_q50) / sigma_t
            p_temp = 0.5 * math.erfc(z_temp / math.sqrt(2.0))
        else:
            p_temp = 0.0
        sigma_dt = max(0.03, (eval_dt_q90 - eval_dt_q50) / 1.28155)
        z_dt = (norm_dt_limit - eval_dt_q50) / sigma_dt
        p_dt = 0.5 * math.erfc(z_dt / math.sqrt(2.0))
        step_prob = max(p_temp, p_dt)

        # For `moyen` horizons, flag first_risk_step on earliest hourly vigilance or 24h risk
        if (step_prob >= 0.30 or (breach_q90 and hourly_vig)) and first_risk_step is None:
            first_risk_step = f.step
        max_step_prob = max(max_step_prob, step_prob)

        traj.append(
            TrajectoryPoint(
                step=f.step,
                h=row["sim_h"],
                p_elec_pct=round(row["p_elec"], 2),
                p_therm_pct=round(row["p_therm"], 2),
                max_cap_pct=row["cap"],
                active_target_pct=row["active_target"],
                t_down_q50=round(row["t_down_q50"], 2),
                t_down_q90=round(row["t_down_q90"], 2),
                delta_t_q50=round(row["dt_q50"], 2),
                delta_t_q90=round(row["dt_q90"], 2),
                breach_q50=breach_q50,
                breach_q90=breach_q90,
                t_down_24h_q50=round(t_down_24h_q50, 2),
                t_down_24h_q90=round(t_down_24h_q90, 2),
                delta_t_24h_q90=round(dt_24h_q90, 2),
                hourly_vigilance_q90=hourly_vig,
            )
        )

    risk_pct = int(round(min(99.0, max(1.0, max_step_prob * 100.0))))
    lost_mwh = max(0.0, max_avail_mwh - total_elec_mwh)
    eff_power_pct = active_target if power_pct is None else power_pct
    eff_avail_mw = (remit_cap_pct / 100.0) * plant.max_power_mw
    comm = validate_site_commitment(plant.key, (eff_power_pct / 100.0) * plant.max_power_mw, eff_avail_mw)
    eff_sched_type = schedule_type or (
        "FLAT_DAY_AHEAD" if any_order_day_ahead else "INTRADAY"
    )

    return ScheduleEvaluation(
        label=label,
        power_pct=eff_power_pct,
        lead_hours=lead_hours,
        is_day_ahead=any_order_day_ahead,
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
        max_hourly_t_down_q90=max_hourly_t_down_q90,
        cce_breach_q50=cce_breach_q50,
        cce_breach_q90=cce_breach_q90,
        xenon_lockout_triggered=bool(comm["triggers_xenon_lockout"]),
        schedule_type=eff_sched_type,
        legal_ref=plant.legal_ref,
    )


def _build_solar_trough_orders(
    cur_idx: int,
    forecast: Sequence[ForecastStep],
    trough_pct: float,
    peak_pct: float,
    lead_h: int = 0,
) -> list[PowerOrder] | None:
    """Build a 2-order solar-trough schedule: deeper cut through low-EPEX hours, IPG ramp back for peak."""
    if len(forecast) < 12:
        return None

    # Identify peak evening window (highest 4h contiguous EPEX block after hour 10)
    peak_win = 4
    best_peak_i = max(10, len(forecast) - peak_win)
    best_peak_avg = -1e9
    for i in range(max(6, lead_h + 2), len(forecast) - peak_win + 1):
        avg_p = sum(forecast[j].price_q50 for j in range(i, i + peak_win)) / peak_win
        if avg_p > best_peak_avg:
            best_peak_avg = avg_p
            best_peak_i = i

    trough_slice = forecast[lead_h:best_peak_i]
    if len(trough_slice) < 4:
        return None
    avg_trough_p = sum(f.price_q50 for f in trough_slice) / len(trough_slice)
    if (best_peak_avg - avg_trough_p) < 40.0:
        return None

    trough_start_h = cur_idx + lead_h
    # Start IPG ramp-up (+6.5%/h) early enough before the evening peak
    ramp_h = max(2, int(math.ceil(max(0.0, peak_pct - trough_pct) / 6.5)))
    ramp_back_h = cur_idx + max(lead_h + 4, best_peak_i - min(ramp_h, 4))
    if ramp_back_h >= cur_idx + len(forecast) - 1:
        return None

    return [
        PowerOrder(exec_h=trough_start_h, target_pct=trough_pct, booked_at_h=cur_idx, source="SolarTrough"),
        PowerOrder(exec_h=ramp_back_h, target_pct=peak_pct, booked_at_h=cur_idx, source="SolarTrough"),
    ]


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
    available_mw_override: float | None = None,
    as_of_utc: datetime | str | None = None,
) -> dict[str, Any]:
    """Evaluate current plan and search continuous Day-Ahead, Solar-Trough, and Intraday schedules."""
    active_orders = [o for o in scheduled_orders if o.exec_h >= cur_idx]
    end_plan_target = active_orders[-1].target_pct if active_orders else cur_target_pct
    existing_exec_hours = [o.exec_h for o in scheduled_orders]

    eval_current = evaluate_scheduled_plan(
        cur_idx,
        forecast,
        cur_elec_pct,
        cur_therm_pct,
        cur_delay_h,
        cur_target_pct,
        active_orders,
        plant,
        label="Current schedule",
        power_pct=cur_target_pct,
        lead_hours=0,
        available_mw_override=available_mw_override,
        as_of_utc=as_of_utc,
        schedule_type="HOLD",
    )

    mode = "NOMINAL"
    recommended = eval_current
    candidates: list[ScheduleEvaluation] = [eval_current]
    requires_hitl = False
    sobriety_note = "Maneuver sobriety satisfied."

    if eval_current.risk_pct >= 38 and eval_current.first_risk_step is not None:
        ideal_lead = max(0, min(30, eval_current.first_risk_step - 4))
        ok_sobriety, sobriety_note = check_maneuver_sobriety(
            existing_exec_hours, cur_idx + ideal_lead, eval_current.risk_pct
        )
        tag = f"H+{ideal_lead}h ({'Day-Ahead' if ideal_lead >= plant.day_ahead_notice_h else 'Intraday'})"

        def make_plan(pct: float, lead: int, lbl: str, stype: str | None = None) -> ScheduleEvaluation:
            ord_new = PowerOrder(exec_h=cur_idx + lead, target_pct=pct, booked_at_h=cur_idx, source="Optimizer")
            return evaluate_scheduled_plan(
                cur_idx,
                forecast,
                cur_elec_pct,
                cur_therm_pct,
                cur_delay_h,
                cur_target_pct,
                merge_order_into_schedule(active_orders, ord_new),
                plant,
                label=lbl,
                power_pct=pct,
                lead_hours=lead,
                available_mw_override=available_mw_override,
                as_of_utc=as_of_utc,
                schedule_type=stype,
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

        p_median = (
            make_plan(median_p, ideal_lead, f"{int(median_p)}% at {tag} (q50-oriented)")
            if median_p > opt_p
            else eval_current
        )
        p_safer = make_plan(safer_p, ideal_lead, f"{int(safer_p)}% at {tag} (conservative)")
        p_immediate = make_plan(opt_p, 0, f"{int(opt_p)}% immediate (Intraday)", stype="INTRADAY")

        # ADR-D2: Evaluate 24h daily-mean solar-trough modulation (deeper low-EPEX cut + evening peak ramp-back)
        solar_candidate: ScheduleEvaluation | None = None
        if plant.stat_mode == "moyen" and opt_p >= min_cont:
            best_st: ScheduleEvaluation | None = None
            for trough_p in (float(max(min_cont, int(opt_p) - 24)), float(max(min_cont, int(opt_p) - 16))):
                for peak_p in (float(min(96, int(opt_p) + 28)), float(min(96, int(opt_p) + 18))):
                    if peak_p <= trough_p + 10:
                        continue
                    st_orders = _build_solar_trough_orders(cur_idx, forecast, trough_p, peak_p, lead_h=ideal_lead)
                    if not st_orders:
                        continue
                    ev_st = evaluate_scheduled_plan(
                        cur_idx,
                        forecast,
                        cur_elec_pct,
                        cur_therm_pct,
                        cur_delay_h,
                        cur_target_pct,
                        st_orders,
                        plant,
                        label=f"Solar-trough {int(trough_p)}% midday -> {int(peak_p)}% evening peak",
                        power_pct=trough_p,
                        lead_hours=st_orders[0].lead_hours,
                        available_mw_override=available_mw_override,
                        as_of_utc=as_of_utc,
                        schedule_type="SOLAR_TROUGH_MODULATION",
                    )
                    if ev_st.risk_pct <= max_acceptable_risk_pct:
                        if best_st is None or ev_st.total_cost_eur < best_st.total_cost_eur:
                            best_st = ev_st
            solar_candidate = best_st

        candidates = [p_median, optimal, p_safer, p_immediate] if ideal_lead > 0 else [p_median, optimal, p_safer, eval_current]
        recommended = optimal
        if solar_candidate is not None:
            candidates.insert(0, solar_candidate)
            if solar_candidate.total_cost_eur < optimal.total_cost_eur:
                recommended = solar_candidate

        mode = "CRITICAL" if (eval_current.risk_pct >= 70 or ideal_lead < plant.day_ahead_notice_h) else "WARNING"
        requires_hitl = (eval_current.first_risk_step <= 32) and (
            recommended.power_pct <= end_plan_target - 5 or recommended.schedule_type == "SOLAR_TROUGH_MODULATION"
        )
        if not ok_sobriety and eval_current.risk_pct < 75:
            # Respect 24h cooldown on non-critical maneuvers; keep warning visible
            requires_hitl = True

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
                    cur_idx,
                    forecast,
                    cur_elec_pct,
                    cur_therm_pct,
                    cur_delay_h,
                    cur_target_pct,
                    merge_order_into_schedule(active_orders, ord_up),
                    plant,
                    label=f"Ramp up to {up_target}% at H+{actual_lead}h",
                    power_pct=float(up_target),
                    lead_hours=actual_lead,
                    available_mw_override=available_mw_override,
                    as_of_utc=as_of_utc,
                    schedule_type="RAMP_UP",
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
        "plant_key": plant.key,
        "tier": plant.tier,
        "river": plant.river,
        "legal_ref": plant.legal_ref,
        "stat_mode": plant.stat_mode,
        "has_legal_t_down_cap": plant.has_legal_t_down_cap,
        "mode": mode,
        "requires_hitl": requires_hitl,
        "maneuver_sobriety_note": sobriety_note,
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
                "t_down_24h_q90": pt.t_down_24h_q90,
                "delta_t_q90": pt.delta_t_q90,
            }
            for pt in recommended.trajectory
        ],
    }


def simulate_plant_counterfactual(
    *,
    plant_key: str,
    timestamps_utc: Sequence[str],
    t_idx: Sequence[int],
    flow_q10: Sequence[float],
    flow_q50: Sequence[float],
    temp_q10: Sequence[float],
    temp_q50: Sequence[float],
    temp_q90: Sequence[float],
    avail_mw: Sequence[float],
    power_pct: float,
    start_hour_offset: int,
    limit_daily_mean_heating_c: float | None = None,
    air_temp_c: Sequence[float | None] | None = None,
    include_ramp_inertia: bool = True,
    initial_power_pct: float | None = None,
    flow_factor: float = 1.0,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Unified counterfactual thermal simulation backed by `heatwave.physics` & `heatwave.rules`.

    Fixes all discrepancies of the legacy hackathon `flow/run_flow.py:simulate()`:
      - Groups daily-mean heating by **Europe/Paris local calendar day** (ASN decree convention).
      - Applies real PWR ramp limits (`ramp_down_pct_per_h`, `ramp_up_pct_per_h`) and first-order
        thermal rejection lag (`thermal_lag_tau_h = 2.0h`) by default.
      - Uses tail-consistent delta `h90 - b90` when adjusting `temp_q90` (not `h50 - b50`).
      - Validates discrete PWR `P_min` unit-commitment bands via `validate_site_commitment()`.
      - Respects `plant.min_flow_clamp_m3s` and `plant.strict_inequality`.
      - Reports whether a `start_hour_offset` beyond `len(timestamps_utc)` was clamped.
    """
    plant = PLANTS[plant_key]
    n = len(timestamps_utc)
    if n == 0:
        raise ValueError("Cannot simulate counterfactual on an empty horizon")
    requested_offset = int(start_hour_offset)
    eff_offset = max(1, min(n, requested_offset))
    was_clamped = eff_offset != requested_offset
    pct = max(0.0, min(100.0, float(power_pct)))
    limit_c = float(plant.max_delta_t_c if limit_daily_mean_heating_c is None else limit_daily_mean_heating_c)
    ff = max(0.05, float(flow_factor))

    avail_pct = [min(100.0, max(0.0, (float(mw) / plant.max_power_mw) * 100.0)) for mw in avail_mw]
    p0 = avail_pct[0] if initial_power_pct is None else min(avail_pct[0], max(0.0, float(initial_power_pct)))
    p_elec = p0
    p_therm = p0
    b_elec = avail_pct[0]
    b_therm = avail_pct[0]

    elec_mw: list[float] = []
    h50: list[float] = []
    h90: list[float] = []
    b50: list[float] = []
    b90: list[float] = []
    t_down_50: list[float] = []
    t_down_90: list[float] = []

    for i in range(n):
        cap_i = avail_pct[i]
        target_i = cap_i if (i + 1) < eff_offset else min(cap_i, pct)
        air_i = float(air_temp_c[i]) if (air_temp_c is not None and i < len(air_temp_c) and air_temp_c[i] is not None) else 25.0
        q50_i = max(plant.min_flow_clamp_m3s, float(flow_q50[i]) * ff)
        q10_i = max(plant.min_flow_clamp_m3s, float(flow_q10[i]) * ff)

        if include_ramp_inertia:
            p_elec, p_therm, _ = step_reactor_dynamics(p_elec, p_therm, target_i, 0, cap_i, plant)
            b_elec, b_therm, _ = step_reactor_dynamics(b_elec, b_therm, cap_i, 0, cap_i, plant)
        else:
            p_elec = p_therm = target_i
            b_elec = b_therm = cap_i

        mw_i = (p_elec / 100.0) * plant.max_power_mw
        dt_50 = compute_delta_t(p_therm, q50_i, air_i, plant)
        dt_90 = compute_delta_t(p_therm, q10_i, air_i, plant)
        base_50 = compute_delta_t(b_therm, q50_i, air_i, plant)
        base_90 = compute_delta_t(b_therm, q10_i, air_i, plant)

        elec_mw.append(mw_i)
        h50.append(dt_50)
        h90.append(dt_90)
        b50.append(base_50)
        b90.append(base_90)
        if plant.temp_station_is_downstream:
            t_down_50.append(float(temp_q50[i]) + (dt_50 - base_50))
            t_down_90.append(float(temp_q90[i]) + (dt_90 - base_90))
        else:
            t_down_50.append(float(temp_q50[i]) + dt_50)
            t_down_90.append(float(temp_q90[i]) + dt_90)

    # Group by Europe/Paris local calendar day (official ASN 24h mean rule)
    paris_days: dict[str, list[int]] = {}
    for i, ts_s in enumerate(timestamps_utc):
        dt_local = datetime.fromisoformat(str(ts_s).replace("Z", "+00:00")).astimezone(PARIS_TZ)
        paris_days.setdefault(dt_local.date().isoformat(), []).append(i)

    d50 = {d: sum(h50[i] for i in ix) / len(ix) for d, ix in paris_days.items()}
    d90 = {d: sum(h90[i] for i in ix) / len(ix) for d, ix in paris_days.items()}
    day_hours = {d: len(ix) for d, ix in paris_days.items()}
    worst_q90_day = max(d90, key=lambda k: d90[k])
    worst_q50_day = max(d50, key=lambda k: d50[k])

    complies_q50 = not _exceeds(d50[worst_q50_day], limit_c, plant.strict_inequality)
    complies_q90 = not _exceeds(d90[worst_q90_day], limit_c, plant.strict_inequality)
    if plant.has_legal_t_down_cap:
        td50_day = {d: sum(t_down_50[i] for i in ix) / len(ix) for d, ix in paris_days.items()}
        td90_day = {d: sum(t_down_90[i] for i in ix) / len(ix) for d, ix in paris_days.items()}
        complies_q50 = complies_q50 and not _exceeds(max(td50_day.values()), plant.max_downstream_temp_c, plant.strict_inequality)
        complies_q90 = complies_q90 and not _exceeds(max(td90_day.values()), plant.max_downstream_temp_c, plant.strict_inequality)

    target_mw_installed = (pct / 100.0) * plant.max_power_mw
    avail_at_start = float(avail_mw[eff_offset - 1])
    commitment = validate_site_commitment(plant_key, min(target_mw_installed, avail_at_start), available_site_mw=avail_at_start)

    base_mwh = sum(float(x) for x in avail_mw)
    total_mwh = sum(elec_mw)

    summary = {
        "power_pct": round(pct, 1),
        "power_pct_basis": "installed_capacity",
        "start_hour_offset": eff_offset,
        "start_hour_offset_clamped": was_clamped,
        "horizon_hours": n,
        "limit_daily_mean_heating_c": round(limit_c, 3),
        "daily_mean_timezone": "Europe/Paris",
        "daily_hours_observed_in_horizon": day_hours,
        "daily_mean_heating_q50_c": {d: round(v, 3) for d, v in d50.items()},
        "daily_mean_heating_q90_c": {d: round(v, 3) for d, v in d90.items()},
        "max_daily_heating_q50_c": round(d50[worst_q50_day], 3),
        "max_daily_heating_q90_c": round(d90[worst_q90_day], 3),
        "worst_day_paris": worst_q90_day,
        "worst_day_utc": worst_q90_day,  # legacy alias retained for dashboard compatibility
        "complies_at_q50": bool(complies_q50),
        "complies_at_q90": bool(complies_q90),
        "margin_q50_c": round(limit_c - d50[worst_q50_day], 3),
        "margin_q90_c": round(limit_c - d90[worst_q90_day], 3),
        "mean_power_mw": round(total_mwh / n),
        "energy_mwh_horizon": round(total_mwh),
        "lost_mwh_vs_published_plan": round(max(0.0, base_mwh - total_mwh)),
        "max_downstream_temp_q50_c": round(max(t_down_50), 2),
        "max_downstream_temp_q90_c": round(max(t_down_90), 2),
        "include_ramp_inertia": bool(include_ramp_inertia),
        "unit_commitment_valid": bool(commitment["is_valid"]),
        "unit_commitment_snapped_mw": round(float(commitment["snapped_mw"]), 1),
        "triggers_xenon_lockout": bool(commitment["triggers_xenon_lockout"]),
        "calibration_status": plant.calibration_status,
    }
    curves = {
        "t_idx": list(t_idx),
        "timestamps_utc": list(timestamps_utc),
        "power_mw": [round(v) for v in elec_mw],
        "heating_q50_c": [round(v, 3) for v in h50],
        "heating_q90_c": [round(v, 3) for v in h90],
        "downstream_temp_q50_c": [round(v, 2) for v in t_down_50],
        "downstream_temp_q90_c": [round(v, 2) for v in t_down_90],
    }
    return summary, curves


def find_max_compliant_setpoint(
    *,
    plant_key: str,
    timestamps_utc: Sequence[str],
    t_idx: Sequence[int],
    flow_q10: Sequence[float],
    flow_q50: Sequence[float],
    temp_q10: Sequence[float],
    temp_q50: Sequence[float],
    temp_q90: Sequence[float],
    avail_mw: Sequence[float],
    limit_daily_mean_heating_c: float | None = None,
    quantile: str = "q90",
    air_temp_c: Sequence[float | None] | None = None,
    include_ramp_inertia: bool = True,
    flow_factor: float = 1.0,
) -> tuple[float, int, dict[str, Any]]:
    """Find the highest-energy compliant `(power_pct, start_hour_offset, summary)` for `q90` or `q50`.

    Evaluates discrete PWR-valid setpoints and delayed start offsets so we never blindly
    curtail at hour 1 when a thermal breach only occurs on day 2.
    """
    plant = PLANTS[plant_key]
    n = len(timestamps_utc)
    comp_key = "complies_at_q50" if quantile == "q50" else "complies_at_q90"
    min_pct = plant.min_site_continuous_pct

    # Fast check: does full available power comply immediately?
    full_sum, _ = simulate_plant_counterfactual(
        plant_key=plant_key,
        timestamps_utc=timestamps_utc,
        t_idx=t_idx,
        flow_q10=flow_q10,
        flow_q50=flow_q50,
        temp_q10=temp_q10,
        temp_q50=temp_q50,
        temp_q90=temp_q90,
        avail_mw=avail_mw,
        power_pct=100.0,
        start_hour_offset=1,
        limit_daily_mean_heating_c=limit_daily_mean_heating_c,
        air_temp_c=air_temp_c,
        include_ramp_inertia=include_ramp_inertia,
        flow_factor=flow_factor,
    )
    if full_sum[comp_key]:
        return 100.0, 1, full_sum

    offsets = sorted({o for o in (1, 6, 12, 18, 24) if o <= n})
    best: tuple[float, float, int, dict[str, Any]] | None = None
    for off in offsets:
        for pct in range(100, -1, -1):
            if 0 < pct < min_pct:
                continue
            s, _ = simulate_plant_counterfactual(
                plant_key=plant_key,
                timestamps_utc=timestamps_utc,
                t_idx=t_idx,
                flow_q10=flow_q10,
                flow_q50=flow_q50,
                temp_q10=temp_q10,
                temp_q50=temp_q50,
                temp_q90=temp_q90,
                avail_mw=avail_mw,
                power_pct=float(pct),
                start_hour_offset=off,
                limit_daily_mean_heating_c=limit_daily_mean_heating_c,
                air_temp_c=air_temp_c,
                include_ramp_inertia=include_ramp_inertia,
                flow_factor=flow_factor,
            )
            if s[comp_key] and s["unit_commitment_valid"]:
                energy = float(s["energy_mwh_horizon"])
                if best is None or energy > best[0]:
                    best = (energy, float(pct), off, s)
                break  # lower pct at same offset only yields less energy
    if best is not None:
        return best[1], best[2], best[3]
    zero_sum, _ = simulate_plant_counterfactual(
        plant_key=plant_key,
        timestamps_utc=timestamps_utc,
        t_idx=t_idx,
        flow_q10=flow_q10,
        flow_q50=flow_q50,
        temp_q10=temp_q10,
        temp_q50=temp_q50,
        temp_q90=temp_q90,
        avail_mw=avail_mw,
        power_pct=0.0,
        start_hour_offset=1,
        limit_daily_mean_heating_c=limit_daily_mean_heating_c,
        air_temp_c=air_temp_c,
        include_ramp_inertia=include_ramp_inertia,
        flow_factor=flow_factor,
    )
    return 0.0, 1, zero_sum

# Multi-Agent Architecture: Plant Compliance Agents ↔ National Grid Coordinator

This document defines the multi-agent design for **Project Heatwave**, mirroring real French nuclear fleet operations (**CNPE site compliance ↔ EDF DOAAT / RTE national dispatch**) and mapping directly to the hackathon judging criteria (*Forecast & prescription*, *Multi-agent design*, *Langfuse observability & evals*, *ClickHouse at scale*, and *Human-in-the-loop safety*).

> **Core design rule:** LLM agents **never** invent time-series forecasts, regulatory thresholds, or thermodynamic calculations. They orchestrate four deterministic/specialized backends (see [docs/regulatory_rules_and_decisions.md](regulatory_rules_and_decisions.md) for the full 6-family rule catalog and ADRs D1–D3):
> 1. **ClickHouse** — causal history, official EDF thermal limits, and deduplicated REMIT maintenance/outage notices (`scripts/schema.sql`).
> 2. **Timestral** — probabilistic forecasts (`q10 / q50 / q90`) for uncontrolled series (`heatwave/forecaster.py`, `heatwave/tools.py`).
> 3. **Deterministic Rule Engine** — all 51 official ASN/EDF thermal rules, 57-unit `P_min`/Xenon commitment bands, `12:00 Europe/Paris` EPEX gate, CCE eligibility, and hard post-LLM Critic gate (`heatwave/rules.py`).
> 4. **Physics Engine** — deterministic upstream-to-downstream 24h daily-mean & hourly river heating, reactor ramps/inertia, and flat Day-Ahead vs. Solar-Trough vs. Intraday cost evaluation (`heatwave/physics.py`).

---

## 1. Architecture overview

```text
                  Trigger (replay step / operator question / live incident)
                                              |
                  +---------------------------+---------------------------+
                  |                           |                           |
                  v                           v                           v
      +-----------------------+   +-----------------------+   +-----------------------+
      | Plant Agent: Golfech  |   | Plant Agent:          |   | Plant Agent:          |
      | (Garonne • closed)    |   | Saint-Laurent (Loire) |   | Tricastin (Rhône)     |
      | - ClickHouse SQL      |   | - ClickHouse SQL      |   | - ClickHouse SQL      |
      | - Timestral T_up, Q   |   | - Timestral T_up, Q   |   | - Timestral T_up, Q   |
      | - heatwave/physics.py |   | - heatwave/physics.py |   | - heatwave/physics.py |
      +-----------+-----------+   +-----------+-----------+   +-----------+-----------+
                  | PlantReport               | PlantReport               | PlantReport
                  +---------------------------+---------------------------+
                                              |
                                              v
                  +-------------------------------------------------------+
                  |    National Grid & Fleet Coordinator (Mistral Large 4)|
                  |  - Queries ClickHouse: national demand, EPEX SPOT,    |
                  |    all published EDF REMIT outages/maintenances,      |
                  |    and French calendar/holidays                       |
                  |  - Runs Timestral: national demand (MW) & EPEX SPOT   |
                  |  - Arbitrates across plants: Day-Ahead modulation vs  |
                  |    grid tension vs ASN derogation prep                |
                  +---------------------------+---------------------------+
                                              | NationalDispatchPrescription
                                              v
                  +-------------------------------------------------------+
                  |      Critic / Safety Gatekeeper (Mistral Large 4)     |
                  |  - Checks quantile spread (q90-q10) & stale sensors   |
                  |  - Checks missed signals (e.g. July 14 holiday, new   |
                  |    REMIT notice, Day-Ahead gate < 12h)                |
                  |  - Validates PWR physics (min load, Xenon, cooldown)  |
                  |  - Enforces Human-in-the-Loop (HITL) stop-and-ask     |
                  +---------------------------+---------------------------+
                                              |
                                              v
                       Human Operator Approval (Sandbox UI / API)
                       --> Saved to ClickHouse `agent_decisions`
                       --> Traced, costed & scored in Langfuse
```

---

## 2. Agent roles, tools & objectives

### A. Plant Compliance & Operations Agents (1 per CNPE)
- **Model:** Mistral Small / Medium (fast parallel execution per plant) or Mistral Large 4.
- **Objective:** Guarantee **ASN environmental compliance** (`T_down`, `ΔT`, flow rules) for its specific plant while preserving maximum clean MWh and respecting physical reactor limits (Carnot ceiling, REP/IPG ramps, thermal lag `τ_th = 2h`, technical minimum / Xenon-135, maneuver sobriety).
- **Tools called:**
  1. `query_plant_context(plant_key, as_of_utc)` → ClickHouse SQL on `v_edf_thermal_limits`, `edf_nuclear_fleet`, `v_edf_nuclear_notices` (filtered `issued_at <= as_of_utc`), `v_river_temperature`, `v_river_flow`, and `v_weather_hourly`.
  2. `forecast_plant_river(plant_key, as_of_utc, horizon_h, model_size)` → runs **Timestral** on upstream `T_up` and `Q` (conditioned on causal Open-Meteo forecasts), logs every forecast to `timestral_forecasts`.
  3. `evaluate_plant_schedules(plant_key, forecast_steps, current_state)` → calls `heatwave.physics.find_optimal_schedule(...)` to obtain exact counterfactual options (`q90`-safe Day-Ahead plan, `q50` median plan, conservative plan, immediate Intraday fallback).
- **Does NOT make the final national call** — returns a structured `PlantReport` with local risk and candidate schedules to the National Coordinator.

### B. National Grid & Fleet Coordinator
- **Model:** **Mistral Large 4** (primary orchestrator).
- **Objective:** Balance **national electricity supply vs. demand** at minimum economic & grid-security risk by coordinating all plants together.
- **Tools called:**
  1. `query_national_grid_context(as_of_utc)` → ClickHouse SQL on `v_grid_hourly`, all active/upcoming nuclear maintenance & outage notices (`v_edf_nuclear_notices` with `issued_at <= as_of_utc` — how many GW of the French fleet are already offline), and French calendar/public holidays.
  2. `forecast_national_market(as_of_utc, horizon_h, model_size)` → runs **Timestral** on national **demand (MW)** and **EPEX SPOT (€/MWh)** (`q10 / q50 / q90`), stored in `timestral_forecasts`.
- **How it arbitrates across plants:**
  - **Relaxed grid** (moderate demand, low/midday solar spot prices, healthy fleet margin): approves preventive **Day-Ahead (≥ 12h, 0 € Intraday penalty)** modulations on at-risk plants to cover `q90` with zero ASN derogations.
  - **Tight national grid** (concurrent heatwaves across rivers + multiple reactors in maintenance + evening peak > 450 €/MWh): avoids cutting every plant simultaneously during peak hours. Prioritizes cuts where MW-to-cooling efficiency is highest or during cheap solar midday hours, or prescribes a `q50`-targeted modulation + **RTE requisition / temporary ASN derogation prep** on the grid-critical plant.

### C. Critic / Safety Gatekeeper
- **Model:** Mistral Large 4 (or dedicated verifier prompt).
- **Objective:** Catch silent failures (*"all metrics look green, yet the decision is wrong"*) before presenting anything to the human operator.
- **Checks:**
  1. **Uncertainty & data freshness:** flags wide quantile spreads (`q90 - q10`), missing river stations, or stale timestamps.
  2. **Missed contextual signals:** checks French public holidays (e.g., **July 14 Bastille Day** where demand drops ~10 GW vs. normal weekdays — a real miss observed in our July 2022 backtest!), freshly published REMIT notices, and Day-Ahead gate proximity (`< 12h`).
  3. **Physical & regulatory sanity:** confirms no unit is commanded into the forbidden zone (`0 < P < min_unit_pct`) without a full shutdown decision, confirms maneuver sobriety, and verifies both `q90` and `q50` options are explicitly shown.
  4. **HITL gate:** sets `requires_human_approval = true` for every curtailment, ramp-up, or ASN derogation action. Nothing executes unsupervised.

---

## 3. Structured JSON contracts (for clean handoffs)

### `PlantReport` (Plant Agent → National Coordinator)
```json
{
  "plant_key": "golfech",
  "plant_name": "CNPE Golfech",
  "as_of_utc": "2022-07-18T23:00:00Z",
  "mode": "CRITICAL",
  "upstream_temp_c": 26.18,
  "upstream_flow_m3s": 70.1,
  "forecast_model": "Timestral-28M",
  "active_remit_notices": ["05470_EDF_T_00081234"],
  "asn_limits": {"max_t_down_c": 28.0, "max_delta_t_c": 1.25},
  "current_plan_risk_pct": 70,
  "max_t_down_q50_c": 29.16,
  "max_t_down_q90_c": 32.13,
  "options": {
    "q90_compliant": {"power_pct": 64, "lead_hours": 14, "is_day_ahead": true, "asn_risk_pct": 21, "lost_mwh": 12400, "intraday_penalty_eur": 0},
    "q50_median": {"power_pct": 78, "lead_hours": 14, "is_day_ahead": true, "asn_risk_pct": 38, "lost_mwh": 7100, "intraday_penalty_eur": 0},
    "asn_derogation_needed_for_100pct": true
  },
  "summary": "Upstream Garonne approaches 28 C with 70 m3/s flow; schedule Day-Ahead cut at H+14h or prepare ASN derogation."
}
```

### `NationalDispatchPrescription` (National Coordinator → Critic → Human Operator)
```json
{
  "decision_id": "dec_20220718_2300",
  "as_of_utc": "2022-07-18T23:00:00Z",
  "national_context": {
    "peak_demand_q50_mw": 56400,
    "peak_demand_q90_mw": 58900,
    "peak_epex_spot_q50_eur": 540,
    "offline_nuclear_remit_mw": 28400,
    "calendar_flags": ["weekday", "heatwave_alert"]
  },
  "plant_actions": [
    {
      "plant_key": "golfech",
      "action": "SCHEDULE_DAY_AHEAD_MODULATION",
      "recommended_power_pct": 64,
      "median_alternative_pct": 78,
      "lead_hours": 14,
      "asn_derogation_prep": false,
      "rationale": "Covers q90 thermal risk with 0 EUR intraday penalty; saves ~3.9 M EUR vs immediate intraday cut."
    }
  ],
  "tradeoff_summary": "Covering q90 across Golfech and Tricastin removes 1.4 GW tomorrow afternoon while keeping national margin > 4.2 GW; staying at q50 saves ~1.8 M EUR in foregone revenue but leaves a 38% ASN breach risk.",
  "requires_human_approval": true
}
```

### `CriticVerdict` (Critic Agent → Sandbox HITL UI)
```json
{
  "approved_for_hitl": true,
  "warnings": ["High EPEX SPOT tail volatility (q90-q10 > 200 EUR/MWh); re-check before 12:00 Day-Ahead gate."],
  "missed_signals_checked": ["french_public_holidays", "remit_notices_freshness", "sensor_gaps", "xenon_min_load"],
  "blocking_issues": []
}
```

---

## 4. Langfuse tracing & evaluations (20 pts rubric)

Every full decision cycle creates **one parent Langfuse trace** (`heatwave_dispatch_cycle`) containing nested spans:
1. `plant_agent.<plant_key>` → child spans for `clickhouse.sql`, `timestral.forecast`, `physics.evaluate_schedule`, `mistral.chat`
2. `national_coordinator` → child spans for `clickhouse.sql`, `timestral.forecast`, `mistral.large4`
3. `critic_gatekeeper` → child span for `mistral.large4` + deterministic checks
4. **Metadata on trace:** `cost_usd`, `total_latency_ms`, `model_size`, `plant_keys`, `hitl_status`, and a direct link exposed in the UI for the 3-minute demo.

**Scored Langfuse evaluations (attached to every trace):**
- `asn_physics_compliance` *(deterministic, 0.0–1.0)*: verifies the recommended plan respects physical ramp/min-load constraints and lowers `asn_risk_pct` (or explicitly flags ASN derogation).
- `uncertainty_tradeoff_score` *(LLM-as-a-Judge, 0.0–1.0)*: scores whether the prescription explicitly cites the `q90` vs. `q50` range, quantifies the Day-Ahead vs. Intraday economic trade-off, checks contextual signals (holidays / REMIT outages), and requests human approval.

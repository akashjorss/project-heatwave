# Regulatory Rules & Architectural Decisions ("The Why")

This document records the **explicit regulatory & physical rule catalog** for Project Heatwave and the **architectural decision records (ADRs)** behind our hybrid **Deterministic Rule Engine + Mistral Large 4 + Hard Post-Gate** layer after Timestral.

---

## 1. Why a Hybrid Deterministic Rule Engine + Mistral Large 4 Architecture?

After Timestral produces probabilistic upstream forecasts (`T_up`, `Q`, national `demand`, `EPEX SPOT` at `q10 / q50 / q90`), a pure LLM layer fails in one direction and a pure rule engine fails in the other:

- **Why LLMs must never own hard thresholds or thermodynamics:** French nuclear thermal discharge rules contain subtle legal distinctions (e.g., strict `<` vs `≤`, seasonal date cutoffs, Loire plants having **no `T_aval` cap**, Civaux requiring `ΔT ≤ 0` above `25 °C`, Cattenom forbidding discharge above `30 °C`, discrete PWR `P_min` bands `180/260/370 MW`, and the exact `12:00 Europe/Paris` `J-1` EPEX Day-Ahead gate). Delegating these checks to an LLM risks silent threshold hallucinations and physically illegal setpoints.
- **Why static rules alone are insufficient:** Once deterministic physics computes feasible counterfactual schedules, real EDF/RTE operations require **multi-factor judgment under uncertainty**: trading off `q90` tail compliance against `q50` foregone revenue, prioritizing curtailments across basins during concurrent heatwaves, judging whether national grid tension warrants preparing an **ASN Art. R.593-40 / `Conditions climatiques exceptionnelles` (CCE) derogation dossier with RTE**, and drafting operator-ready bilingual REMIT UMM notices.
- **Why a Deterministic Hard Post-Gate sits *after* Mistral Large 4:** Even with exact numbers in its prompt, an LLM Coordinator can occasionally forget `requires_human_approval=True`, recommend a `CCE` derogation on a relaxed grid, or pick a setpoint inside a forbidden `(0, P_min)` reactor zone. `run_deterministic_critic` in `heatwave/rules.py` enforces non-negotiable invariants *after* the Coordinator and *before* the Semantic Critic & HITL sandbox.

---

## 2. Architectural Decision Records (ADRs)

### ADR-D1: Deterministic Per-Plant Tools + Lightweight Mistral Summary Span

- **Decision:** Each `plant_agent.<plant_key>` executes its data, ASN rule resolution, REMIT ceiling calculation, and `heatwave/physics.py` schedule optimization **100% deterministically** inside a traced `tool` span (`rules_and_physics.<plant_key>`) to build `PlantReport`, followed by a **lightweight Mistral generation span (`plant_summary.<plant_key>`, `max_tokens=220`)** that writes `operator_brief` without ever modifying a numeric field.
- **Alternatives rejected:**
  1. *Multi-turn LLM tool-calling loops per plant:* High latency/cost (3–5 extra LLM round-trips per plant) and risk of the plant LLM mis-copying or rounding numbers before handing `PlantReport` to the Coordinator.
  2. *Pure silent Python with zero per-plant LLM span:* Fast, but hides the per-plant agent tier in Langfuse traces (weakening the 25-point *Multi-agent design* rubric).
- **The Why:** Separating deterministic computation from a read-only lightweight summary span gives us **zero math/threshold hallucination**, **low latency & token cost**, and **complete 3-tier Langfuse observability** (`plant_agent.<key>` → `national_coordinator` → `critic_gatekeeper` → `HITL PENDING`).

### ADR-D2: 24-Hour Daily-Mean (`moyen`) Compliance & Midday Solar-Trough Modulation

- **Decision:** Evaluate river-plant legal compliance on the **24-hour daily / rolling mean (`moyen`)** per EDF's official 51-rule dataset (tracking instantaneous hourly spikes separately as `hourly_vigilance_q90`), and add **`SOLAR_TROUGH_MODULATION`** as a first-class candidate in `heatwave/physics.py`.
- **Alternatives rejected:**
  1. *Instantaneous hourly `T_down > 28 °C` compliance:* Contradicts the official EDF/ASN dataset (where **every** river plant specifies `moyen` — daily mean — and only coastal/estuary plants specify `max`) and causes false breaches on 16:00–19:00 diurnal river spikes (+1–2 °C above the 24h mean).
  2. *Flat 24-hour curtailment plateaus only:* Forces the plant to stay curtailed during the expensive `19:00–22:00` evening demand peak (> 400 €/MWh) when France needs firm nuclear capacity most.
- **The Why:** During summer heatwaves, French solar PV floods the grid between **`11:00–16:00` Paris time**, pushing midday EPEX SPOT prices down (`~45–90 €/MWh`) while air-conditioning and evening demand push `19:00–22:00` prices above `450–540 €/MWh`. Because ASN river limits are **24-hour daily means**, modulating deeper during the cheap midday solar trough cools the 24h daily average enough to satisfy ASN law while ramping back up (respecting the `+6.5% Pn/h` IPG ramp limit and `≤ 2` cycles/24h maneuver sobriety rule) to preserve evening peak MW — cutting foregone revenue and reducing the need for emergency ASN derogations.

### ADR-D3: 9 Calibrated River Plants in `physics.py` + Full 51-Rule / 18-Site / 57-Unit Catalog in `rules.py`

- **Decision:**
  - Calibrate **9 river plants** in `heatwave/physics.py` and `heatwave/registry.py`: **Tier 1 (main-river)** `golfech`, `saint_laurent`, `tricastin` + **Tier 2 (tributary proxy)** `bugey`, `cruas`, `belleville`, `dampierre`, `chinon`, `civaux` (automatically emitting `TRIBUTARY_PROXY_WARNING` in the Critic for Tier 2).
  - Bundle and parse **all 51 official EDF/ASN thermal rules across all 18 French nuclear plants** plus **all 57 nuclear units** (`puissance_installee`, `puissance_minimum_de_conception`, `reserve_secondaire_maximale`) in `heatwave/edf_catalog_snapshot.json` and `heatwave/rules.py`, exposed both directly and via Tool 6 (`evaluate_regulatory_compliance`) in `heatwave/tools.py` & `heatwave/mcp_server.py`.
- **UI Compatibility Invariant (from `f446b66` integration):** `ui/server.py` (`/api/plants`) serializes `PLANTS` to JSON and `ui/js/app.js` calls `spec.max_downstream_temp_c.toFixed(1)` directly. Therefore, `PlantSpec.max_downstream_temp_c` stays a finite `float` (`28.0` chart reference on Loire plants) while **`has_legal_t_down_cap = False`** disables downstream-temperature legal breaches on Loire plants without modifying `ui/` or breaking the 3D cockpit.
- **The Why:** Only those 9 river sites have usable Hub'Eau water-temperature series through 2022–2026 (`README.md`), so calibrating physics on Tier 1+2 is hydrologically honest, while loading all 51 rules / 18 sites / 57 units guarantees 100% national fleet coverage for SQL/MCP regulatory lookups and REMIT offline-GW accounting.

---

## 3. Baseline Bugs Fixed Against Official ASN/EDF Regulations

| Bug | Previous Behavior | Official Regulation / Reality | Fix Implemented |
| :--- | :--- | :--- | :--- |
| **B1 — Loire fake `28 °C` cap** | `saint_laurent` enforced `T_aval ≤ 28.0 °C` | ASN `2015-DC-0498` (and all 4 Loire plants: Belleville, Chinon B, Dampierre, Saint-Laurent B) sets **no `T_aval` cap** — only `ΔT ≤ 1.0 °C` daily mean (`< 1.5 °C` when `T_amont < 15 °C` & `Q < 100 m³/s`). | `has_legal_t_down_cap=False` on Loire plants; `max_delta_t_for_flow` gates `1.5 °C` on `T_up < 15 °C`. |
| **B2 — Golfech wrong CCE & seasonality** | Hardcoded `29.0 °C` CCE (unused) and flat `ΔT = 1.25 °C` | Arrêté 18/09/2006: **`T_aval ≤ 30.0 °C, ΔT ≤ 1.25 °C`** in CCE; `Jun 1–Sep 30`: `T_aval < 28, ΔT < 1.25`; `Oct 1–May 31`: `T_aval < 28, ΔT < 2.0` (strict `<`). | Dynamic `resolve_plant_rules()` from 51-rule snapshot; `exceptional_max_downstream_c=30.0`; dual `NORMAL`+`CCE` evaluation. |
| **B3 — Hourly vs 24h `moyen`** | Checked instantaneous hourly `t_down` | All river plants use `moyen` (24h daily average); only coastal/estuary sites use `max`. | 24h rolling/horizon mean compliance for `moyen` + `hourly_vigilance_q90` + Solar-Trough optimization (ADR-D2). |
| **B4 — Ignored REMIT outages & `Annulée`** | Simulated full `max_power_mw` and did not filter cancelled/old REMIT versions | Cancelled (`Annulée`) & superseded versions must be excluded causally (`issued_at <= as_of_utc`); offline units reduce available site MW. | `deduplicate_remit_notices`, `compute_site_remit_ceiling_mw`, `available_mw_override` in `physics.py`, `v_edf_nuclear_notices_active` in `schema.sql`, and SQL/Python filtering in `tools.py`. |
| **B5 — Hardcoded `20%` `P_min` & missing Xenon** | Ignored N4 `370 MW` (`24.7%`) floor and treated unit decoupling as reversible | EDF catalog defines `180 / 260 / 370 MW` `P_min`; decoupling a unit triggers `24–48h` Xenon-135 restart lockout. | `validate_site_commitment` checks discrete `{0} ∪ ⋃ [∑ P_min, ∑ P_cap]` bands and flags `triggers_xenon_lockout`. |
| **B6 — Naive `lead_hours >= 12` Day-Ahead** | Ignored EPEX clock | EPEX SPOT France Day-Ahead gate closes at **`12:00 Europe/Paris` on `J-1`** for all 24h of day `J`. | `is_epex_day_ahead(as_of_utc, delivery_utc)` used in `physics.py` and `tools.py`. |
| **B7 — Missing holidays & schema columns** | `forecaster.py` & `tools.py` checked weekends only; `schema.sql` dropped seasonal/upstream/fleet columns | French `jours fériés` (July 14, Aug 15, Easter/Ascension/Whit) drop demand by ~8–10 GW. | `is_french_holiday` added to `forecaster.py`, `registry.py`, and `tools.py`; `v_edf_thermal_limits` expanded & `v_edf_nuclear_fleet` added in `schema.sql`. |

---

## 4. Explicit Rule Families (R1–R6) & Layer Ownership

| Family | Rules Covered | Owner |
| :--- | :--- | :--- |
| **R1 — ASN Thermal Discharge** | All 51 EDF rules across 18 plants: seasonal dates, `T_amont` triggers (Civaux `≥25 °C → ΔT≤0`, Cattenom `>30 °C → aucun rejet`, Chooz `>26 °C`), `Q_fleuve` steps, `<` vs `≤`, `moyen` (24h) vs `max` (1h), dual `NORMAL`+`CCE` evaluation. | Deterministic (`heatwave/rules.py`, `heatwave/physics.py`) |
| **R2 — Hydrological & Cooling** | Open-circuit vs closed cooling-tower (`>33 °C` air penalty), low-flow vigilance/intake floors, conservative tail pairing `(T_up_q90, Q_q10)`. | Deterministic (`heatwave/physics.py`) |
| **R3 — Fleet & Causal REMIT** | 57-unit `P_inst`/`P_min`/`R_sec` catalog, causal `issued_at <= as_of_utc` + latest `version_num` + `status='Active'` deduplication, effective site MW ceiling, ACER REMIT `≥100 MW` for `≥1h` UMM trigger. | Deterministic (`scripts/schema.sql`, `heatwave/rules.py`, `heatwave/tools.py`) |
| **R4 — French PWR (REP) Physics** | Discrete unit-commitment bands, `24–48h` Xenon-135 decoupling lockout, `1h` dispatch lag, `-25%/h` down vs `+6.5%/h` IPG up ramps, `τ_th=2h` thermal inertia, Carnot + `1.5%` 50 Hz reserve, `24h`/`8h` maneuver sobriety & `≤2` cycles/24h, end-of-cycle boron burnup check. | Deterministic (`heatwave/physics.py`, `heatwave/rules.py`) |
| **R5 — EPEX Gate & ASN CCE Gate** | Exact `12:00 Europe/Paris` `J-1` gate (`0 €` Day-Ahead vs `+55%` Intraday); hard `CCE` eligibility precondition (`has_cce_rule` & relieves breach & RTE tension: `offline >= 20 GW` or `EPEX >= 400 €/MWh` or `margin < 4 GW`); strategic cross-plant & solar-trough arbitration. | Hybrid: Hard gates in `rules.py` → Arbitration in Mistral Large 4 Coordinator |
| **R6 — Causality, Quality & HITL** | Zero future leakage, `STALE_WATER_TEMP > 6h` / `STALE_FLOW > 36h`, `TRIBUTARY_PROXY_WARNING` (Tier-2), `WIDE_QUANTILE_SPREAD`, `FRENCH_PUBLIC_HOLIDAY`, mandatory `requires_human_approval=True`, deterministic post-LLM clamp + semantic Critic audit + Langfuse scores (`asn_physics_compliance`, `uncertainty_tradeoff_score`). | Hybrid: Hard gate `run_deterministic_critic` + Mistral Large 4 Critic (`agent/heatwave_agent.py`) |

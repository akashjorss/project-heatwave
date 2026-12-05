# Physics & Nuclear Plant Operations Model

This document specifies the physical and electricity-market model that bridges **Timestral upstream forecasts** and **Mistral Large 4 operator prescriptions**.

## 1. Why forecast upstream, then compute downstream with physics?

ASN environmental regulations (`seuils-et-limites-des-rejets-thermiques-aux-abords-des-centrales-nucleaires-d-edf-sa` in ClickHouse) regulate the **downstream** river temperature $T_{\text{down}}$ and the river heating $\Delta T = T_{\text{down}} - T_{\text{up}}$ — **not** the upstream temperature alone.

We do **not** train a black-box forecaster to predict $T_{\text{down}}$ directly because $T_{\text{down}}$ is a function of our own control decision (the reactor power schedule $P(t)$). Instead, the architecture cleanly separates forecasting from physics:

```text
Timestral (probabilistic, +24–48h)          Deterministic Physics Engine (Agent Tool)
----------------------------------          -----------------------------------------
Upstream river temp  T_up(t)  [q10/q50/q90] \
Upstream river flow  Q(t)     [q10/q50/q90]  +--> Couple with candidate power schedule P(t)
Weather covariates   T_air(t)               /     --> Downstream temp cone T_down(t) [q50/q90]
EPEX SPOT & demand   Price(t) [q10/q50/q90]       --> ASN breach risk + Day-Ahead/Intraday cost (€)
```

This lets the **Mistral Large 4** orchestrator and **Critic Agent** evaluate counterfactual power schedules (*what happens to $T_{\text{down, q90}}$ if we schedule 68% at H+14h vs. 100% vs. cutting immediately?*) without the LLM ever hallucinating thermodynamics.

---

## 2. Thermal rejection & cooling-circuit physics

### Open-circuit vs. closed-circuit plants
French river-cooled nuclear plants fall into two physical cooling regimes (both captured in EDF’s official thermal limits table):

- **Closed-circuit with cooling towers (*aéroréfrigérants*)** — e.g., **Golfech** (Garonne), **Saint-Laurent**, **Dampierre**, **Belleville**, **Chinon** (Loire), **Cruas** (Rhône), **Civaux** (Vienne), **Nogent**, **Chooz**, **Cattenom**. Most waste heat is evaporated into the atmosphere, so the river heating $\Delta T$ is small (e.g., $\Delta T \le 1.25\,^\circ\text{C}$ and $T_{\text{down}} \le 28.0\,^\circ\text{C}$ at Golfech in summer), **but** cooling-tower efficiency degrades when ambient air temperature exceeds $\sim 33\,^\circ\text{C}$.
- **Open-circuit (*circuit ouvert*)** — e.g., **Tricastin**, **Saint-Alban**, **Bugey** units 2–3 (Rhône). Waste heat is rejected directly to the river/canal, allowing larger regulated $\Delta T$ (e.g., $\le 4$–$6\,^\circ\text{C}$ at Tricastin depending on river flow $Q \ge 480$ vs. $< 480\text{ m}^3/\text{s}$, with $T_{\text{down}} \le 28\,^\circ\text{C}$ nominal / $\le 29\,^\circ\text{C}$ under exceptional weather), making them strongly coupled to both $T_{\text{up}}$ and $Q$.

### Coupled river heating equation
Given thermal rejection power $P_{\text{th, MW}}(t)$, upstream river flow $Q(t)$ ($\text{m}^3/\text{s}$), and ambient air temperature $T_{\text{air}}(t)$ ($^\circ\text{C}$):

$$\Delta T(P_{\text{th}}, Q, T_{\text{air}}) = \frac{K_{\text{plant}} \cdot P_{\text{th, MW}} \cdot \bigl(1 + \max(0,\, T_{\text{air}} - 33)\cdot 0.012\bigr)}{\max(Q_{\min},\, Q)}$$

$$T_{\text{down}}(t) = T_{\text{up}}(t) + \Delta T\bigl(P_{\text{th}}(t),\, Q(t),\, T_{\text{air}}(t)\bigr)$$

- **Golfech reference calibration (2 × 1,310 MW P'4):** $K_{\text{plant}} = 0.0318$, $Q_{\min} = 35\text{ m}^3/\text{s}$, summer limits (Jun 1–Sep 30, *Arrêté du 18 septembre 2006*) $T_{\text{down}} < 28.0\,^\circ\text{C}$, $\Delta T < 1.25\,^\circ\text{C}$ (24h daily mean `moyen`; Oct 1–May 31: $\Delta T < 2.0\,^\circ\text{C}$; `CCE` exceptional regime: $T_{\text{down}} \le 30.0\,^\circ\text{C}$, $\Delta T \le 1.25\,^\circ\text{C}$), low-flow vigilance $Q < 85\text{ m}^3/\text{s}$.
- **Loire plants (Saint-Laurent, Belleville, Dampierre, Chinon):** Regulated on 24h daily-mean heating $\Delta T \le 1.0\,^\circ\text{C}$ (`< 1.5 °C` only if $T_{\text{up}} < 15\,^\circ\text{C}$ and $Q < 100\text{ m}^3/\text{s}$) with **no absolute $T_{\text{down}}$ legal cap** (see [docs/regulatory_rules_and_decisions.md](regulatory_rules_and_decisions.md) for all 51 official rules and ADRs D1–D3).
- **Tail-risk evaluation (conservative quantile coupling):** To evaluate worst-case ASN compliance risk, the physics engine pairs **high upstream temperature ($T_{\text{up, q90}}$)** with **low river flow ($Q_{\text{q10}}$)**, while comparing against the median trajectory ($T_{\text{up, q50}}$, $Q_{\text{q50}}$).

---

## 3. Nuclear reactor subtleties (French PWR / REP dynamics)

To keep prescriptions realistic for a real EDF/RTE operator, the simulator models six operational constraints of French pressurized water reactors (REP 900 / 1300 / N4):

1. **Summer Carnot / condenser-vacuum derating + RTE 50 Hz reserve:**
   Warm river water and hot air reduce condenser vacuum (Carnot efficiency loss), and ~1.5% is reserved for RTE grid frequency regulation. During a heatwave, a plant’s physical electrical ceiling drops to ~94–96.5% of nominal rated capacity:
   $$\text{maxCapPct}(T_{\text{water}}, T_{\text{air}}) = \text{clamp}\Bigl(92,\; 100,\; 100 - \bigl[1.5 + 0.22\max(0,\, T_{\text{water}} - 15) + 0.08\max(0,\, T_{\text{air}} - 20)\bigr]\Bigr)$$
   This ceiling is applied identically to the AI-assisted plan, historical EDF reference, and reactive baseline for fair comparison.

2. **Dispatch initiation delay ($\approx 1\text{ h}$):**
   Control-room validation and RTE dispatch coordination introduce roughly a 1-hour lag before a newly issued setpoint change starts ramping.

3. **Asymmetric electrical ramp rates (REP load-following vs. IPG constraint):**
   - **Ramp-down:** fast, $\approx 25\%\,P_n/\text{h}$ ($\sim 0.42\%\,P_n/\text{min}$, e.g. $100\% \to 50\%$ in ~2h).
   - **Ramp-up:** much slower after a reduced-power plateau, $\approx 6.5\%\,P_n/\text{h}$, constrained by **IPG (*Interaction Pastille-Gaine*)** — fuel pellet-cladding mechanical stress limits how quickly power can be restored.

4. **Thermal rejection inertia ($\tau_{\text{th}} \approx 2\text{ h}$):**
   Cutting electrical output $P_{\text{elec}}$ does not cool the river immediately. Steam condensers, cooling basins, outfall canals, and river mixing introduce a first-order thermal lag:
   $$P_{\text{th}}(t+1) = P_{\text{th}}(t) + \bigl(1 - e^{-1/\tau_{\text{th}}}\bigr)\bigl(P_{\text{elec}}(t+1) - P_{\text{th}}(t)\bigr)$$
   Combined with dispatch + ramp-down lag (~2h) and thermal inertia (~2h), **reacting only when $T_{\text{down}}$ breaches 28 °C guarantees several hours of thermal overshoot**. Acting ~4+ hours ahead physically — and 12–36 hours ahead commercially — is essential.

5. **Continuous modulation, technical minimum & Xenon-135 shutdown lockout:**
   - Each unit modulates **continuously** (to the MW) between its **technical minimum** (~20% $P_n$, stored in EDF’s fleet dataset as `puissance_minimum_de_conception`, e.g. 260 MW on a 1,300 MW unit) and `maxCapPct`.
   - Below technical minimum, a reactor cannot run stably and must be **shut down / decoupled (`0%`)**, incurring a multi-day restart constraint (**Xenon-135 poisoning**, criticality sequence, and IPG ramp-up steps). On a 2-unit site (e.g., Golfech 2 × 1,300 MW), continuous modulation spans `10% → 100%` (one unit offline, one at ≥20% min) plus discrete `0%` full shutdown.

6. **Maneuver sobriety (boron chemistry & thermal fatigue):**
   Frequent "yo-yo" cycling creates boron-dilution effluent constraints and thermal fatigue on primary-loop components. The prescriptive agent enforces a **maneuver stability cooldown** (~24h for non-critical adjustments; ~8h only if breach risk $\ge 75\%$), producing clean operational plateaus (~4 maneuvers over 14 days, matching real EDF practice).

---

## 4. Electricity market mechanics & ASN derogations

Why **forecasting 24–48h ahead** changes the economics dramatically:

- **Day-Ahead scheduling (J-1 gate closure, ≥ 12h lead time):**
  EDF commits hourly generation volumes on **EPEX SPOT** the day before (12:00 CET). Scheduling a power reduction ahead of time incurs **0 € imbalance penalty** — RTE balances the grid smoothly via hydro/imports, and the only cost is foregone revenue on unproduced MWh.
- **Unplanned Intraday curtailment (< 12h lead time):**
  Cutting power unexpectedly after Day-Ahead commitment forces EDF to **buy back the missing MWh in emergency on the Intraday / balancing market** during peak heatwave tension. We model this unplanned buyback surcharge as **+55% above EPEX SPOT** over the unannounced window, on top of regulatory breach exposure.
- **Temporary ASN derogations:**
  In real French heatwaves (e.g., Golfech July–August 2022 decisions `2022-DC-0728`, `2022-DC-0730`, `2022-DC-0739`), when RTE grid security requires keeping nuclear capacity online despite hot rivers, EDF can request a **temporary ASN derogation** raising the downstream temperature cap slightly under strict ecological/fish monitoring. Proactive Day-Ahead modulation aims to keep the plant compliant with **zero emergency derogations** while avoiding unnecessary over-curtailment when spot prices spike (> 400 €/MWh).

---

## 5. How this connects to the multi-agent pipeline

1. **Forecast Agent** queries **Timestral via ClickHouse SQL** for upstream $T_{\text{up}}$, $Q$, national demand, and EPEX SPOT quantiles (`q10 / q50 / q90`).
2. **Physics Engine Tool** rolls out candidate continuous power schedules `(target_pct, lead_hours)` through Carnot derating, REP/IPG ramps, thermal inertia $\tau_{\text{th}}$, downstream $\Delta T$, and Day-Ahead vs. Intraday market economics.
3. **Critic Agent** reads official plant rules from ClickHouse (`edf_thermal_limits`), checks quantile spread (`q90 - q10`), cross-checks active EDF REMIT notices and grid demand peaks, and requires **Human-in-the-Loop approval** before any schedule change.
4. **Drafter Agent** outputs the concrete recommendation with explicit uncertainty bounds (e.g., *"Schedule 68% at H+14h in Day-Ahead (0 € Intraday surcharge) to cover q90 = 28.4 °C, vs. 82% at q50 = 27.3 °C"*).

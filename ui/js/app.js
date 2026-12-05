/**
 * Project Heatwave — Control Room Application Controller
 *
 * Coordinates:
 *  - Live 3D nuclear power plant scene (PlantScene3D) + 3D projected telemetry pins
 *  - Timestral quantile & physics cone charts (CockpitCharts)
 *  - Hybrid Python backend sync (`heatwave/physics.py` via `/api/evaluate` & `/api/decisions`)
 *  - Multi-agent pipeline inspector, HITL approval actions, decision history & replay
 */

(function () {
  "use strict";

  const HD = window.HeatwaveData;

  const state = {
    backendOnline: false,
    clickhouseOnline: false,
    clickhouseRows: 0,
    plants: JSON.parse(JSON.stringify(HD.DEFAULT_PLANTS)),
    scenarioId: "jul_2022",
    scenarioData: null,
    activePlant: "golfech",
    curIdx: 132,
    playing: false,
    speed: 1, // 1x or 4x
    playTimer: null,

    // Per-plant live reactor state & operator scheduled orders
    reactorState: {
      golfech: { pElec: 94.8, pTherm: 94.8, targetPct: 100.0, delayH: 0, orders: [] },
      saint_laurent: { pElec: 95.2, pTherm: 95.2, targetPct: 100.0, delayH: 0, orders: [] },
      tricastin: { pElec: 95.6, pTherm: 95.6, targetPct: 100.0, delayH: 0, orders: [] },
    },

    // Counterfactual manual sandbox controls
    customOverlay: false,
    customPowerPct: 72,
    customLeadH: 14,

    // UI selection state
    selectedPipeStage: "plant", // "plant" | "coordinator" | "critic"
    showJson: true,
    histFilter: "all",
    expandedHistId: null,
    decisionHistory: HD.getInitialDecisionHistory(),
    latestCycle: null,
    latestEvals: {},
    latestCustomEval: null,
    apiEvalController: null,
  };

  // DOM helpers
  const $ = (id) => document.getElementById(id);
  let scene3d = null;
  let charts = null;

  function showToast(msg, borderColor = "#22c55e") {
    const el = $("toast");
    el.textContent = msg;
    el.style.borderColor = borderColor;
    el.classList.add("visible");
    clearTimeout(showToast._t);
    showToast._t = setTimeout(() => el.classList.remove("visible"), 3400);
  }

  function formatEur(val) {
    if (Math.abs(val) >= 1e6) return `${(val / 1e6).toFixed(2)} M€`;
    if (Math.abs(val) >= 1e3) return `${Math.round(val / 1e3)} k€`;
    return `${Math.round(val)} €`;
  }

  // ===== BACKEND & CLICKHOUSE BRIDGE =====
  async function checkBackend() {
    try {
      const res = await fetch("/api/health", { cache: "no-store" });
      if (!res.ok) return;
      const health = await res.json();
      if (health.status === "ok") {
        state.backendOnline = true;
        if (health.clickhouse && health.clickhouse.connected) {
          state.clickhouseOnline = true;
          state.clickhouseRows = health.clickhouse.total_rows || 0;
          const mRows = (state.clickhouseRows / 1e6).toFixed(1);
          $("npEngine").textContent = `ClickHouse (${mRows}M) + physics.py`;
          $("npEngine").style.color = "#22c55e";
        } else {
          $("npEngine").textContent = "heatwave/physics.py";
          $("npEngine").style.color = "#38bdf8";
        }
        // Sync plant specs directly from heatwave/physics.py
        const pRes = await fetch("/api/plants");
        if (pRes.ok) {
          const serverPlants = await pRes.json();
          Object.keys(serverPlants).forEach((k) => {
            if (state.plants[k]) Object.assign(state.plants[k], serverPlants[k]);
          });
        }
      }
    } catch (_err) {
      state.backendOnline = false;
      $("npEngine").textContent = "Sandbox Local";
      $("npEngine").style.color = "#38bdf8";
    }
  }

  async function syncPhysicsWithBackend(plantKey, forecast) {
    if (!state.backendOnline) return;
    if (state.apiEvalController) state.apiEvalController.abort();
    state.apiEvalController = new AbortController();

    const rs = state.reactorState[plantKey];
    const obs = state.scenarioData.plants[plantKey][state.curIdx];
    const body = {
      plant_key: plantKey,
      cur_idx: state.curIdx,
      cur_elec_pct: rs.pElec,
      cur_therm_pct: rs.pTherm,
      cur_delay_h: rs.delayH,
      cur_target_pct: rs.targetPct,
      scheduled_orders: rs.orders,
      cur_water_temp_c: obs.tUp,
      cur_air_temp_c: obs.airTempC,
      cur_flow_m3s: obs.flowM3s,
      forecast: forecast.map((f) => ({
        step: f.step,
        h: f.h,
        temp_q10: f.temp_q10,
        temp_q50: f.temp_q50,
        temp_q90: f.temp_q90,
        flow_q10: f.flow_q10,
        flow_q50: f.flow_q50,
        flow_q90: f.flow_q90,
        price_q50: f.price_q50,
        air_temp_c: f.air_temp_c,
        timestamp: f.timestamp,
      })),
      custom_order: { target_pct: state.customPowerPct, lead_hours: state.customLeadH },
    };

    try {
      const res = await fetch("/api/evaluate", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
        signal: state.apiEvalController.signal,
      });
      if (!res.ok) return;
      const pyEval = await res.json();
      state.latestEvals[plantKey] = pyEval;
      if (pyEval.custom_evaluation) {
        state.latestCustomEval = pyEval.custom_evaluation;
      }
      // Refresh UI smoothly with authoritative Python results
      renderAfterEvaluation(false);
    } catch (_err) {
      // Ignore aborted requests when scrubbing quickly
    }
  }

  // ===== SCENARIO LOADING & TIME PROGRESSION =====
  async function loadScenario(scenarioId) {
    state.scenarioId = scenarioId;
    let loadedLive = false;

    if (state.backendOnline && state.clickhouseOnline) {
      showToast(`Chargement ClickHouse Cloud (${scenarioId})...`, "#38bdf8");
      try {
        const res = await fetch(`/api/scenario/${scenarioId}`);
        if (res.ok) {
          const liveData = await res.json();
          if (liveData && liveData.hours && liveData.hours.length > 48) {
            state.scenarioData = liveData;
            loadedLive = true;
            showToast(
              `✓ ClickHouse Cloud : ${liveData.hours.length}h réelles (${liveData.query_latency_ms} ms · ${liveData.remit_notices.length} avis REMIT)`,
              "#22c55e"
            );
          }
        }
      } catch (_err) {
        // Fallback below
      }
    }

    if (!loadedLive) {
      state.scenarioData = HD.buildScenarioSeries(scenarioId);
    }

    const sc = state.scenarioData.meta;
    state.activePlant = sc.defaultPlant;
    state.curIdx = sc.defaultHour;

    // Reset reactor states cleanly
    Object.keys(state.reactorState).forEach((pk) => {
      const obs = state.scenarioData.plants[pk][state.curIdx];
      const cap = HD.computeCarnotMaxPct(obs.tUp, obs.airTempC);
      state.reactorState[pk] = { pElec: cap, pTherm: cap, targetPct: 100.0, delayH: 0, orders: [] };
    });

    const scrubber = $("timeScrubber");
    scrubber.min = 24;
    scrubber.max = sc.totalHours - 1;
    scrubber.value = state.curIdx;

    renderLandmarkPills();
    selectPlant(state.activePlant, true);
  }

  function stepReplay(deltaH) {
    const sc = state.scenarioData.meta;
    const nextIdx = Math.max(24, Math.min(sc.totalHours - 1, state.curIdx + deltaH));
    if (nextIdx === state.curIdx) {
      if (state.playing) togglePlay();
      return;
    }

    // Advance reactor physics step-by-step if stepping forward by 1h
    if (deltaH === 1) {
      Object.keys(state.plants).forEach((pk) => {
        const spec = state.plants[pk];
        const rs = state.reactorState[pk];
        const obs = state.scenarioData.plants[pk][nextIdx];
        const cap = HD.computeCarnotMaxPct(obs.tUp, obs.airTempC);

        rs.orders.forEach((o) => {
          if (o.exec_h === nextIdx && o.target_pct !== rs.targetPct) {
            rs.delayH = spec.dispatch_delay_h;
            rs.targetPct = o.target_pct;
          }
        });
        const diff = Math.min(rs.targetPct, cap) - rs.pElec;
        if (rs.delayH > 0) {
          rs.delayH -= 1;
        } else {
          const rate = diff < 0 ? spec.ramp_down_pct_per_h : spec.ramp_up_pct_per_h;
          rs.pElec = Math.abs(diff) <= rate ? Math.min(rs.targetPct, cap) : rs.pElec + Math.sign(diff) * rate;
        }
        const alpha = 1 - Math.exp(-1 / spec.thermal_lag_tau_h);
        rs.pTherm = rs.pTherm + alpha * (rs.pElec - rs.pTherm);
      });
    }

    state.curIdx = nextIdx;
    $("timeScrubber").value = nextIdx;
    recomputeAll();
  }

  function selectPlant(plantKey, forceRebuild = false) {
    state.activePlant = plantKey;
    document.querySelectorAll(".plant-pill").forEach((b) => {
      b.classList.toggle("active", b.dataset.plant === plantKey);
    });
    if (scene3d && (forceRebuild || scene3d.plantKey !== plantKey)) {
      scene3d.setPlant(plantKey);
    }
    recomputeAll();
  }

  // ===== CORE EVALUATION CYCLE =====
  function recomputeAll() {
    const pk = state.activePlant;
    const forecastsByPlant = {};

    // Evaluate all 3 CNPEs (fast JS mirror for 60fps reactivity)
    Object.keys(state.plants).forEach((k) => {
      const spec = state.plants[k];
      const rs = state.reactorState[k];
      const fc = HD.buildTimestralForecast(state.scenarioData, k, state.curIdx, 36);
      forecastsByPlant[k] = fc;
      state.latestEvals[k] = HD.findOptimalScheduleJS(
        state.curIdx, fc, rs.pElec, rs.pTherm, rs.delayH, rs.targetPct, rs.orders, spec
      );
    });

    // Evaluate custom counterfactual sandbox order
    const activeSpec = state.plants[pk];
    const activeRs = state.reactorState[pk];
    const activeFc = forecastsByPlant[pk];
    const customOrd = {
      exec_h: state.curIdx + state.customLeadH,
      target_pct: state.customPowerPct,
      booked_at_h: state.curIdx,
      source: "Operator",
    };
    const mergedCustom = [
      ...activeRs.orders.filter((o) => o.exec_h >= state.curIdx && o.exec_h < customOrd.exec_h),
      customOrd,
    ];
    state.latestCustomEval = HD.evaluateScheduledPlanJS(
      state.curIdx, activeFc, activeRs.pElec, activeRs.pTherm, activeRs.delayH, activeRs.targetPct,
      mergedCustom, activeSpec, `Manuel ${state.customPowerPct}% à H+${state.customLeadH}h`,
      state.customPowerPct, state.customLeadH
    );

    renderAfterEvaluation(true, forecastsByPlant[pk]);
  }

  function renderAfterEvaluation(triggerBackendSync, activeForecast) {
    const pk = state.activePlant;
    const spec = state.plants[pk];
    const rs = state.reactorState[pk];
    const hr = state.scenarioData.hours[state.curIdx];
    const obs = state.scenarioData.plants[pk][state.curIdx];
    const fc = activeForecast || HD.buildTimestralForecast(state.scenarioData, pk, state.curIdx, 36);
    const ev = state.latestEvals[pk];

    // Update multi-agent decision cycle
    state.latestCycle = HD.buildMultiAgentDecisionCycle(
      state.scenarioData, pk, state.curIdx, state.latestEvals, state.plants
    );

    // 1. Topbar & Fleet risk dots
    $("clockReadout").textContent = hr.label;
    Object.keys(state.plants).forEach((k) => {
      const dot = $(`dot-${k}`);
      if (!dot) return;
      const mode = state.latestEvals[k].mode;
      dot.className = "status-dot" + (mode === "CRITICAL" ? " crit" : mode === "WARNING" ? " warn" : "");
    });

    // National floating pill
    $("npDemand").textContent = `${(hr.demandMw / 1000).toFixed(1)} GW`;
    $("npEpex").textContent = `${hr.priceEur} €/MWh`;
    $("npRemit").textContent = `${(hr.offlineNuclearMw / 1000).toFixed(1)} GW`;

    // Event Alert Banner
    const alertEl = $("eventAlertPill");
    const alertTxt = $("eventAlertText");
    if (hr.isJuly14) {
      alertEl.className = "event-alert-pill visible info";
      alertTxt.textContent = "🇫🇷 14 Juillet (Jour Férié) — Critic signale chute demande -9.8 GW vs prévision brute";
    } else if (ev.mode === "CRITICAL") {
      alertEl.className = "event-alert-pill visible crit";
      alertTxt.textContent = `⚠ ALERTE THERMIQUE ${spec.shortName.toUpperCase()} — T_aval q90 projetée à ${ev.current.max_t_down_q90_c.toFixed(2)} °C (Seuil ASN ${spec.max_downstream_temp_c}°C)`;
    } else if (ev.mode === "WARNING") {
      alertEl.className = "event-alert-pill visible warn";
      alertTxt.textContent = `Vigilance ${spec.shortName} — Modulation Day-Ahead recommandée (${ev.recommended.power_pct}% à H+${ev.recommended.lead_hours}h)`;
    } else {
      alertEl.className = "event-alert-pill";
    }

    // 2. Left Dock KPIs
    const carnot = HD.computeCarnotMaxPct(obs.tUp, obs.airTempC);
    const deltaT = HD.computeDeltaT(rs.pTherm, obs.flowM3s, obs.airTempC, spec);
    const tDownNow = obs.tUp + deltaT;
    const dtLim = HD.maxDeltaTForFlow(spec, obs.flowM3s);
    const powerMw = Math.round((rs.pElec / 100) * spec.max_power_mw);

    $("leftPanelTitle").textContent = `Timestral • ${spec.name}`;
    $("coolingBadge").textContent = spec.cooling_type === "open_circuit" ? "Circuit ouvert" : "Aéroréfrigérants";
    $("kpiAsnLimit").textContent = `ASN ≤ ${spec.max_downstream_temp_c.toFixed(1)}°`;
    $("kpiTdown").textContent = `${tDownNow.toFixed(2)} °C`;
    $("kpiTdown").style.color =
      tDownNow >= spec.max_downstream_temp_c ? "#ef4444" : tDownNow >= spec.max_downstream_temp_c - 0.8 ? "#f59e0b" : "#2dd4bf";
    $("kpiTdownSub").textContent = `Pic q90 actuel : ${ev.current.max_t_down_q90_c.toFixed(2)} °C`;

    $("kpiDtLimit").textContent = `Max ${dtLim.toFixed(2)}°`;
    $("kpiDeltaT").textContent = `+${deltaT.toFixed(2)} °C`;
    $("kpiDeltaT").style.color = deltaT > dtLim ? "#ef4444" : "#f1f5fb";
    $("kpiTupSub").textContent = `T_amont : ${obs.tUp.toFixed(2)} °C`;

    $("kpiCarnot").textContent = `Carnot ${carnot.toFixed(1)}%`;
    $("kpiPower").textContent = `${powerMw.toLocaleString("fr-FR")} MW`;
    $("kpiPowerSub").textContent = `P_él ${rs.pElec.toFixed(0)}% · P_th ${rs.pTherm.toFixed(0)}% (τ=2h)`;

    $("kpiVigFlow").textContent = `Vig. ${spec.vigilance_flow_m3s} m³/s`;
    $("kpiFlow").textContent = `${obs.flowM3s.toFixed(1)} m³/s`;
    $("kpiFlow").style.color = obs.flowM3s < spec.vigilance_flow_m3s ? "#f59e0b" : "#2dd4bf";
    $("kpiAir").textContent = `Air : ${obs.airTempC.toFixed(1)} °C · ${spec.river.split(" ")[0]}`;

    // 3. Build 24h causal history slice for charts
    const history = [];
    const hStart = Math.max(0, state.curIdx - 23);
    for (let i = hStart; i <= state.curIdx; i++) {
      const hObj = state.scenarioData.hours[i];
      const pObj = state.scenarioData.plants[pk][i];
      const capI = HD.computeCarnotMaxPct(pObj.tUp, pObj.airTempC);
      const pE = i === state.curIdx ? rs.pElec : Math.min(capI, rs.pElec + (state.curIdx - i) * 0.15);
      const pT = i === state.curIdx ? rs.pTherm : pE;
      const dtI = HD.computeDeltaT(pT, pObj.flowM3s, pObj.airTempC, spec);
      history.push({
        label: hObj.label,
        shortLabel: hObj.shortLabel,
        tUp: pObj.tUp,
        tDown: pObj.tUp + dtI,
        demandMw: hObj.demandMw,
        priceEur: hObj.priceEur,
        flowM3s: pObj.flowM3s,
        pElec: pE,
        pTherm: pT,
        carnotMax: capI,
      });
    }

    const chartPayload = {
      history,
      forecast: fc,
      curTraj: ev.current_trajectory,
      recTraj: ev.recommended_trajectory,
      customTraj: state.customOverlay && state.latestCustomEval ? state.latestCustomEval.trajectory : null,
      maxDownC: spec.max_downstream_temp_c,
      vigilanceFlow: spec.vigilance_flow_m3s,
      minUnitPct: spec.min_unit_pct,
      river: spec.river,
    };

    if (charts) {
      charts.renderPrimary(chartPayload);
      charts.renderSecondary(chartPayload);
    }

    // 4. Update Counterfactual Sandbox preview
    const cusSum = state.latestCustomEval.summary;
    const prevEl = $("sandboxPreview");
    const isIntraday = state.customLeadH < spec.day_ahead_notice_h && state.customPowerPct < rs.targetPct;
    prevEl.className = "sandbox-preview" + (isIntraday ? " intraday" : "");
    prevEl.innerHTML = isIntraday
      ? `<span>Intraday (+55%) : ${formatEur(cusSum.intraday_penalty_eur)}</span><b>T_aval q90 : ${cusSum.max_t_down_q90_c.toFixed(2)} °C · Risque ${cusSum.asn_risk_pct}%</b>`
      : `<span>Day-Ahead J-1 (0 € pénalité)</span><b>T_aval q90 : ${cusSum.max_t_down_q90_c.toFixed(2)} °C · Risque ${cusSum.asn_risk_pct}%</b>`;

    // 5. Update 3D Digital Twin & Projected Telemetry Beacons
    if (scene3d) {
      scene3d.updateTelemetry({
        hourOfDay: hr.hourOfDay,
        airTempC: obs.airTempC,
        tUpC: obs.tUp,
        tDownC: tDownNow,
        deltaTC: deltaT,
        maxDownC: spec.max_downstream_temp_c,
        flowM3s: obs.flowM3s,
        vigilanceFlow: spec.vigilance_flow_m3s,
        pElecPct: rs.pElec,
        pThermPct: rs.pTherm,
        powerMw,
        riskPct: ev.current.asn_risk_pct,
      });
    }
    updateBeaconContents(spec, obs, rs, powerMw, deltaT, dtLim, tDownNow);

    // 6. Render Right Dock Multi-Agent Intelligence & Langfuse
    renderAgentDecisionPane();
    renderLangfusePane();

    // 7. Trigger authoritative Python physics engine sync asynchronously if online
    if (triggerBackendSync && state.backendOnline) {
      syncPhysicsWithBackend(pk, fc);
    }
  }

  function updateBeaconContents(spec, obs, rs, powerMw, deltaT, dtLim, tDownNow) {
    $("bValUp").textContent = `${obs.tUp.toFixed(2)} °C · ${obs.flowM3s.toFixed(0)} m³/s`;
    $("bLblReactors").textContent = `${spec.name} · ${spec.units} unités`;
    $("bValReactors").textContent = `${rs.pElec.toFixed(0)}% · ${powerMw.toLocaleString("fr-FR")} MW`;
    $("bValOutfall").textContent = `+${deltaT.toFixed(2)} °C / ${dtLim.toFixed(2)} °C`;
    $("bValDown").textContent = `${tDownNow.toFixed(2)} °C (ASN ${spec.max_downstream_temp_c}°C)`;

    const bDown = $("beacon-downstream");
    bDown.className =
      "beacon-pin" +
      (tDownNow >= spec.max_downstream_temp_c ? " crit" : tDownNow >= spec.max_downstream_temp_c - 0.8 ? " warn" : "");
  }

  // ===== RIGHT DOCK RENDERERS =====
  function renderAgentDecisionPane() {
    const cyc = state.latestCycle;
    const pk = state.activePlant;
    const ev = state.latestEvals[pk];
    const presc = cyc.coordinatorPrescription;
    const critic = cyc.criticVerdict;

    // Mode badges
    $("badgeMode").textContent = ev.mode;
    const mb = $("prescModeBadge");
    mb.textContent = ev.mode;
    mb.className = `mode-badge ${ev.mode}`;

    $("prescActionTitle").textContent = `COORDINATEUR LARGE 4 • ${presc.active_action}`;
    $("prescSummaryText").textContent = presc.tradeoff_summary;

    // Pipeline node summaries
    const critCount = Object.values(cyc.plantReports).filter((r) => r.mode === "CRITICAL" || r.mode === "WARNING").length;
    $("pnPlantMeta").textContent = critCount > 0 ? `${critCount}/3 sous tension` : "3/3 nominaux";
    $("pnCoordMeta").textContent = `${ev.recommended.power_pct}% à H+${ev.recommended.lead_hours}h`;
    $("pnCriticMeta").textContent = critic.warnings.length ? `${critic.warnings.length} alerte(s)` : "✓ Validé HITL";

    // Trade-off Comparison Matrix
    const tg = $("tradeoffGrid");
    tg.innerHTML = "";
    const cards = ev.candidates.slice(0, 4);
    cards.forEach((c, idx) => {
      const isRec = idx === 0 && ev.mode !== "NOMINAL";
      const div = document.createElement("div");
      div.className = "option-card" + (isRec ? " recommended" : "");
      div.innerHTML = `
        <div class="opt-tag" style="color:${isRec ? "var(--green)" : c.intraday_penalty_eur > 0 ? "var(--red)" : "var(--cyan)"}">
          ${isRec ? "★ Recommandé q90" : c.is_day_ahead ? "Option Day-Ahead" : c.intraday_penalty_eur > 0 ? "Intraday (+55%)" : "Référence"}
        </div>
        <div class="opt-main">${Math.round(c.power_pct)}% · H+${c.lead_hours}h</div>
        <div class="opt-stats">
          <span>T_aval q90 : <b style="color:${c.max_t_down_q90_c > 28 ? "#ef4444" : "#86efac"}">${c.max_t_down_q90_c.toFixed(2)} °C</b> (risque ${c.asn_risk_pct}%)</span>
          <span>Perte : ${Math.round(c.lost_mwh).toLocaleString("fr-FR")} MWh · Pén. ${formatEur(c.intraday_penalty_eur)}</span>
        </div>
      `;
      div.addEventListener("click", () => {
        state.customPowerPct = Math.round(c.power_pct);
        state.customLeadH = c.lead_hours;
        state.customOverlay = true;
        $("sliderPower").value = state.customPowerPct;
        $("sliderPowerVal").textContent = `${state.customPowerPct}%`;
        $("chkCustomOverlay").checked = true;
        recomputeAll();
        showToast(`Prévisualisation contrefactuelle : ${c.label}`, "#a78bfa");
      });
      tg.appendChild(div);
    });

    // Critic safety checks & warnings
    const chipsEl = $("criticChips");
    chipsEl.innerHTML = critic.checks
      .map((ch) => `<span class="check-chip ${ch.status === "warn" ? "warn" : ""}">${ch.status === "warn" ? "⚠" : "✓"} ${ch.label}</span>`)
      .join("");

    const warnEl = $("criticWarnings");
    warnEl.innerHTML = critic.warnings.length
      ? critic.warnings.map((w) => `<div class="critic-warn-item">${w}</div>`).join("")
      : `<div style="font-size:11px;color:var(--text-2);">Aucune anomalie contextuelle ni dérive de capteur détectée.</div>`;

    // Inspector JSON contract
    renderInspectorJson();
  }

  function renderInspectorJson() {
    const cyc = state.latestCycle;
    if (!cyc) return;
    const pre = $("inspectorJson");
    pre.style.display = state.showJson ? "block" : "none";
    $("btnToggleJson").textContent = state.showJson ? "Masquer JSON" : "Afficher JSON";

    if (state.selectedPipeStage === "plant") {
      $("inspectorTitle").textContent = `Contrat JSON · PlantReport (${state.activePlant})`;
      pre.textContent = JSON.stringify(cyc.plantReports[state.activePlant], null, 2);
    } else if (state.selectedPipeStage === "coordinator") {
      $("inspectorTitle").textContent = "Contrat JSON · NationalDispatchPrescription (Large 4)";
      pre.textContent = JSON.stringify(cyc.coordinatorPrescription, null, 2);
    } else {
      $("inspectorTitle").textContent = "Contrat JSON · CriticVerdict (Safety Gatekeeper)";
      pre.textContent = JSON.stringify(cyc.criticVerdict, null, 2);
    }
  }

  function renderHistoryPane() {
    $("badgeHistCount").textContent = String(state.decisionHistory.length);
    const list = $("historyList");
    list.innerHTML = "";

    const filtered = state.decisionHistory.filter((d) => {
      if (state.histFilter === "all") return true;
      if (state.histFilter === "APPROVED") return d.hitl_status === "APPROVED";
      return d.plant_key === state.histFilter;
    });

    if (!filtered.length) {
      list.innerHTML = `<div style="color:var(--text-2);font-size:11.5px;padding:12px;text-align:center;">Aucune décision pour ce filtre.</div>`;
      return;
    }

    filtered.forEach((item) => {
      const isExp = state.expandedHistId === item.decision_id;
      const card = document.createElement("div");
      card.className = "hist-card" + (isExp ? " expanded" : "");
      card.innerHTML = `
        <div class="hist-top">
          <span class="hist-time">${item.displayTime}</span>
          <div style="display:flex;gap:4px;align-items:center;">
            <span class="mode-badge ${item.mode}">${item.mode}</span>
            <span class="verdict-pill ${item.hitl_status}">${item.hitl_status}</span>
          </div>
        </div>
        <div class="hist-title">${item.plant_name} — ${item.action_label}</div>
        <div class="hist-meta">
          <span>Risque ASN : ${item.asn_risk_before}% → ${item.asn_risk_after}%</span>
          <span style="color:var(--teal);">${item.savings_label}</span>
          <span>Trace : ${item.langfuse_trace_id}</span>
        </div>
        ${
          isExp
            ? `<div class="hist-detail">
                 <div class="chain-step"><b>1. Agent Site (CNPE) :</b> ${item.chain.plant}</div>
                 <div class="chain-step coord"><b>2. Coordinateur National (Large 4) :</b> ${item.chain.coordinator}</div>
                 <div class="chain-step critic"><b>3. Critic Gatekeeper :</b> ${item.chain.critic}</div>
                 <div class="chain-step outcome"><b>4. Bilan & Validation HITL :</b> ${item.chain.outcome}${item.operator_note ? ` — <i>« ${item.operator_note} »</i>` : ""}</div>
               </div>`
            : ""
        }
      `;
      card.addEventListener("click", () => {
        state.expandedHistId = isExp ? null : item.decision_id;
        renderHistoryPane();
      });
      list.appendChild(card);
    });
  }

  function renderLangfusePane() {
    const cyc = state.latestCycle;
    if (!cyc) return;
    $("lfTraceId").textContent = cyc.traceId;
    $("evalPhysVal").textContent = cyc.evals.asn_physics_compliance.toFixed(2);
    $("evalPhysBar").style.width = `${Math.round(cyc.evals.asn_physics_compliance * 100)}%`;
    $("evalUncVal").textContent = cyc.evals.uncertainty_tradeoff_score.toFixed(2);
    $("evalUncBar").style.width = `${Math.round(cyc.evals.uncertainty_tradeoff_score * 100)}%`;
    $("lfLatency").textContent = `${cyc.evals.latency_ms.toLocaleString("fr-FR")} ms`;
    $("lfCost").textContent = `$${cyc.evals.cost_usd.toFixed(4)}`;

    const total = cyc.evals.latency_ms;
    const tree = $("lfSpanTree");
    tree.innerHTML = cyc.spans
      .map((sp) => {
        const leftPct = (sp.start / total) * 100;
        const widthPct = Math.max(4, (sp.dur / total) * 100);
        return `
          <div class="span-row">
            <div>
              <div style="color:var(--text-0);font-weight:600;">${sp.name}</div>
              <div style="color:var(--text-2);font-size:8.8px;">${sp.meta}</div>
            </div>
            <div class="span-track">
              <div class="span-bar" style="left:${leftPct}%;width:${widthPct}%;background:${sp.color};"></div>
            </div>
            <div style="text-align:right;color:var(--text-1);">${sp.dur}ms</div>
          </div>
        `;
      })
      .join("");
  }

  function renderBacktestStaticPane() {
    const tbody = $("backtestTable").querySelector("tbody");
    tbody.innerHTML = HD.BACKTEST_DATA.summary
      .map(
        (r) => `
        <tr>
          <td style="color:var(--text-0);font-weight:600;">${r.target}</td>
          <td style="color:var(--cyan);">${r.mae}</td>
          <td style="color:var(--text-2);">${r.baselineMae}</td>
          <td style="color:var(--green);font-weight:700;">${r.improv}</td>
          <td>${r.cov}</td>
        </tr>`
      )
      .join("");

    $("worstMissCard").innerHTML = `
      <div style="font-family:var(--font-mono);font-size:10px;font-weight:700;color:var(--amber);margin-bottom:4px;">
        ⚠ ${HD.BACKTEST_DATA.worstMiss.title}
      </div>
      <div style="color:var(--text-1);">${HD.BACKTEST_DATA.worstMiss.details}</div>
    `;

    const sqlContainer = $("sqlQueriesList");
    sqlContainer.innerHTML = "";
    HD.BACKTEST_DATA.sqlQueries.forEach((q, idx) => {
      const card = document.createElement("div");
      card.className = "inspector-card";
      card.innerHTML = `
        <div class="inspector-head">
          <span>${q.title}</span>
          <button class="btn xs success" data-run-sql="${idx}">▶ Exécuter</button>
        </div>
        <pre class="json-pre" style="max-height:115px;">${q.sql}</pre>
        <div id="sqlResult-${idx}" style="display:none;margin-top:4px;overflow-x:auto;"></div>
      `;
      card.querySelector(`[data-run-sql="${idx}"]`).addEventListener("click", async (e) => {
        const btn = e.currentTarget;
        const outEl = $(`sqlResult-${idx}`);
        btn.textContent = "⏳...";
        btn.disabled = true;
        try {
          const res = await fetch("/api/sql", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ sql: q.sql }),
          });
          const data = await res.json();
          if (!res.ok) throw new Error(data.error || "Erreur SQL");
          const rows = data.rows || [];
          const cols = rows.length ? Object.keys(rows[0]) : [];
          outEl.style.display = "block";
          outEl.innerHTML = `
            <div style="font-family:var(--font-mono);font-size:9px;color:var(--green);margin-bottom:3px;">
              ✓ ClickHouse Cloud : ${data.row_count} lignes en ${data.latency_ms} ms
            </div>
            ${
              cols.length
                ? `<table class="bt-table" style="font-size:9px;">
                     <thead><tr>${cols.map((c) => `<th>${c}</th>`).join("")}</tr></thead>
                     <tbody>${rows
                       .slice(0, 8)
                       .map((r) => `<tr>${cols.map((c) => `<td>${r[c] == null ? "—" : String(r[c])}</td>`).join("")}</tr>`)
                       .join("")}</tbody>
                   </table>`
                : `<div style="font-size:10px;color:var(--text-2);">0 ligne retournée.</div>`
            }
          `;
        } catch (err) {
          outEl.style.display = "block";
          outEl.innerHTML = `<div style="font-family:var(--font-mono);font-size:9.5px;color:var(--red);">Erreur : ${err.message}</div>`;
        } finally {
          btn.textContent = "▶ Exécuter";
          btn.disabled = false;
        }
      });
      sqlContainer.appendChild(card);
    });
  }

  function renderLandmarkPills() {
    const container = $("landmarkPills");
    const sc = state.scenarioData.meta;
    container.innerHTML = "";
    sc.landmarks.forEach((lm) => {
      const btn = document.createElement("button");
      btn.className = "btn xs";
      btn.title = lm.desc;
      btn.textContent = `↦ ${lm.label}`;
      btn.addEventListener("click", () => {
        state.curIdx = lm.h;
        $("timeScrubber").value = lm.h;
        recomputeAll();
        showToast(`${lm.label} — ${lm.desc}`, "#38bdf8");
      });
      container.appendChild(btn);
    });
  }

  // ===== HITL APPROVAL EXECUTION =====
  async function commitHitlDecision(verdict, targetPct, leadHours, actionLabel) {
    const pk = state.activePlant;
    const spec = state.plants[pk];
    const rs = state.reactorState[pk];
    const hr = state.scenarioData.hours[state.curIdx];
    const cyc = state.latestCycle;
    const ev = state.latestEvals[pk];
    const note = $("hitlNoteInput").value.trim();

    // Schedule order in reactor state unless rejected
    if (verdict !== "REJECTED") {
      const execH = state.curIdx + leadHours;
      const newOrd = { exec_h: execH, target_pct: targetPct, booked_at_h: state.curIdx, source: verdict };
      rs.orders = [...rs.orders.filter((o) => o.exec_h < execH), newOrd].sort((a, b) => a.exec_h - b.exec_h);
      if (leadHours === 0) {
        rs.targetPct = targetPct;
        rs.pElec = Math.max(targetPct, rs.pElec - Math.min(18, Math.abs(rs.pElec - targetPct)));
        rs.pTherm = rs.pTherm + 0.45 * (rs.pElec - rs.pTherm);
      }
    }

    const entry = {
      decision_id: `dec_${Date.now().toString(36)}_${pk}`,
      as_of_utc: hr.iso,
      displayTime: hr.label,
      plant_key: pk,
      plant_name: spec.name,
      mode: ev.mode,
      hitl_status: verdict,
      action_label: actionLabel,
      recommended_power_pct: targetPct,
      lead_hours: leadHours,
      asn_risk_before: ev.current.asn_risk_pct,
      asn_risk_after: verdict === "REJECTED" ? ev.current.asn_risk_pct : ev.recommended.asn_risk_pct,
      savings_label:
        cyc.coordinatorPrescription.intraday_savings_eur > 0 && leadHours >= spec.day_ahead_notice_h
          ? `+${formatEur(cyc.coordinatorPrescription.intraday_savings_eur)} vs Intraday`
          : verdict === "DEROGATION"
          ? "Dossier ASN ouvert"
          : "Enregistré sandbox",
      operator_note: note || "Validation manuelle depuis le poste de pilotage.",
      chain: {
        plant: cyc.plantReports[pk].summary,
        coordinator: cyc.coordinatorPrescription.tradeoff_summary,
        critic: cyc.criticVerdict.warnings[0] || "Tous les contrôles Critic validés (Xénon, REMIT, J-1, capteurs).",
        outcome: `Ordre ${verdict} consigné dans l'historique (trace ${cyc.traceId}).`,
      },
      langfuse_trace_id: cyc.traceId,
    };

    state.decisionHistory.unshift(entry);
    state.expandedHistId = entry.decision_id;
    $("hitlNoteInput").value = "";
    renderHistoryPane();
    recomputeAll();

    // Persist to Flask backend if online
    if (state.backendOnline) {
      fetch("/api/decisions", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(entry),
      }).catch(() => {});
    }

    const colorMap = { APPROVED: "#22c55e", OVERRIDDEN: "#a78bfa", DEROGATION: "#f59e0b", REJECTED: "#ef4444" };
    showToast(`✓ Décision HITL enregistrée (${verdict}) : ${actionLabel}`, colorMap[verdict] || "#22c55e");
  }

  // ===== PLAYBACK LOOP & 3D BEACON SYNC =====
  function togglePlay() {
    state.playing = !state.playing;
    $("btnPlayPause").textContent = state.playing ? "⏸" : "▶";
    clearInterval(state.playTimer);
    if (state.playing) {
      state.playTimer = setInterval(() => stepReplay(1), state.speed === 4 ? 420 : 1200);
    }
  }

  function sync3DBeaconsLoop() {
    if (scene3d) {
      const show = scene3d.layers.beacons;
      $("beacons-layer").style.display = show ? "block" : "none";
      if (show) {
        const proj = scene3d.getProjectedAnchors();
        ["upstream", "reactors", "outfall", "downstream"].forEach((k) => {
          const el = $(`beacon-${k}`);
          const p = proj[k];
          if (!el || !p) return;
          el.style.opacity = p.visible ? "1" : "0";
          el.style.left = `${p.x}px`;
          el.style.top = `${p.y}px`;
        });
      }
    }
    requestAnimationFrame(sync3DBeaconsLoop);
  }

  // ===== EVENT WIRING =====
  function wireEvents() {
    // Fleet CNPE pills
    document.querySelectorAll(".plant-pill").forEach((btn) => {
      btn.addEventListener("click", () => selectPlant(btn.dataset.plant));
    });

    // Scenario & transport
    $("scenarioSelect").addEventListener("change", (e) => loadScenario(e.target.value));
    $("btnStepBack").addEventListener("click", () => stepReplay(-1));
    $("btnStepFwd").addEventListener("click", () => stepReplay(1));
    $("btnPlayPause").addEventListener("click", togglePlay);
    $("btnSpeed").addEventListener("click", () => {
      state.speed = state.speed === 1 ? 4 : 1;
      $("btnSpeed").textContent = `${state.speed}×`;
      if (state.playing) {
        clearInterval(state.playTimer);
        state.playTimer = setInterval(() => stepReplay(1), state.speed === 4 ? 420 : 1200);
      }
    });
    $("timeScrubber").addEventListener("input", (e) => {
      state.curIdx = Number(e.target.value);
      recomputeAll();
    });

    // Free 3D Mode toggle
    $("btnToggle3DFree").addEventListener("click", () => {
      const free = document.body.classList.toggle("free-3d");
      $("btnToggle3DFree").classList.toggle("active", free);
      $("btnToggle3DFree").innerHTML = free ? "<span>◫</span> Afficher Poste" : "<span>◎</span> Vue 3D Libre";
    });

    // 3D Camera Presets & Layer toggles
    document.querySelectorAll("[data-cam]").forEach((btn) => {
      btn.addEventListener("click", () => {
        document.querySelectorAll("[data-cam]").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        if (scene3d) scene3d.setCameraPreset(btn.dataset.cam);
      });
    });
    [
      ["togThermal", "thermal"],
      ["togSteam", "steam"],
      ["togBeacons", "beacons"],
    ].forEach(([id, key]) => {
      $(id).addEventListener("click", () => {
        const active = $(id).classList.toggle("active");
        if (scene3d) scene3d.setLayer(key, active);
      });
    });

    // Chart controls
    $("chkBaseline").addEventListener("change", (e) => charts.setShowBaseline(e.target.checked));
    document.querySelectorAll("#secChartTabs .seg-tab").forEach((btn) => {
      btn.addEventListener("click", () => {
        document.querySelectorAll("#secChartTabs .seg-tab").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        const mode = btn.dataset.mode;
        charts.setSecondaryMode(mode);
        $("secChartTitle").textContent =
          mode === "grid"
            ? "Demande FR (GW) & EPEX SPOT (€/MWh)"
            : mode === "power"
            ? "Puissance REP (P_él / P_th τ=2h) & Plafond Carnot"
            : `Débit Fleuve Q (m³/s) — ${state.plants[state.activePlant].river}`;
      });
    });

    // Counterfactual sandbox
    $("chkCustomOverlay").addEventListener("change", (e) => {
      state.customOverlay = e.target.checked;
      recomputeAll();
    });
    $("sliderPower").addEventListener("input", (e) => {
      state.customPowerPct = Number(e.target.value);
      $("sliderPowerVal").textContent = `${state.customPowerPct}%`;
      state.customOverlay = true;
      $("chkCustomOverlay").checked = true;
      recomputeAll();
    });
    document.querySelectorAll("#horizonTabs .seg-tab").forEach((btn) => {
      btn.addEventListener("click", () => {
        document.querySelectorAll("#horizonTabs .seg-tab").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        state.customLeadH = Number(btn.dataset.h);
        state.customOverlay = true;
        $("chkCustomOverlay").checked = true;
        recomputeAll();
      });
    });
    $("btnApplyManual").addEventListener("click", () => {
      commitHitlDecision(
        "OVERRIDDEN",
        state.customPowerPct,
        state.customLeadH,
        `Ordre Manuel ${state.customPowerPct}% à H+${state.customLeadH}h`
      );
    });

    // Right Dock Main Tabs
    document.querySelectorAll("#rightMainTabs .main-tab").forEach((btn) => {
      btn.addEventListener("click", () => {
        document.querySelectorAll("#rightMainTabs .main-tab").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        const tab = btn.dataset.tab;
        document.querySelectorAll(".tab-pane").forEach((p) => p.classList.remove("active"));
        $(`pane-${tab}`).classList.add("active");
      });
    });

    // Multi-agent pipeline stage selector
    document.querySelectorAll(".pipe-node").forEach((btn) => {
      btn.addEventListener("click", () => {
        document.querySelectorAll(".pipe-node").forEach((b) => b.classList.remove("selected"));
        btn.classList.add("selected");
        state.selectedPipeStage = btn.dataset.stage;
        renderInspectorJson();
      });
    });
    $("btnToggleJson").addEventListener("click", () => {
      state.showJson = !state.showJson;
      renderInspectorJson();
    });

    // HITL Approval Buttons
    $("btnApproveQ90").addEventListener("click", () => {
      const rec = state.latestEvals[state.activePlant].recommended;
      commitHitlDecision("APPROVED", rec.power_pct, rec.lead_hours, `Plan q90 approuvé : ${rec.power_pct}% à H+${rec.lead_hours}h`);
    });
    $("btnApproveQ50").addEventListener("click", () => {
      const ev = state.latestEvals[state.activePlant];
      const med = ev.candidates[1] || ev.recommended;
      commitHitlDecision("OVERRIDDEN", med.power_pct, med.lead_hours, `Alternative q50 choisie : ${med.power_pct}% à H+${med.lead_hours}h`);
    });
    $("btnPrepDerog").addEventListener("click", () => {
      const rs = state.reactorState[state.activePlant];
      commitHitlDecision("DEROGATION", Math.round(rs.pElec), 12, `Maintien ${Math.round(rs.pElec)}% + Préparation Dérogation ASN`);
    });
    $("btnRejectPlan").addEventListener("click", () => {
      const rs = state.reactorState[state.activePlant];
      commitHitlDecision("REJECTED", Math.round(rs.targetPct), 0, "Prescription rejetée — maintien plan actuel");
    });

    // History Filters
    document.querySelectorAll("#histFilters .btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        document.querySelectorAll("#histFilters .btn").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        state.histFilter = btn.dataset.filter;
        renderHistoryPane();
      });
    });

    // Re-render charts smoothly on window resize
    window.addEventListener("resize", () => {
      if (state.scenarioData) recomputeAll();
    });
  }

  // ===== INIT =====
  async function init() {
    if (window.THREE) {
      scene3d = new window.PlantScene3D($("scene3d-bg"));
    }
    charts = new window.CockpitCharts($("chartPrimary"), $("chartSecondary"), $("chart-tooltip"));
    wireEvents();
    renderBacktestStaticPane();
    renderHistoryPane();
    await checkBackend();
    await loadScenario("jul_2022");
    sync3DBeaconsLoop();
  }

  document.addEventListener("DOMContentLoaded", init);
})();

/**
 * Project Heatwave — HiDPI Canvas Charts for Timestral Quantile Forecasts & Physics Cones
 *
 * Renders:
 *  1. RiverThermalChart : Causal observed T_up/T_down + Timestral q10/q50/q90 + Physics T_down
 *                         (Current Plan vs Agent Recommended vs Custom Counterfactual) + ASN 28°C line
 *  2. SecondaryChart    : Switchable between:
 *                         - "grid"  : National Demand MW (q10-q90) + EPEX SPOT EUR/MWh
 *                         - "power" : Reactor P_elec vs P_therm (tau=2h), Carnot ceiling, Xenon zone
 *                         - "flow"  : River Flow Q (m3/s) q10-q90 + low-flow vigilance threshold
 */

(function () {
  "use strict";

  const C = {
    grid: "rgba(148, 163, 184, 0.11)",
    gridStrong: "rgba(148, 163, 184, 0.22)",
    axisText: "#8ca0bc",
    nowLine: "#ff7000",
    j1Line: "rgba(56, 189, 248, 0.42)",
    asnRed: "#ef4444",
    derogAmber: "rgba(245, 158, 11, 0.55)",
    cyan: "#38bdf8",
    teal: "#2dd4bf",
    green: "#22c55e",
    orange: "#ff7000",
    amber: "#f59e0b",
    violet: "#a78bfa",
    baseline: "rgba(148, 163, 184, 0.55)",
  };

  function setupCanvas(canvas) {
    const rect = canvas.getBoundingClientRect();
    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    const w = Math.max(240, Math.floor(rect.width));
    const h = Math.max(120, Math.floor(rect.height));
    if (canvas.width !== Math.floor(w * dpr) || canvas.height !== Math.floor(h * dpr)) {
      canvas.width = Math.floor(w * dpr);
      canvas.height = Math.floor(h * dpr);
    }
    const ctx = canvas.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, w, h);
    return { ctx, w, h };
  }

  function drawBand(ctx, xs, hiYs, loYs, fillStyle) {
    if (!xs.length) return;
    ctx.beginPath();
    ctx.moveTo(xs[0], hiYs[0]);
    for (let i = 1; i < xs.length; i++) ctx.lineTo(xs[i], hiYs[i]);
    for (let i = xs.length - 1; i >= 0; i--) ctx.lineTo(xs[i], loYs[i]);
    ctx.closePath();
    ctx.fillStyle = fillStyle;
    ctx.fill();
  }

  function drawLine(ctx, xs, ys, color, width = 1.8, dash = []) {
    if (!xs.length) return;
    ctx.save();
    ctx.beginPath();
    ctx.setLineDash(dash);
    ctx.strokeStyle = color;
    ctx.lineWidth = width;
    ctx.lineJoin = "round";
    ctx.lineCap = "round";
    let started = false;
    for (let i = 0; i < xs.length; i++) {
      if (ys[i] == null || Number.isNaN(ys[i])) {
        started = false;
        continue;
      }
      if (!started) {
        ctx.moveTo(xs[i], ys[i]);
        started = true;
      } else {
        ctx.lineTo(xs[i], ys[i]);
      }
    }
    ctx.stroke();
    ctx.restore();
  }

  function drawTag(ctx, x, y, text, bg, fg = "#0b111b", align = "left") {
    ctx.save();
    ctx.font = "600 9.5px 'JetBrains Mono', ui-monospace, monospace";
    const padX = 5;
    const tw = ctx.measureText(text).width + padX * 2;
    const th = 15;
    const rx = align === "right" ? x - tw : align === "center" ? x - tw / 2 : x;
    const ry = y - th / 2;
    ctx.fillStyle = bg;
    ctx.beginPath();
    ctx.roundRect(rx, ry, tw, th, 3);
    ctx.fill();
    ctx.fillStyle = fg;
    ctx.textBaseline = "middle";
    ctx.fillText(text, rx + padX, y + 0.5);
    ctx.restore();
  }

  class CockpitCharts {
    constructor(primaryCanvas, secondaryCanvas, tooltipEl) {
      this.primaryCanvas = primaryCanvas;
      this.secondaryCanvas = secondaryCanvas;
      this.tooltipEl = tooltipEl;
      this.secondaryMode = "grid"; // "grid" | "power" | "flow"
      this.showBaseline = true;
      this.lastPrimaryPayload = null;
      this.lastSecondaryPayload = null;
      this.hoverPrimaryIdx = null;
      this.hoverSecondaryIdx = null;

      this._bindHover(this.primaryCanvas, "primary");
      this._bindHover(this.secondaryCanvas, "secondary");
    }

    setSecondaryMode(mode) {
      this.secondaryMode = mode;
      if (this.lastSecondaryPayload) this.renderSecondary(this.lastSecondaryPayload);
    }

    setShowBaseline(val) {
      this.showBaseline = Boolean(val);
      if (this.lastPrimaryPayload) this.renderPrimary(this.lastPrimaryPayload);
      if (this.lastSecondaryPayload) this.renderSecondary(this.lastSecondaryPayload);
    }

    _bindHover(canvas, which) {
      canvas.addEventListener("mousemove", (e) => {
        const rect = canvas.getBoundingClientRect();
        const mx = e.clientX - rect.left;
        const payload = which === "primary" ? this.lastPrimaryPayload : this.lastSecondaryPayload;
        if (!payload || !payload._layout) return;
        const { padL, plotW, totalPts } = payload._layout;
        const frac = (mx - padL) / plotW;
        if (frac < 0 || frac > 1) {
          this._clearHover(which);
          return;
        }
        const idx = Math.max(0, Math.min(totalPts - 1, Math.round(frac * (totalPts - 1))));
        if (which === "primary") {
          this.hoverPrimaryIdx = idx;
          this.renderPrimary(payload);
          this._showPrimaryTooltip(payload, idx, e.clientX, e.clientY);
        } else {
          this.hoverSecondaryIdx = idx;
          this.renderSecondary(payload);
          this._showSecondaryTooltip(payload, idx, e.clientX, e.clientY);
        }
      });

      canvas.addEventListener("mouseleave", () => this._clearHover(which));
    }

    _clearHover(which) {
      if (which === "primary") {
        this.hoverPrimaryIdx = null;
        if (this.lastPrimaryPayload) this.renderPrimary(this.lastPrimaryPayload);
      } else {
        this.hoverSecondaryIdx = null;
        if (this.lastSecondaryPayload) this.renderSecondary(this.lastSecondaryPayload);
      }
      if (this.tooltipEl) this.tooltipEl.classList.remove("visible");
    }

    _positionTooltip(clientX, clientY, html) {
      if (!this.tooltipEl) return;
      this.tooltipEl.innerHTML = html;
      this.tooltipEl.classList.add("visible");
      const tw = this.tooltipEl.offsetWidth || 210;
      const th = this.tooltipEl.offsetHeight || 90;
      let left = clientX + 14;
      let top = clientY - th - 10;
      if (left + tw > window.innerWidth - 12) left = clientX - tw - 14;
      if (top < 12) top = clientY + 14;
      this.tooltipEl.style.left = `${left}px`;
      this.tooltipEl.style.top = `${top}px`;
    }

    _showPrimaryTooltip(p, idx, cx, cy) {
      const histLen = p.history.length;
      if (idx < histLen) {
        const pt = p.history[idx];
        this._positionTooltip(
          cx,
          cy,
          `<div class="tt-head">${pt.label} · Observé (causal)</div>
           <div class="tt-row"><span>T_amont obs.</span><b style="color:${C.cyan}">${pt.tUp.toFixed(2)} °C</b></div>
           <div class="tt-row"><span>T_aval obs.</span><b style="color:${pt.tDown >= p.maxDownC ? C.asnRed : C.teal}">${pt.tDown.toFixed(2)} °C</b></div>
           <div class="tt-row"><span>Échauffement ΔT</span><b>+${(pt.tDown - pt.tUp).toFixed(2)} °C</b></div>`
        );
      } else {
        const fi = idx - histLen;
        const fc = p.forecast[fi];
        const curTr = p.curTraj[fi];
        const recTr = p.recTraj[fi];
        const cusTr = p.customTraj ? p.customTraj[fi] : null;
        if (!fc || !curTr || !recTr) return;
        this._positionTooltip(
          cx,
          cy,
          `<div class="tt-head">${fc.label} · Timestral +H${fc.step}h</div>
           <div class="tt-row"><span>T_amont [q10–q50–q90]</span><b style="color:${C.cyan}">${fc.temp_q10.toFixed(1)} / ${fc.temp_q50.toFixed(1)} / ${fc.temp_q90.toFixed(1)} °C</b></div>
           <div class="tt-row"><span>T_aval Plan Actuel (q90)</span><b style="color:${curTr.t_down_q90 > p.maxDownC ? C.asnRed : C.amber}">${curTr.t_down_q90.toFixed(2)} °C</b></div>
           <div class="tt-row"><span>T_aval Prescrit (q50/q90)</span><b style="color:${C.green}">${recTr.t_down_q50.toFixed(2)} / ${recTr.t_down_q90.toFixed(2)} °C</b></div>
           ${cusTr ? `<div class="tt-row"><span>T_aval Manuel (q90)</span><b style="color:${C.violet}">${cusTr.t_down_q90.toFixed(2)} °C</b></div>` : ""}
           <div class="tt-row"><span>Seuil ASN</span><b>${p.maxDownC.toFixed(1)} °C</b></div>`
        );
      }
    }

    _showSecondaryTooltip(p, idx, cx, cy) {
      const histLen = p.history.length;
      const isHist = idx < histLen;
      const pt = isHist ? p.history[idx] : p.forecast[idx - histLen];
      if (!pt) return;
      if (this.secondaryMode === "grid") {
        const demLine = isHist
          ? `${(pt.demandMw / 1000).toFixed(1)} GW`
          : `${(pt.demand_q10 / 1000).toFixed(1)} / ${(pt.demand_q50 / 1000).toFixed(1)} / ${(pt.demand_q90 / 1000).toFixed(1)} GW`;
        const prLine = isHist
          ? `${Math.round(pt.priceEur)} €/MWh`
          : `${Math.round(pt.price_q10)} / ${Math.round(pt.price_q50)} / ${Math.round(pt.price_q90)} €/MWh`;
        this._positionTooltip(
          cx,
          cy,
          `<div class="tt-head">${pt.label} · ${isHist ? "Observé RTE/EPEX" : `Timestral +H${pt.step}h`}</div>
           <div class="tt-row"><span>Demande FR</span><b style="color:${C.cyan}">${demLine}</b></div>
           <div class="tt-row"><span>EPEX SPOT</span><b style="color:${C.orange}">${prLine}</b></div>`
        );
      } else if (this.secondaryMode === "power") {
        const fi = idx - histLen;
        const recTr = !isHist && p.recTraj[fi] ? p.recTraj[fi] : null;
        this._positionTooltip(
          cx,
          cy,
          `<div class="tt-head">${pt.label} · ${isHist ? "Historique REP" : `Trajectoire +H${pt.step}h`}</div>
           <div class="tt-row"><span>P_élec</span><b style="color:${C.cyan}">${(isHist ? pt.pElec : recTr.p_elec_pct).toFixed(1)}%</b></div>
           <div class="tt-row"><span>P_therm (τ=2h)</span><b style="color:${C.orange}">${(isHist ? pt.pTherm : recTr.p_therm_pct).toFixed(1)}%</b></div>
           <div class="tt-row"><span>Plafond Carnot</span><b style="color:${C.amber}">${(isHist ? pt.carnotMax : (recTr.max_cap_pct != null ? recTr.max_cap_pct : (p.curTraj[fi] ? p.curTraj[fi].max_cap_pct : 95))).toFixed(1)}%</b></div>`
        );
      } else {
        const fl = isHist
          ? `${pt.flowM3s.toFixed(0)} m³/s`
          : `${pt.flow_q10.toFixed(0)} / ${pt.flow_q50.toFixed(0)} / ${pt.flow_q90.toFixed(0)} m³/s`;
        this._positionTooltip(
          cx,
          cy,
          `<div class="tt-head">${pt.label} · Débit ${p.river}</div>
           <div class="tt-row"><span>Débit Q</span><b style="color:${C.teal}">${fl}</b></div>
           <div class="tt-row"><span>Seuil vigilance</span><b style="color:${C.amber}">${p.vigilanceFlow} m³/s</b></div>`
        );
      }
    }

    renderPrimary(payload) {
      this.lastPrimaryPayload = payload;
      const { ctx, w, h } = setupCanvas(this.primaryCanvas);
      const padL = 38, padR = 14, padT = 18, padB = 22;
      const plotW = w - padL - padR;
      const plotH = h - padT - padB;

      const histLen = payload.history.length;
      const fcLen = payload.forecast.length;
      const totalPts = histLen + fcLen;
      payload._layout = { padL, plotW, totalPts };

      // Dynamic Y range covering all curves + ASN threshold cleanly
      const allVals = [payload.maxDownC + 0.8, 22.5];
      payload.history.forEach((d) => allVals.push(d.tUp, d.tDown));
      payload.forecast.forEach((f) => allVals.push(f.temp_q10, f.temp_q90));
      payload.curTraj.forEach((t) => allVals.push(t.t_down_q90));
      payload.recTraj.forEach((t) => allVals.push(t.t_down_q50, t.t_down_q90));

      const yMin = Math.floor(Math.min(...allVals) - 0.8);
      const yMax = Math.ceil(Math.max(...allVals) + 0.7);
      const xOf = (i) => padL + (i / Math.max(1, totalPts - 1)) * plotW;
      const yOf = (v) => padT + (1 - (v - yMin) / Math.max(0.1, yMax - yMin)) * plotH;

      // Subtle forecast background tint
      const nowX = xOf(histLen - 1);
      ctx.fillStyle = "rgba(255, 112, 0, 0.035)";
      ctx.fillRect(nowX, padT, padL + plotW - nowX, plotH);

      // Horizontal grid & Y labels
      ctx.font = "500 9.5px 'JetBrains Mono', ui-monospace, monospace";
      ctx.textAlign = "right";
      ctx.textBaseline = "middle";
      const yStep = yMax - yMin > 10 ? 2 : 1;
      for (let v = yMin; v <= yMax; v += yStep) {
        const py = yOf(v);
        ctx.strokeStyle = C.grid;
        ctx.lineWidth = 1;
        ctx.beginPath();
        ctx.moveTo(padL, py);
        ctx.lineTo(padL + plotW, py);
        ctx.stroke();
        ctx.fillStyle = C.axisText;
        ctx.fillText(`${v}°`, padL - 6, py);
      }

      // ASN breach danger shade above maxDownC
      const asnY = yOf(payload.maxDownC);
      if (asnY > padT && asnY < padT + plotH) {
        ctx.fillStyle = "rgba(239, 68, 68, 0.08)";
        ctx.fillRect(padL, padT, plotW, asnY - padT);
        drawLine(ctx, [padL, padL + plotW], [asnY, asnY], C.asnRed, 1.3, [5, 4]);
        drawTag(ctx, padL + plotW - 2, asnY - 9, `ASN ${payload.maxDownC.toFixed(1)}°C`, "rgba(239,68,68,0.88)", "#fff", "right");
      }

      // Day-Ahead J-1 gate marker (+12h)
      if (fcLen >= 12) {
        const j1X = xOf(histLen - 1 + 12);
        drawLine(ctx, [j1X, j1X], [padT, padT + plotH], C.j1Line, 1, [3, 3]);
        ctx.fillStyle = "rgba(56, 189, 248, 0.72)";
        ctx.textAlign = "center";
        ctx.fillText("J-1 (+12h)", j1X, padT + 7);
      }

      // 1. Timestral Upstream T_up quantile fan (q10-q90)
      const fcXs = [nowX];
      const tupHi = [yOf(payload.history[histLen - 1].tUp)];
      const tupLo = [yOf(payload.history[histLen - 1].tUp)];
      const tupMed = [yOf(payload.history[histLen - 1].tUp)];
      payload.forecast.forEach((f, i) => {
        fcXs.push(xOf(histLen + i));
        tupHi.push(yOf(f.temp_q90));
        tupLo.push(yOf(f.temp_q10));
        tupMed.push(yOf(f.temp_q50));
      });
      drawBand(ctx, fcXs, tupHi, tupLo, "rgba(56, 189, 248, 0.14)");
      drawLine(ctx, fcXs, tupMed, "rgba(56, 189, 248, 0.65)", 1.3, [3, 3]);

      // 2. Naive J-7 Baseline (optional)
      if (this.showBaseline) {
        const baseYs = [yOf(payload.history[histLen - 1].tUp)];
        payload.forecast.forEach((f) => baseYs.push(yOf(f.baseline_temp)));
        drawLine(ctx, fcXs, baseYs, C.baseline, 1.1, [2, 3]);
      }

      // 3. Physics Engine Downstream T_down — Recommended Plan Cone (q50..q90)
      const lastTdown = payload.history[histLen - 1].tDown;
      const recQ50 = [yOf(lastTdown)];
      const recQ90 = [yOf(lastTdown)];
      const curQ90 = [yOf(lastTdown)];
      payload.recTraj.forEach((t) => {
        recQ50.push(yOf(t.t_down_q50));
        recQ90.push(yOf(t.t_down_q90));
      });
      payload.curTraj.forEach((t) => {
        curQ90.push(yOf(t.t_down_q90));
      });

      drawBand(ctx, fcXs, recQ90, recQ50, "rgba(34, 197, 94, 0.22)");
      drawLine(ctx, fcXs, curQ90, "rgba(239, 68, 68, 0.88)", 1.8, [5, 3]); // Current plan tail risk
      drawLine(ctx, fcXs, recQ90, "rgba(34, 197, 94, 0.85)", 1.5, [2, 2]);
      drawLine(ctx, fcXs, recQ50, C.green, 2.2);

      // 4. Custom Operator Counterfactual preview if active
      if (payload.customTraj && payload.customTraj.length) {
        const cusQ90 = [yOf(lastTdown)];
        payload.customTraj.forEach((t) => cusQ90.push(yOf(t.t_down_q90)));
        drawLine(ctx, fcXs, cusQ90, C.violet, 2.0, [6, 3]);
      }

      // 5. Historical Observed Curves
      const histXs = payload.history.map((_, i) => xOf(i));
      drawLine(ctx, histXs, payload.history.map((d) => yOf(d.tUp)), "rgba(56, 189, 248, 0.72)", 1.5);
      drawLine(ctx, histXs, payload.history.map((d) => yOf(d.tDown)), C.teal, 2.2);

      // NOW vertical divider
      drawLine(ctx, [nowX, nowX], [padT, padT + plotH], C.nowLine, 1.5);
      drawTag(ctx, nowX, padT + 7, "T=0", C.nowLine, "#090d14", "center");

      // X-axis tick labels
      ctx.fillStyle = C.axisText;
      ctx.textAlign = "center";
      ctx.textBaseline = "top";
      [0, Math.floor(histLen / 2), histLen - 1, histLen + 11, histLen + 23, totalPts - 1].forEach((idx) => {
        if (idx < 0 || idx >= totalPts) return;
        const lbl = idx < histLen ? payload.history[idx].shortLabel : `+${idx - histLen + 1}h`;
        ctx.fillText(lbl, xOf(idx), padT + plotH + 6);
      });

      // Hover crosshair
      if (this.hoverPrimaryIdx != null) {
        const hx = xOf(this.hoverPrimaryIdx);
        drawLine(ctx, [hx, hx], [padT, padT + plotH], "rgba(255,255,255,0.38)", 1, [2, 2]);
      }
    }

    renderSecondary(payload) {
      this.lastSecondaryPayload = payload;
      const { ctx, w, h } = setupCanvas(this.secondaryCanvas);
      const padL = 38, padR = this.secondaryMode === "grid" ? 40 : 14, padT = 16, padB = 22;
      const plotW = w - padL - padR;
      const plotH = h - padT - padB;

      const histLen = payload.history.length;
      const fcLen = payload.forecast.length;
      const totalPts = histLen + fcLen;
      payload._layout = { padL, plotW, totalPts };

      const xOf = (i) => padL + (i / Math.max(1, totalPts - 1)) * plotW;
      const nowX = xOf(histLen - 1);
      ctx.fillStyle = "rgba(255, 112, 0, 0.03)";
      ctx.fillRect(nowX, padT, padL + plotW - nowX, plotH);

      if (this.secondaryMode === "grid") {
        this._drawGridMode(ctx, payload, padL, padT, plotW, plotH, xOf, nowX, histLen);
      } else if (this.secondaryMode === "power") {
        this._drawPowerMode(ctx, payload, padL, padT, plotW, plotH, xOf, nowX, histLen);
      } else {
        this._drawFlowMode(ctx, payload, padL, padT, plotW, plotH, xOf, nowX, histLen);
      }

      // NOW vertical divider
      drawLine(ctx, [nowX, nowX], [padT, padT + plotH], C.nowLine, 1.3);

      // X-axis labels
      ctx.font = "500 9.5px 'JetBrains Mono', ui-monospace, monospace";
      ctx.fillStyle = C.axisText;
      ctx.textAlign = "center";
      ctx.textBaseline = "top";
      [0, histLen - 1, histLen + 11, histLen + 23, totalPts - 1].forEach((idx) => {
        if (idx < 0 || idx >= totalPts) return;
        const lbl = idx < histLen ? payload.history[idx].shortLabel : `+${idx - histLen + 1}h`;
        ctx.fillText(lbl, xOf(idx), padT + plotH + 6);
      });

      if (this.hoverSecondaryIdx != null) {
        const hx = xOf(this.hoverSecondaryIdx);
        drawLine(ctx, [hx, hx], [padT, padT + plotH], "rgba(255,255,255,0.38)", 1, [2, 2]);
      }
    }

    _drawGridMode(ctx, p, padL, padT, plotW, plotH, xOf, nowX, histLen) {
      // Left axis: National Demand GW (30..70 GW)
      const dMin = 30, dMax = 68;
      const yD = (mw) => padT + (1 - (mw / 1000 - dMin) / (dMax - dMin)) * plotH;
      // Right axis: EPEX SPOT (0..700 EUR/MWh)
      const pMin = 0, pMax = 700;
      const yP = (eur) => padT + (1 - (eur - pMin) / (pMax - pMin)) * plotH;

      ctx.font = "500 9px 'JetBrains Mono', ui-monospace, monospace";
      [35, 45, 55, 65].forEach((gw) => {
        const py = yD(gw * 1000);
        ctx.strokeStyle = C.grid;
        ctx.beginPath();
        ctx.moveTo(padL, py);
        ctx.lineTo(padL + plotW, py);
        ctx.stroke();
        ctx.fillStyle = C.cyan;
        ctx.textAlign = "right";
        ctx.textBaseline = "middle";
        ctx.fillText(`${gw}G`, padL - 5, py);
      });

      [150, 350, 550].forEach((eur) => {
        const py = yP(eur);
        ctx.fillStyle = C.orange;
        ctx.textAlign = "left";
        ctx.textBaseline = "middle";
        ctx.fillText(`${eur}€`, padL + plotW + 5, py);
      });

      const histXs = p.history.map((_, i) => xOf(i));
      const fcXs = [nowX, ...p.forecast.map((_, i) => xOf(histLen + i))];

      // Demand q10-q90 band + q50
      const dHi = [yD(p.history[histLen - 1].demandMw), ...p.forecast.map((f) => yD(f.demand_q90))];
      const dLo = [yD(p.history[histLen - 1].demandMw), ...p.forecast.map((f) => yD(f.demand_q10))];
      const dMed = [yD(p.history[histLen - 1].demandMw), ...p.forecast.map((f) => yD(f.demand_q50))];
      drawBand(ctx, fcXs, dHi, dLo, "rgba(56, 189, 248, 0.18)");
      drawLine(ctx, histXs, p.history.map((d) => yD(d.demandMw)), C.cyan, 1.9);
      drawLine(ctx, fcXs, dMed, C.cyan, 1.9, [4, 2]);

      // EPEX SPOT q10-q90 band + q50
      const pHi = [yP(p.history[histLen - 1].priceEur), ...p.forecast.map((f) => yP(f.price_q90))];
      const pLo = [yP(p.history[histLen - 1].priceEur), ...p.forecast.map((f) => yP(f.price_q10))];
      const pMed = [yP(p.history[histLen - 1].priceEur), ...p.forecast.map((f) => yP(f.price_q50))];
      drawBand(ctx, fcXs, pHi, pLo, "rgba(255, 112, 0, 0.14)");
      drawLine(ctx, histXs, p.history.map((d) => yP(d.priceEur)), C.orange, 1.7);
      drawLine(ctx, fcXs, pMed, C.orange, 1.7, [4, 2]);
    }

    _drawPowerMode(ctx, p, padL, padT, plotW, plotH, xOf, nowX, histLen) {
      const yOf = (pct) => padT + (1 - pct / 105) * plotH;

      // Xenon-135 forbidden technical minimum band (0% -> minSitePct)
      const xenY = yOf(p.minUnitPct || 20);
      ctx.fillStyle = "rgba(239, 68, 68, 0.10)";
      ctx.fillRect(padL, xenY, plotW, padT + plotH - xenY);
      drawLine(ctx, [padL, padL + plotW], [xenY, xenY], "rgba(239,68,68,0.5)", 1, [3, 3]);
      ctx.font = "500 8.5px 'JetBrains Mono', ui-monospace, monospace";
      ctx.fillStyle = "rgba(252, 165, 165, 0.85)";
      ctx.textAlign = "right";
      ctx.fillText("Zone Xénon-135 (<20% Pn/tranche)", padL + plotW - 4, xenY + 9);

      [0, 25, 50, 75, 100].forEach((v) => {
        const py = yOf(v);
        ctx.strokeStyle = C.grid;
        ctx.beginPath();
        ctx.moveTo(padL, py);
        ctx.lineTo(padL + plotW, py);
        ctx.stroke();
        ctx.fillStyle = C.axisText;
        ctx.textAlign = "right";
        ctx.textBaseline = "middle";
        ctx.fillText(`${v}%`, padL - 5, py);
      });

      const histXs = p.history.map((_, i) => xOf(i));
      const fcXs = [nowX, ...p.recTraj.map((_, i) => xOf(histLen + i))];
      const last = p.history[histLen - 1];

      // Carnot ceiling (gracefully handles backend trajectories omitting max_cap_pct)
      const carnotYs = [yOf(last.carnotMax), ...p.recTraj.map((t, i) => yOf(t.max_cap_pct != null ? t.max_cap_pct : (p.curTraj[i] ? p.curTraj[i].max_cap_pct : last.carnotMax)))];
      drawLine(ctx, fcXs, carnotYs, "rgba(245, 158, 11, 0.55)", 1.2, [3, 3]);

      // Recommended P_elec and P_therm (lagged tau=2h)
      drawLine(ctx, histXs, p.history.map((d) => yOf(d.pElec)), C.cyan, 2.0);
      drawLine(ctx, histXs, p.history.map((d) => yOf(d.pTherm)), C.orange, 1.5, [2, 2]);

      drawLine(ctx, fcXs, [yOf(last.pElec), ...p.recTraj.map((t) => yOf(t.p_elec_pct))], C.green, 2.1);
      drawLine(ctx, fcXs, [yOf(last.pTherm), ...p.recTraj.map((t) => yOf(t.p_therm_pct))], C.orange, 1.7, [4, 2]);
    }

    _drawFlowMode(ctx, p, padL, padT, plotW, plotH, xOf, nowX, histLen) {
      const vals = [p.vigilanceFlow * 1.15, p.vigilanceFlow * 0.65];
      p.history.forEach((d) => vals.push(d.flowM3s));
      p.forecast.forEach((f) => vals.push(f.flow_q10, f.flow_q90));
      const yMin = Math.max(0, Math.floor(Math.min(...vals) * 0.85));
      const yMax = Math.ceil(Math.max(...vals) * 1.12);
      const yOf = (v) => padT + (1 - (v - yMin) / Math.max(1, yMax - yMin)) * plotH;

      ctx.font = "500 9px 'JetBrains Mono', ui-monospace, monospace";
      for (let k = 0; k <= 3; k++) {
        const v = Math.round(yMin + ((yMax - yMin) * k) / 3);
        const py = yOf(v);
        ctx.strokeStyle = C.grid;
        ctx.beginPath();
        ctx.moveTo(padL, py);
        ctx.lineTo(padL + plotW, py);
        ctx.stroke();
        ctx.fillStyle = C.axisText;
        ctx.textAlign = "right";
        ctx.textBaseline = "middle";
        ctx.fillText(`${v}`, padL - 5, py);
      }

      // Vigilance low-flow line
      const vigY = yOf(p.vigilanceFlow);
      drawLine(ctx, [padL, padL + plotW], [vigY, vigY], C.amber, 1.3, [5, 4]);
      drawTag(ctx, padL + plotW - 2, vigY - 8, `Vigilance ${p.vigilanceFlow} m³/s`, "rgba(245,158,11,0.88)", "#090d14", "right");

      const histXs = p.history.map((_, i) => xOf(i));
      const fcXs = [nowX, ...p.forecast.map((_, i) => xOf(histLen + i))];
      const lastFlow = p.history[histLen - 1].flowM3s;
      drawBand(
        ctx,
        fcXs,
        [yOf(lastFlow), ...p.forecast.map((f) => yOf(f.flow_q90))],
        [yOf(lastFlow), ...p.forecast.map((f) => yOf(f.flow_q10))],
        "rgba(45, 212, 191, 0.20)"
      );
      drawLine(ctx, histXs, p.history.map((d) => yOf(d.flowM3s)), C.teal, 2.0);
      drawLine(ctx, fcXs, [yOf(lastFlow), ...p.forecast.map((f) => yOf(f.flow_q50))], C.teal, 2.0, [4, 2]);
    }
  }

  window.CockpitCharts = CockpitCharts;
})();

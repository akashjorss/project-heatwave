// Heatwave control room: France map, KPIs, prescription card with its decision bar, timeline.
// The replay clock lives in the twin module (window.__twin.cur.i, hours since the first sample).
const $ = (id) => document.getElementById(id);
const DATA = window.__TWIN_DATA__ || null;
async function getJSON(name, url) {
  if (DATA) return DATA[name] || null;
  try { const r = await fetch(url, { cache: 'no-store' }); return r.ok ? await r.json() : null; } catch (e) { return null; }
}

// tokens, in step with style.css (dark glass over a full-screen scene)
const T = { ink: '#e9eef4', t2: 'rgba(233,238,244,.68)', t3: 'rgba(233,238,244,.42)', hair: 'rgba(233,238,244,.09)', border: 'rgba(233,238,244,.2)', surface: '#0d1219', accent: '#6cb2ff',
  measured: '#e9eef4', forecast: '#7db4ff', simulated: '#f0b85a', river: '#3f7fb5' };
const RISK = { normal: '#5f7186', watch: '#e6b84a', warning: '#ee8a3a', critical: '#f2584c' };
const RISK_WORD = { normal: 'Normal', watch: 'Watch', warning: 'Warning', critical: 'Critical' };
const RANK = { normal: 0, watch: 1, warning: 2, critical: 3 };
const C_LAND = [30, 38, 48], C_SUR = [36, 118, 132], C_DEF = [168, 88, 52], C_SEQ = [74, 118, 196];
const mixc = (a, b, t) => { t = Math.max(0, Math.min(1, t)); return `rgb(${(a[0] + (b[0] - a[0]) * t) | 0},${(a[1] + (b[1] - a[1]) * t) | 0},${(a[2] + (b[2] - a[2]) * t) | 0})`; };
const FONT = '-apple-system, "SF Pro Text", "Helvetica Neue", sans-serif';

const D = { france: null, nat: null, fc: null, adv: null, wx: null, load: null };
const S = { metric: 'balance', sel: null, hover: null, view: 'map', key: null, auKey: null, orKey: null, decisions: {}, activeDerogs: [], bar: 'idle', choice: {}, open: {}, lastCycle: null, autoPaused: null };
if (DATA) {
  try { S.decisions = JSON.parse(localStorage.getItem('hw_decisions') || '{}'); } catch (e) { S.decisions = {}; }
}
const save = () => { if (DATA) { try { localStorage.setItem('hw_decisions', JSON.stringify(S.decisions)); } catch (e) { /* private mode */ } } };
const horizonOf = (c, fc) => {
  const nc = (c && c.prescription && c.prescription.national_context) || {};
  return nc.demand_horizon_h || (c && c.horizon_h) || (c && c.demand_forecast_used && c.demand_forecast_used.t_idx && c.demand_forecast_used.t_idx.length)
    || (fc && fc.national_demand_mw && fc.national_demand_mw.t_idx && fc.national_demand_mw.t_idx.length) || 72;
};
const advFingerprint = (adv) => {
  if (!adv || !adv.cycles) return '';
  const m = adv.meta || {};
  return [adv.cycles.length, m.live_runs_count || 0, (m.live_as_of_utc || []).join(','), adv.cycles.map((c) => c.run_id || c.as_of_utc).join(';')].join('|');
};
function formatServerDecision(rec) {
  const ts = rec.recorded_at_utc ? new Date(rec.recorded_at_utc) : null;
  const at = ts && !isNaN(+ts) ? when(ts) : (rec.recorded_at_utc || 'recorded');
  const note = rec.langfuse_synced ? 'recorded' : 'saved locally (SQLite)';
  return {
    status: rec.decision,
    at,
    rec: note,
    operator: rec.operator || 'duty officer',
    replan: rec.replan || null,
    as_of_utc: rec.as_of_utc || null,
    from_utc: rec.from_utc || null,
    until_utc: rec.until_utc || null,
    plant_key: rec.plant_key || null,
    plant_name: rec.plant_name || null,
    recoverable_mw_peak: rec.recoverable_mw_peak,
  };
}
async function syncDecisionsFromServer() {
  if (DATA) return;
  try {
    const r = await fetch('/api/decisions', { cache: 'no-store' });
    if (!r.ok) return;
    const j = await r.json();
    const next = {};
    for (const [rid, rec] of Object.entries(j.current || {})) next[rid] = formatServerDecision(rec);
    const changed = JSON.stringify(next) !== JSON.stringify(S.decisions);
    S.decisions = next;
    S.activeDerogs = j.active_derogations || [];
    if (changed) { S.key = null; S.auKey = null; S.orKey = null; }
  } catch (e) { /* offline fallback */ }
}
const tw = () => window.__twin;
const lerp = (arr, x) => { if (!arr) return null; const i = Math.max(0, Math.min(arr.length - 1.001, x)), a = Math.floor(i), b = Math.min(arr.length - 1, a + 1), f = i - a; const va = arr[a], vb = arr[b]; return va == null ? vb : vb == null ? va : va * (1 - f) + vb * f; };
const fmt = (v, d = 0) => (v == null || isNaN(v) ? '--' : Number(v).toLocaleString('en-GB', { maximumFractionDigits: d, minimumFractionDigits: d }));
const gw = (mw) => (mw == null || isNaN(mw) ? '--' : (mw / 1000).toFixed(1));
const T0 = () => Date.parse(tw().replay.t[0]);
const dateAt = (i) => new Date(T0() + i * 3600e3);
const when = (d) => d.toLocaleString('en-GB', { timeZone: 'Europe/Paris', weekday: 'short', day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' });
const esc = (s) => String(s ?? '').replace(/[&<>]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;' }[c]));
const norm = (s) => String(s || '').toLowerCase().normalize('NFD').replace(/[^a-z]/g, '').replace(/^cnpe/, '').replace(/^st(?=[a-z])/, 'saint');
const same = (key, p) => { const k = norm(key); return !!k && (k === norm(p.key) || k === norm(p.name) || norm(p.name).startsWith(k) || k.startsWith(norm(p.name))); };
const hasTwin = (p) => !!p && /laurent/i.test(p.name || p.key || '');
const isKeep = (a) => /KEEP|NO_ACTION|MAINTAIN|MONITOR|HOLD/i.test(a.action || '') || (a.recommended_power_pct != null && a.recommended_power_pct >= 100);

// ------------------------------------------------------------------ data
async function loadAll() {
  if (!D.france) D.france = await getJSON('france', '../assets/france.json');
  if (!D.nat) { D.nat = await getJSON('national', '../data/national.json'); if (D.nat) prepNational(); }
  if (!DATA && !D.load) {
    const dl = await getJSON('demand_load', '/api/data/demand-load');
    if (dl && Array.isArray(dl.load_mw) && dl.load_mw.length) D.load = dl;
  }
  const fc = await getJSON('forecasts', '../data/forecasts.json'); if (fc && fc.cycles) D.fc = fc;
  if (!D.wx) D.wx = await getJSON('weather', '../data/weather.json');
  const adv = await getJSON('advisories', '../data/advisories.json');
  if (adv && adv.cycles && advFingerprint(adv) !== advFingerprint(D.adv)) {
    D.adv = adv; S.key = null; S.auKey = null; S.orKey = null;
  }
  if (!DATA) await syncDecisionsFromServer();
  layout();
}
function mergeLiveCycleIntoState(cyc) {
  if (!cyc || !cyc.as_of_utc) return;
  if (!D.adv) D.adv = { meta: {}, cycles: [] };
  const idx = D.adv.cycles.findIndex((x) => x.as_of_utc === cyc.as_of_utc);
  const stamped = Object.assign({ origin_kind: 'live_run' }, cyc);
  if (idx >= 0) {
    const prev = D.adv.cycles[idx];
    if (prev && prev.origin_kind !== 'live_run' && !stamped.saved_cycle_summary) {
      stamped.saved_cycle_summary = { headline: prev.headline, risk_level: prev.risk_level, tension_level: (prev.tension || {}).level };
    }
    D.adv.cycles[idx] = stamped;
  } else {
    D.adv.cycles.push(stamped);
    D.adv.cycles.sort((a, b) => (a.t_idx - b.t_idx) || String(a.as_of_utc).localeCompare(String(b.as_of_utc)));
  }
  D.adv.meta = D.adv.meta || {};
  D.adv.meta.live_runs_count = D.adv.cycles.filter((x) => x.origin_kind === 'live_run').length;
  D.adv.meta.live_as_of_utc = D.adv.cycles.filter((x) => x.origin_kind === 'live_run').map((x) => x.as_of_utc).sort();

  // Hot-swap live Timestral forecast curves into D.fc when present
  if (stamped.used_live_timestral && stamped.demand_forecast_used && stamped.river_temp_forecast_used && stamped.river_flow_forecast_used && D.fc) {
    const slr = (stamped.plant_reports || []).find((r) => /laurent/i.test(r.plant_key || '')) || {};
    const cv = slr.curves || {};
    const fcEntry = {
      t_idx: stamped.t_idx,
      as_of_utc: stamped.as_of_utc,
      origin_kind: 'live_run',
      model: slr.forecast_model || 'Timestral-209M',
      national_demand_mw: stamped.demand_forecast_used,
      saint_laurent: {
        river_temp_c: stamped.river_temp_forecast_used,
        river_flow_m3s: stamped.river_flow_forecast_used,
        heating_c: {
          t_idx: stamped.river_temp_forecast_used.t_idx || stamped.demand_forecast_used.t_idx || [],
          q10: cv.heating_q10_c || (cv.baseline && cv.baseline.heating_q10_c) || [],
          q50: cv.heating_q50_c || (cv.baseline && cv.baseline.heating_q50_c) || [],
          q90: cv.heating_q90_c || (cv.baseline && cv.baseline.heating_q90_c) || [],
        },
      },
    };
    const fi = D.fc.cycles.findIndex((x) => x.as_of_utc === stamped.as_of_utc);
    if (fi >= 0) D.fc.cycles[fi] = fcEntry;
    else { D.fc.cycles.push(fcEntry); D.fc.cycles.sort((a, b) => a.t_idx - b.t_idx); }
  }
  S.key = null; S.auKey = null; S.orKey = null;
}
function prepNational() {
  const n = D.nat;
  n.installed = n.plants.reduce((s, p) => s + p.installed_mw, 0);
  n.avail = n.t.map((_, i) => n.plants.reduce((s, p) => s + (p.avail_mw[i] ?? p.installed_mw), 0));
}
const cycleAt = (pack, i) => { if (!pack) return null; let best = null; for (const c of pack.cycles) if (c.t_idx <= i && (!best || c.t_idx > best.t_idx)) best = c; return best; };
const idOf = (c) => (c.prescription && c.prescription.decision_id) || c.as_of_utc;
function plantRisk(p, c) {
  if (!c) return 'normal';
  const rep = (c.plant_reports || []).find((r) => same(r.plant_key || r.plant_name, p)), act = ((c.prescription || {}).plant_actions || []).find((a) => same(a.plant_key, p));
  let lvl = 'normal'; const m = rep ? String(rep.risk_level || rep.mode || '').toUpperCase() : '';
  if (/CRIT/.test(m)) lvl = 'critical'; else if (/WARN|ALERT|ENVIRON/.test(m)) lvl = 'warning'; else if (/WATCH|VIGIL/.test(m)) lvl = 'watch';
  if (act && !isKeep(act) && lvl === 'normal') lvl = 'watch';
  if (act && isKeep(act) && lvl === 'watch') lvl = 'normal'; // a site that simply keeps its plan is not highlighted
  return lvl;
}

// ------------------------------------------------------------------ map
const map = $('map'), mc = map.getContext('2d');
let MW = 0, MH = 0, proj = null, regionPaths = [], riverPaths = [], centroids = {};
function layout() {
  const dpr = Math.min(devicePixelRatio, 2); MW = map.clientWidth || 760; MH = map.clientHeight || 696;
  map.width = MW * dpr; map.height = MH * dpr; mc.setTransform(dpr, 0, 0, dpr, 0, 0);
  if (!D.france || !MW) return;
  const cs = getComputedStyle(document.documentElement), num = (k, d) => parseFloat(cs.getPropertyValue(k)) || d;
  const L = num('--left', 318), R = num('--right', 398), padT = num('--top', 70) + 6, padB = num('--bottom', 190) + 10;
  const kx = Math.cos(46.5 * Math.PI / 180), lon0 = -5.2, lon1 = 9.7, lat0 = 41.3, lat1 = 51.15, aw = MW - L - R, ah = MH - padT - padB;
  const sc = Math.min(aw / ((lon1 - lon0) * kx), ah / (lat1 - lat0)) * 0.98;
  const ox = L + (aw - (lon1 - lon0) * kx * sc) / 2, oy = padT + (ah - (lat1 - lat0) * sc) / 2;
  proj = (lon, lat) => [ox + (lon - lon0) * kx * sc, oy + (lat1 - lat) * sc];
  regionPaths = D.france.regions.map((r) => {
    const p = new Path2D(); let bestA = 0, cx = 0, cy = 0;
    for (const poly of r.polygons) {
      let a = 0, px = 0, py = 0;
      poly.forEach((q, k) => { const [x, y] = proj(q[0], q[1]); k ? p.lineTo(x, y) : p.moveTo(x, y); px += x; py += y; const q2 = poly[(k + 1) % poly.length], [x2, y2] = proj(q2[0], q2[1]); a += x * y2 - x2 * y; });
      p.closePath(); a = Math.abs(a); if (a > bestA) { bestA = a; cx = px / poly.length; cy = py / poly.length; }
    }
    centroids[String(r.code)] = [cx, cy];
    return { code: String(r.code), name: r.name, path: p };
  });
  riverPaths = (D.france.rivers || []).map((r) => {
    const p = new Path2D(); let longest = [];
    for (const ln of r.lines) { ln.forEach((q, k) => { const [x, y] = proj(q[0], q[1]); k ? p.lineTo(x, y) : p.moveTo(x, y); }); if (ln.length > longest.length) longest = ln; }
    return { name: r.name, path: p, longest };
  });
  if (D.nat) for (const p of D.nat.plants) { const [x, y] = proj(p.lon, p.lat); p._x = x; p._y = y; p._r = p.installed_mw < 3000 ? 8 : p.installed_mw < 4500 ? 10.5 : 13; }
  for (const r of riverPaths) {
    r.mid = null; if (!r.longest.length) continue;
    for (const f of [0.45, 0.3, 0.62, 0.2, 0.75]) { const m = proj(...r.longest[Math.floor(r.longest.length * f)]); if (!D.nat || !D.nat.plants.some((p) => Math.hypot(p._x - m[0], p._y - (m[1] - 9)) < 46)) { r.mid = m; break; } }
  }
}
addEventListener('resize', () => { layout(); });

function regionValue(code, i) {
  const r = D.nat && D.nat.regions[code]; if (!r) return null;
  const dem = lerp(r.demand_mw, i), prod = lerp(r.production_mw, i), nuc = lerp(r.nuclear_mw, i);
  return { dem, prod, nuc, bal: prod != null && dem != null ? prod - dem : null };
}
function regionColor(v) {
  if (!v) return mixc(C_LAND, C_LAND, 0);
  if (S.metric === 'balance') return v.bal == null ? mixc(C_LAND, C_LAND, 0) : v.bal >= 0 ? mixc(C_LAND, C_SUR, v.bal / 6000) : mixc(C_LAND, C_DEF, -v.bal / 6000);
  return mixc(C_LAND, C_SEQ, ((S.metric === 'demand' ? v.dem : v.nuc) || 0) / 9000);
}

// transfers: dotted particles on at most five arcs from surplus to deficit regions (simulated from the regional balance)
let flows = [], flowStamp = -1;
function computeFlows(i) {
  const sur = [], def = [];
  for (const r of regionPaths) { const v = regionValue(r.code, i); if (!v || v.bal == null || !centroids[r.code]) continue; if (v.bal > 300) sur.push({ code: r.code, mw: v.bal }); else if (v.bal < -300) def.push({ code: r.code, mw: -v.bal }); }
  const all = [];
  for (const d of def.sort((a, b) => b.mw - a.mw)) {
    let need = d.mw; const [dx, dy] = centroids[d.code];
    const near = sur.filter((s) => s.mw > 100).sort((a, b) => Math.hypot(centroids[a.code][0] - dx, centroids[a.code][1] - dy) - Math.hypot(centroids[b.code][0] - dx, centroids[b.code][1] - dy));
    for (const s of near.slice(0, 2)) { const m = Math.min(need, s.mw); if (m < 200) continue; all.push({ a: centroids[s.code], b: [dx, dy], mw: m, id: s.code + '>' + d.code }); s.mw -= m; need -= m; if (need < 200) break; }
  }
  flows = all.sort((a, b) => b.mw - a.mw).slice(0, 5);
  for (const f of flows) f.len = Math.hypot(f.b[0] - f.a[0], f.b[1] - f.a[1]) * 1.06;
  const tot = flows.reduce((s, f) => s + f.mw, 0) || 1; let acc = 0; for (const f of flows) { acc += f.mw / tot; f.cum = acc; }
}
function flowPoint(f, t) {
  const [ax, ay] = f.a, [bx, by] = f.b, mx = (ax + bx) / 2 - (by - ay) * 0.16, my = (ay + by) / 2 + (bx - ax) * 0.16, u = 1 - t;
  return [u * u * ax + 2 * u * t * mx + t * t * bx, u * u * ay + 2 * u * t * my + t * t * by];
}
function label(x, y, txt, opt = {}) {
  mc.font = `${opt.w || 500} 12px ${FONT}`; const w = mc.measureText(txt).width;
  const bx = opt.left ? x - w - 12 : x, by = y - 9;
  mc.fillStyle = 'rgba(9,13,18,.86)'; mc.beginPath(); mc.roundRect(bx, by, w + 10, 18, 5); mc.fill(); mc.strokeStyle = opt.stroke || 'rgba(233,238,244,.18)'; mc.lineWidth = 1; mc.stroke();
  mc.fillStyle = opt.color || T.ink; mc.textAlign = 'left'; mc.textBaseline = 'middle'; mc.fillText(txt, bx + 5, y + 0.5);
}
function drawMap(i) {
  mc.clearRect(0, 0, MW, MH);
  if (!proj) return;
  for (const r of regionPaths) { mc.fillStyle = regionColor(regionValue(r.code, i)); mc.fill(r.path); }
  mc.lineJoin = 'round'; for (const r of regionPaths) { mc.strokeStyle = 'rgba(11,15,20,.9)'; mc.lineWidth = 1.5; mc.stroke(r.path); }
  mc.lineCap = 'round'; for (const r of riverPaths) { mc.strokeStyle = 'rgba(96,160,214,.7)'; mc.lineWidth = 1.6; mc.stroke(r.path); }
  mc.lineCap = 'butt';
  mc.font = `italic 500 11.5px ${FONT}`; mc.textAlign = 'center'; mc.textBaseline = 'middle';
  for (const r of riverPaths) { if (!r.mid) continue; mc.strokeStyle = 'rgba(11,15,20,.8)'; mc.lineWidth = 3; mc.strokeText(r.name, r.mid[0], r.mid[1] - 9); mc.fillStyle = 'rgba(150,196,236,.9)'; mc.fillText(r.name, r.mid[0], r.mid[1] - 9); }
  // net transfers between regions: static arcs, width by MW (simulated from the regional balance)
  if (S.metric === 'balance' && D.nat) {
    if (Math.floor(i * 2) !== flowStamp) { flowStamp = Math.floor(i * 2); computeFlows(i); }
    for (const f of flows) {
      mc.strokeStyle = 'rgba(240,184,90,.55)'; mc.lineWidth = Math.max(1.2, Math.min(5, f.mw / 1100)); mc.beginPath();
      for (let k = 0; k <= 20; k++) { const [x, y] = flowPoint(f, 0.1 + 0.78 * k / 20); k ? mc.lineTo(x, y) : mc.moveTo(x, y); } mc.stroke();
      const [x1, y1] = flowPoint(f, 0.86), [x2, y2] = flowPoint(f, 0.9), an = Math.atan2(y2 - y1, x2 - x1), hs = 6 + mc.lineWidth;
      mc.fillStyle = 'rgba(240,184,90,.85)'; mc.beginPath(); mc.moveTo(x2 + Math.cos(an) * hs, y2 + Math.sin(an) * hs); mc.lineTo(x2 + Math.cos(an + 2.5) * hs, y2 + Math.sin(an + 2.5) * hs); mc.lineTo(x2 + Math.cos(an - 2.5) * hs, y2 + Math.sin(an - 2.5) * hs); mc.closePath(); mc.fill();
    }
  }
  if (!D.nat) return;
  const cyc = cycleAt(D.adv, i), labels = [];
  for (const p of D.nat.plants) {
    const av = lerp(p.avail_mw, i) ?? p.installed_mw, f = Math.max(0, Math.min(1, av / p.installed_mw)), x = p._x, y = p._y, r = p._r, risk = plantRisk(p, cyc), sel = S.sel === p.key, hov = S.hover === p.key;
    if (RANK[risk] >= 1) { mc.fillStyle = RISK[risk]; mc.globalAlpha = 0.28; mc.beginPath(); mc.arc(x, y, r + 8, 0, 7); mc.fill(); mc.globalAlpha = 1; mc.strokeStyle = RISK[risk]; mc.lineWidth = 1.5; mc.beginPath(); mc.arc(x, y, r + 8, 0, 7); mc.stroke(); }
    mc.fillStyle = '#0b0f14'; mc.beginPath(); mc.arc(x, y, r + 2.5, 0, 7); mc.fill();
    mc.strokeStyle = 'rgba(233,238,244,.22)'; mc.lineWidth = 3.2; mc.beginPath(); mc.arc(x, y, r, 0, 7); mc.stroke();
    if (f > 0.005) { mc.strokeStyle = '#f2f5f8'; mc.lineWidth = 3.2; mc.beginPath(); mc.arc(x, y, r, -Math.PI / 2, -Math.PI / 2 + Math.PI * 2 * f); mc.stroke(); }
    mc.fillStyle = RANK[risk] >= 1 ? RISK[risk] : 'rgba(233,238,244,.75)'; mc.beginPath(); mc.arc(x, y, 2.4, 0, 7); mc.fill();
    if (sel || hov) { mc.strokeStyle = T.accent; mc.lineWidth = 2; mc.beginPath(); mc.arc(x, y, r + (RANK[risk] >= 1 ? 11 : 6), 0, 7); mc.stroke(); }
    if (RANK[risk] >= 1 || sel || hov) labels.push({ p, risk, x, y, r });
  }
  for (const l of labels) label(l.x + l.r + (RANK[l.risk] >= 1 ? 12 : 7), l.y, l.p.name, { w: 600, left: l.x > MW * 0.62 });
}
function plantAt(ev) {
  if (!D.nat || S.view !== 'map') return null; let best = null, bd = 1e9;
  for (const p of D.nat.plants) { const d = Math.hypot(ev.offsetX - p._x, ev.offsetY - p._y); if (d < p._r + 8 && d < bd) { bd = d; best = p; } }
  return best;
}
map.addEventListener('mousemove', (ev) => {
  const p = plantAt(ev); S.hover = p ? p.key : null; map.style.cursor = p ? 'pointer' : 'default';
  const tip = $('tip');
  if (!p) {
    const dpr = Math.min(devicePixelRatio, 2), rg = S.view === 'map' ? regionPaths.find((r) => mc.isPointInPath(r.path, ev.offsetX * dpr, ev.offsetY * dpr)) : null, v = rg && regionValue(rg.code, tw().cur.i);
    if (!v) { tip.classList.add('hidden'); return; }
    tip.innerHTML = `<b>${esc(rg.name)}</b><span>measured, RTE éCO2mix</span>
      <div class="row"><label>Demand</label><em>${gw(v.dem)} GW</em></div><div class="row"><label>Production</label><em>${gw(v.prod)} GW</em></div>
      <div class="row"><label>of which nuclear</label><em>${gw(v.nuc)} GW</em></div><div class="row"><label>Balance</label><em>${v.bal > 0 ? '+' : ''}${gw(v.bal)} GW</em></div>`;
    tip.classList.remove('hidden'); tip.style.left = Math.min(innerWidth - 250, ev.clientX + 16) + 'px'; tip.style.top = Math.min(innerHeight - 170, ev.clientY + 14) + 'px'; return;
  }
  const i = tw().cur.i, av = lerp(p.avail_mw, i), rt = p.river_temp && p.river_temp.c ? lerp(p.river_temp.c, i) : null;
  const act = (p.notices || []).filter((n) => Date.parse(n.start) <= +dateAt(i) && Date.parse(n.end) > +dateAt(i));
  tip.innerHTML = `<b>${esc(p.name)}</b><span>${esc(String(p.river || '').split('/')[0].trim())}${p.cooling ? ', ' + p.cooling + ' cooling' : ''}</span>
    <div class="row"><label>Available</label><em>${fmt(av)} of ${fmt(p.installed_mw)} MW</em></div>
    <div class="row"><label>Reactors</label><em>${p.units.length}</em></div>
    ${rt != null ? `<div class="row"><label>${p.river_temp.kind === 'main_river' ? 'River' : 'Nearby tributary'}, measured</label><em>${rt.toFixed(1)} °C</em></div>` : ''}
    ${act.length ? `<div class="row"><label>Active EDF notices</label><em>${act.length}</em></div>` : ''}
    <i>${hasTwin(p) ? 'Click to open the 3D twin' : 'Click to select'}</i>`;
  tip.classList.remove('hidden'); tip.style.left = Math.min(innerWidth - 250, ev.clientX + 16) + 'px'; tip.style.top = Math.min(innerHeight - 170, ev.clientY + 14) + 'px';
});
map.addEventListener('mouseleave', () => { S.hover = null; $('tip').classList.add('hidden'); });
map.addEventListener('click', (ev) => { const p = plantAt(ev); if (p) selectPlant(p.key); });

function selectPlant(key) {
  S.sel = key; const p = D.nat && D.nat.plants.find((q) => q.key === key);
  if (p && hasTwin(p)) setView('twin'); renderFleet(true); S.key = null; S.auKey = null;
}
function setView(v) {
  S.view = v; document.body.classList.toggle('view-map', v === 'map'); document.body.classList.toggle('view-twin', v === 'twin');
  if (tw()) { tw().cur.view = v; if (tw().onView) tw().onView(v); }
  $('crumbFrance').classList.toggle('on', v === 'map'); $('crumbSep').classList.toggle('hidden', v === 'map'); $('crumbPlant').classList.toggle('hidden', v === 'map');
  $('crumbPlant').classList.toggle('on', v === 'twin'); $('tip').classList.add('hidden'); S.key = null; if ($('copilot') && !$('copilot').classList.contains('hidden')) renderCopilot();
  if (v === 'map') requestAnimationFrame(layout);
}

// ------------------------------------------------------------------ fleet list, KPIs
let fleetStamp = '';
function renderFleet(force) {
  if (!D.nat) return; const i = tw().cur.i, cyc = cycleAt(D.adv, i), stamp = Math.floor(i) + (cyc ? cyc.as_of_utc : '') + S.sel;
  if (!force && stamp === fleetStamp) return; fleetStamp = stamp;
  const rows = D.nat.plants.map((p) => { const av = lerp(p.avail_mw, i) ?? p.installed_mw; return { p, av, risk: plantRisk(p, cyc) }; })
    .sort((a, b) => RANK[b.risk] - RANK[a.risk] || (b.p.installed_mw - b.av) - (a.p.installed_mw - a.av));
  $('plantList').innerHTML = rows.map(({ p, av, risk }) => `<div class="prow${S.sel === p.key ? ' sel' : ''}" data-k="${p.key}">
    <span class="rdot" style="${RANK[risk] >= 1 ? `background:${RISK[risk]}` : 'background:rgba(233,238,244,.14)'}"></span>
    <span class="pn">${esc(p.name)}</span>
    <span class="pbar"><i style="width:${Math.round(av / p.installed_mw * 100)}%"></i></span>
    <span class="pv"><b>${fmt(av)}</b> / ${fmt(p.installed_mw)}</span></div>`).join('');
  for (const el of $('plantList').children) el.onclick = () => selectPlant(el.dataset.k);
  const sp = D.nat.plants.find((q) => q.key === S.sel), box = $('plantDetail');
  if (!box) return;
  if (!sp || hasTwin(sp)) { box.classList.add('hidden'); return; }
  const now = +dateAt(i), act = (sp.notices || []).filter((n) => Date.parse(n.start) <= now && Date.parse(n.end) > now), rt = sp.river_temp && sp.river_temp.c ? lerp(sp.river_temp.c, i) : null;
  box.classList.remove('hidden');
  box.innerHTML = `<div class="pdh"><b>${esc(sp.name)}</b><a id="pdClose">Close</a></div><div class="pds">${esc(String(sp.river || '').split('/')[0].trim())}${sp.cooling ? ', ' + sp.cooling + ' cooling' : ''}</div>
    ${sp.units.map((u) => { const a = lerp((sp.unit_avail_mw || {})[u.name], i) ?? u.mw; return `<div class="unit"><b style="width:auto;min-width:74px;font-weight:500;font-size:12px">${esc(u.name.replace(/^.*?(\d+)$/, 'Unit $1'))}</b><div class="bar"><div style="width:${Math.round(a / u.mw * 100)}%"></div></div><span>${fmt(a)} MW</span></div>`; }).join('')}
    ${rt != null ? `<div class="pdr"><span>${sp.river_temp.kind === 'main_river' ? 'River' : 'Nearby tributary'} <i class="b m">measured</i></span><b>${rt.toFixed(1)} °C</b></div>` : ''}
    ${act.slice(0, 3).map((n) => `<div class="pdn">${esc(n.unit || '')}: ${esc(n.cause || n.type || 'notice')}, ${fmt(n.available_mw)} MW until ${new Date(n.end).toLocaleDateString('en-GB', { day: 'numeric', month: 'short' })}</div>`).join('')}
    ${(() => { const a = actionsOf(cyc).find((x) => same(x.plant_key, sp)); return a ? `<div class="pdr"><span>Agent recommendation</span></div><div class="pdn" style="margin-top:2px;color:var(--text-1)">${esc(actLine(a))}</div>` : ''; })()}
    <div class="pdn mute">No 3D twin for this plant in the demo.</div>`;
  $('pdClose').onclick = () => { S.sel = null; renderFleet(true); };
}
function renderKPIs(i) {
  const n = D.nat; if (!n) return;
  $('kDemand').textContent = gw(lerp(n.national.demand_mw, i)); $('kNuc').textContent = gw(lerp(n.avail, i)); $('kNucOf').textContent = `/ ${gw(n.installed)} GW`;
  $('kPrice').textContent = fmt(lerp(n.national.price_eur_mwh, i), 0);
}

// ------------------------------------------------------------------ agent output, grouped by site
const ACTION = { FOLLOW_PUBLISHED_ENVIRONMENTAL_REDUCTION: 'Follow the published environmental reduction', MAINTAIN_CURRENT_PLAN: 'Keep the current plan', SCHEDULE_DAY_AHEAD_MODULATION: 'Schedule a day-ahead reduction',
  KEEP_RUNNING: 'Keep running', MAINTAIN: 'Keep running', NO_ACTION: 'No action', MONITOR: 'Keep running and monitor', INTRADAY_CURTAILMENT: 'Reduce now', IMMEDIATE_INTRADAY_CUT: 'Reduce now',
  PREPARE_ASN_DEROGATION: 'Prepare an ASN derogation', REQUEST_ASN_DEROGATION: 'Request an ASN derogation', RAMP_UP: 'Raise output', OPERATE_UNDER_ASN_DEROGATION: 'Operate under the ASN derogation', REDUCE_POWER: 'Reduce power', RAISE_POWER: 'Raise power', HOLD: 'Hold the current plan' };
const actWords = (a) => ACTION[String(a || '').toUpperCase()] || String(a || '').replace(/_/g, ' ').toLowerCase().replace(/^./, (c) => c.toUpperCase());
const plantOf = (k) => (D.nat && D.nat.plants.find((q) => same(k, q))) || null;
const plantName = (k) => { const p = plantOf(k); return p ? p.name : String(k || '').replace(/_/g, ' ').replace(/\b\w/g, (c) => c.toUpperCase()); };
const isPublished = (a) => /PUBLISHED|FOLLOW/i.test(a.action || '');
const actionsOf = (c) => ((c && c.prescription && c.prescription.plant_actions) || []);
const siteAction = (c, re) => actionsOf(c).find((a) => re.test(a.plant_key || '')) || null;
const requestsOf = (c) => ((c && c.prescription && c.prescription.derogation_requests) || []);
const isRequest = (a) => /REQUEST|DEROGATION/i.test(a.action || '');
const pendingOf = (c) => requestsOf(c).filter((r) => !S.decisions[r.request_id]);
const needsApproval = (c) => requestsOf(c).length > 0 || actionsOf(c).some((a) => !isKeep(a) && !isPublished(a) && !isRequest(a));
const mwOf = (r) => r.returns_mw_at_demand_peak ?? r.recoverable_mw_at_demand_peak ?? r.recoverable_mw;
const mwMax = (r) => r.max_returns_mw_72h ?? r.recoverable_mw;
const actLine = (a) => `${actWords(a.action)}${!isKeep(a) && a.recommended_power_pct != null ? ', ' + fmt(a.recommended_power_pct) + '% of full output' : ''}`;
const fold = (id, title, summary, body, cls = '') => `<div class="fold ${cls}${S.open[id] ? ' open' : ''}" data-f="${id}"><div class="foldh"><b>${title}</b><span>${summary}</span></div><div class="foldb">${body}</div></div>`;
function wireFolds(root) { for (const el of root.querySelectorAll('.foldh')) el.onclick = () => { const id = el.parentNode.dataset.f; S.open[id] = !S.open[id]; S.key = null; S.auKey = null; }; }

// small inline charts for the agent log (SVG, rebuilt with the panel)
const LIM = '#f2584c';
function svgChart(series, o = {}) {
  const W = 320, H = o.h || 120, L = 40, R = 8, Tp = 8, B = 18, w = W - L - R, h = H - Tp - B;
  let ta = 1e9, tb = -1e9, lo = 1e9, hi = -1e9;
  for (const s of series) s.t.forEach((t, j) => { const v = s.v[j]; if (v == null) return; ta = Math.min(ta, t); tb = Math.max(tb, t); lo = Math.min(lo, v); hi = Math.max(hi, v); });
  if (o.band) o.band.t.forEach((t, j) => { if (o.band.lo[j] != null) lo = Math.min(lo, o.band.lo[j]); if (o.band.hi[j] != null) hi = Math.max(hi, o.band.hi[j]); });
  if (o.line != null) { lo = Math.min(lo, o.line); hi = Math.max(hi, o.line); }
  if (ta > tb) return '';
  const pad = (hi - lo) * 0.08 || 1; lo -= pad; hi += pad;
  const X = (t) => (L + (t - ta) / Math.max(1, tb - ta) * w).toFixed(1), Y = (v) => (Tp + (1 - (v - lo) / (hi - lo)) * h).toFixed(1), k = o.k || 1, d = o.dec ?? 0;
  const pth = (t, v) => { let st = '', on = false; t.forEach((x, j) => { if (v[j] == null) { on = false; return; } st += (on ? 'L' : 'M') + X(x) + ' ' + Y(v[j]); on = true; }); return st; };
  let g = '';
  for (let t = Math.ceil(ta / 24) * 24; t <= tb; t += 24) g += `<line x1="${X(t)}" x2="${X(t)}" y1="${Tp}" y2="${Tp + h}" stroke="${T.hair}"/><text x="${+X(t) + 3}" y="${H - 5}" fill="${T.t3}" font-size="9.5">${dateAt(t).toLocaleDateString('en-GB', { day: 'numeric', month: 'short', timeZone: 'UTC' })}</text>`;
  for (const v of [lo + pad, hi - pad]) g += `<text x="${L - 4}" y="${+Y(v) + 3}" fill="${T.t3}" font-size="9.5" text-anchor="end">${(v * k).toFixed(d)}</text>`;
  if (o.band) { const b = o.band; g += `<path d="${pth(b.t, b.hi)}${b.t.slice().reverse().map((t, j) => 'L' + X(t) + ' ' + Y(b.lo[b.t.length - 1 - j])).join('')}Z" fill="rgba(125,180,255,.18)"/>`; }
  if (o.line != null) g += `<line x1="${L}" x2="${L + w}" y1="${Y(o.line)}" y2="${Y(o.line)}" stroke="${LIM}" stroke-dasharray="4 3"/>`;
  for (const s of series) g += `<path d="${pth(s.t, s.v)}" fill="none" stroke="${s.col}" stroke-width="1.8"${s.dash ? ` stroke-dasharray="${s.dash}"` : ''}/>`;
  const leg = series.concat(o.band ? [{ col: 'rgba(125,180,255,.5)', label: o.band.label }] : []).concat(o.line != null ? [{ col: LIM, label: o.lineLabel, dash: '4 3' }] : []).filter((s) => s.label)
    .map((s) => `<span><i style="border-top:2px ${s.dash ? 'dashed' : 'solid'} ${s.col}"></i>${esc(s.label)}</span>`).join('');
  return `<svg class="mini-chart" viewBox="0 0 ${W} ${H}" preserveAspectRatio="none">${g}</svg><div class="mini-leg">${leg}</div>`;
}
const dayWord = (d) => new Date(d + 'T12:00:00Z').toLocaleDateString('en-GB', { weekday: 'short', day: 'numeric', month: 'short', timeZone: 'UTC' });
const DAYTYPE = { bridge_day: 'bridge day', public_holiday: 'public holiday', weekend: 'weekend', normal: 'normal day', weekday: 'working day' };
const safeUrl = (u) => (/^https:\/\/[^"'<>\s]+$/.test(String(u || '')) ? u : null);
const traceLink = (c) => { const u = safeUrl(c && c.trace && c.trace.langfuse_url); return u ? `<a href="${u}" target="_blank" rel="noopener">Open trace in Langfuse</a>` : ''; };
function tensionHtml(c) {
  const t = c.tension; if (!t || !(t.indicators || []).length) return '';
  const lv = String(t.level || '').toLowerCase(), col = lv === 'high' ? RISK.critical : lv === 'medium' ? RISK.warning : RISK.normal;
  return `<div class="tens"><div class="reqt">Grid tension: <b style="color:${col}">${esc(lv.replace(/^./, (x) => x.toUpperCase()))}</b></div><div class="kv">${t.indicators.map((x) => `<span>${esc(x.label)}</span><span>${fmt(x.value, /EUR/.test(x.unit) ? 0 : 0)} ${esc(String(x.unit || '').replace('EUR/MWh', '€/MWh'))}</span>`).join('')}</div></div>`;
}
function reviewHtml(c, open) {
  const r = c.forecast_review; if (!r) return '';
  const cor = (r.corrections || []).filter((x) => x.applied !== false);
  if (!cor.length) return `<div class="stat">Demand forecast reviewed by the orchestrator: no correction.</div>`;
  const cal = (r.calendar || []).filter((d) => d.day_type && !/^(normal|weekday|working)/.test(d.day_type));
  const hs = r.hindsight || {}, hd = Object.keys(hs).sort();
  let body = `<p>${esc(r.forecast_review || r.summary || '')}</p>`;
  if (cal.length) body += `<p>Calendar: ${cal.map((d) => `<em>${dayWord(d.date)}</em> is a ${esc(DAYTYPE[d.day_type] || d.day_type.replace(/_/g, ' '))}${d.public_holiday ? ' (' + esc(d.public_holiday) + ')' : ''}`).join('; ')}.</p>`;
  body += '<ul>' + cor.map((x) => `<li><em>${dayWord(x.date)}</em>: demand x ${x.factor}. ${esc(x.reason || '')} Peak (median) ${gw(x.day_peak_q50_mw_before)} to ${gw(x.day_peak_q50_mw_after)} GW.</li>`).join('') + '</ul>';
  if (hd.length) body += `<div class="kv">${hd.map((d) => `<span>Error on ${dayWord(d)}, hindsight</span><span>${fmt(hs[d].mae_before_mw)} to ${fmt(hs[d].mae_after_mw)} MW</span>`).join('')}</div>`;
  if (open && r.demand_before_review && c.demand_forecast_used) {
    const b = r.demand_before_review, u = c.demand_forecast_used;
    const useLoad = !!(D.load && D.load.load_mw);
    const a = useLoad ? D.load.load_mw : (D.nat && D.nat.national.demand_mw);
    const ser = [{ t: b.t_idx, v: b.q50, col: T.forecast, dash: '5 3', label: 'Timestral, before review' }, { t: u.t_idx, v: u.q50, col: T.simulated, label: 'after review' }];
    if (a) ser.unshift({ t: b.t_idx, v: b.t_idx.map((t) => a[t] ?? null), col: T.measured, label: useLoad ? 'measured Load (Energy-Charts)' : 'measured éCO2mix cons-def (hindsight)' });
    body += svgChart(ser, { k: 1e-3, dec: 0, band: { t: u.t_idx, lo: u.q10, hi: u.q90, label: '8 in 10 band after review' } }) + `<div class="stat">National demand, GW (median; ${useLoad ? 'Energy-Charts Load matches Timestral target series' : 'note: éCO2mix cons-def averages +0.9 GW above Energy-Charts Load'}).</div>`;
  }
  const tot = c.trace && c.trace.scores ? c.trace.scores : {};
  return fold('c' + c.t_idx + 'f', 'Demand forecast review', `${cor.length} day${cor.length > 1 ? 's' : ''} corrected${tot.demand_error_before_review_mw != null ? `, error ${fmt(tot.demand_error_before_review_mw)} to ${fmt(tot.demand_error_after_review_mw)} MW` : ''}`, body, 'hl');
}
function plantAgentHtml(rep, id, open, title = 'Saint-Laurent plant agent') {
  if (!rep || !rep.decision) return '';
  const dcs = rep.decision, cf = rep.counterfactuals_tested || [], res = dcs.result || {};
  let body = `<p><em>${esc(actWords(dcs.action))}</em> at ${fmt(dcs.power_pct, dcs.power_pct % 1 ? 1 : 0)}% of installed capacity${dcs.start_hour_offset != null ? ', from hour ' + dcs.start_hour_offset : ''}. Decided by ${esc(dcs.decided_by || 'plant agent')}${dcs.verified_by_code ? ', checked by code' : ''}.${res.max_daily_heating_q90_c != null ? ` Highest daily heating, 1 in 10 case: ${Number(res.max_daily_heating_q90_c).toFixed(2)} °C against a limit of ${fmt(res.limit_daily_mean_heating_c, 1)} °C.` : ''}</p>`;
  if (cf.length) body += `<div class="reqt">Simulations the agent ran</div><div class="kv">${cf.map((x) => `<span>${fmt(x.power_pct)}% from hour ${x.start_hour_offset ?? 0}</span><span>${x.max_daily_heating_q90_c != null ? Number(x.max_daily_heating_q90_c).toFixed(2) + ' °C' : '--'} ${x.complies_at_q90 ? 'within limit' : 'over limit'}${x.lost_mwh_vs_published_plan ? ', ' + fmt(x.lost_mwh_vs_published_plan) + ' MWh lost' : ''}</span>`).join('')}</div>`;
  const cv = rep.curves;
  if (open && cv && cv.baseline && cv.decision) {
    body += svgChart([{ t: cv.baseline.t_idx, v: cv.baseline.heating_q90_c, col: T.forecast, dash: '5 3', label: 'if nothing changes' }, { t: cv.decision.t_idx, v: cv.decision.heating_q90_c, col: T.simulated, label: 'agent decision' }], { dec: 1, line: res.limit_daily_mean_heating_c ?? 1, lineLabel: 'limit' }) + '<div class="stat">River heating by the plant, 1 in 10 case, °C (simulated).</div>';
    body += svgChart([{ t: cv.baseline.t_idx, v: cv.baseline.power_mw, col: T.forecast, dash: '5 3', label: 'if nothing changes' }, { t: cv.decision.t_idx, v: cv.decision.power_mw, col: T.simulated, label: 'agent decision' }], { h: 90 }) + '<div class="stat">Plant output, MW.</div>';
  }
  return fold(id, title, `${actWords(dcs.action)}, ${fmt(dcs.power_pct)}%, ${cf.length} simulation${cf.length === 1 ? '' : 's'}`, body);
}
function stressHtml(c) {
  const st = D.adv && D.adv.stress_test, e = st && (st.cycles || []).find((x) => x.as_of_utc === c.as_of_utc); if (!e) return '';
  const id = 'c' + c.t_idx + 'x', open = !!S.open[id], a = e.standard_rule, b = e.under_derogation;
  const line = (r, lab) => (r && r.decision ? `<span>${lab}</span><span>${esc(actWords(r.decision.action))}, ${fmt(r.decision.power_pct)}%${r.decision.result && r.decision.result.max_daily_heating_q90_c != null ? ', heating ' + Number(r.decision.result.max_daily_heating_q90_c).toFixed(2) + ' °C' : ''}</span>` : '');
  let body = `<p>${esc(st.note || e.scenario || '')}</p><div class="kv">${line(a, `Standard rule (${fmt(a && a.decision && a.decision.result && a.decision.result.limit_daily_mean_heating_c, 1)} °C)`)}${line(b, `Under a granted derogation (${fmt(st.relaxed_limit_c, 1)} °C)`)}</div>`;
  if (open && a && a.curves && b && b.curves) body += svgChart([{ t: a.curves.decision.t_idx, v: a.curves.decision.power_mw, col: T.forecast, label: 'standard rule' }, { t: b.curves.decision.t_idx, v: b.curves.decision.power_mw, col: T.simulated, dash: '5 3', label: 'under derogation' }], { h: 90 }) + '<div class="stat">Plant output in the what-if, MW.</div>';
  const u = safeUrl(e.langfuse_url); if (u) body += `<p><a href="${u}" target="_blank" rel="noopener">Open the what-if trace in Langfuse</a></p>`;
  return fold(id, 'What-if: Loire flow at ' + Math.round((e.flow_factor ?? st.flow_factor) * 100) + '%', 'stress test, not a forecast', body, 'whatif');
}

function renderSite(i) {
  const c = cycleAt(D.adv, i), rp = tw().replay, now = +dateAt(i), key = [c && c.as_of_utc, Math.floor(i), JSON.stringify(S.open)].join('|');
  if (key === S.key) return; S.key = key;
  const box = $('siteSections'); if (!box) return;
  const a = c && siteAction(c, /laurent/i), rep = c && (c.plant_reports || []).find((r) => /laurent/i.test(r.plant_key || '')), crit = (c && c.critic) || {}, warns = crit.warnings || [];
  const latest = {}; for (const n of rp.notices || []) { if (Date.parse(n.published) > now) continue; const k = n.raw_id || n.start + n.unit; if (!latest[k] || (n.version || 0) > (latest[k].version || 0)) latest[k] = n; }
  const notices = Object.values(latest).filter((n) => !/annul/i.test(n.status || '') && Date.parse(n.end) > now && Date.parse(n.start) < now + 72 * 3600e3 && n.available_mw < 900).sort((x, y) => Date.parse(x.start) - Date.parse(y.start));
  const dt = (d) => new Date(d).toLocaleString('en-GB', { timeZone: 'Europe/Paris', day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' });
  box.innerHTML =
    fold('s1', 'Recommendation', a ? esc(actWords(a.action)) : 'none yet', a ? `<p>${esc(a.rationale || '')}</p>${a.heating_margin_q90_c != null ? `<p>Heating margin in the 1 in 10 case: <em>${Number(a.heating_margin_q90_c).toFixed(2)} °C</em></p>` : ''}${rep && rep.summary && rep.summary.trim() !== (a.rationale || '').trim() ? `<p>${esc(rep.summary)}</p>` : ''}${rep && rep.decision ? `<p>Agent decision: <em>${fmt(rep.decision.power_pct, rep.decision.power_pct % 1 ? 1 : 0)}%</em> of installed capacity, ${(rep.counterfactuals_tested || []).length} simulation${(rep.counterfactuals_tested || []).length === 1 ? '' : 's'} run, checked by code.</p>` : ''}<p>Issued ${when(new Date(c.as_of_utc))}. <a data-open="audit">Open the agent log</a></p>` : '<p>The agents have not issued a cycle yet.</p>') +
    fold('s2', 'Regulation', 'heating at most 1.0 °C', '<p>The plant may heat the Loire by at most <em>1.0 °C</em> as a daily mean (1.5 °C when flow is under 100 m³/s and the upstream water is under 15 °C). Source: EDF open data, ASN decision 2015-DC-0498.</p><p>EDF lists no absolute temperature limit for this plant.</p>') +
    fold('s3', 'EDF notices', notices.length ? notices.length + ' in the next 72 h' : 'none in the next 72 h', notices.length ? '<ul>' + notices.map((n) => `<li><em>${esc(n.unit)}</em> at ${fmt(n.available_mw)} MW, ${dt(n.start)} to ${dt(n.end)}${n.cause ? ' (' + esc(n.cause) + ')' : ''}</li>`).join('') + '</ul>' : '<p>Both reactors are declared fully available.</p>') +
    (() => { const fr = flowReview(c); if (!fr) return ''; const sh = flowShift(fr), ev = fr.evidence || {}, hs = fr.hindsight || {}, co = fr.correction || {}, b3 = co.first_day_flow_q10_q50_q90_before_m3s, a3 = co.first_day_flow_q10_q50_q90_after_m3s;
      return fold('s6', 'Flow forecast check', sh != null ? shiftWords(sh) : 'kept', `<p><em>${esc(fr.verdict || '')}</em></p>${fr.flow_review ? `<p>${esc(fr.flow_review)}</p>` : ''}${b3 && a3 ? `<p>First day, median flow: ${fmt(b3[1], 1)} to <em>${fmt(a3[1], 1)} m³/s</em>.</p>` : ''}${ev.upstream_mean_change_last_day_pct != null ? `<p>Upstream stations changed ${fmt(ev.upstream_mean_change_last_day_pct, 1)}% on the last day; the forecast implied ${fmt(ev.change_the_forecast_implies_pct, 1)}%.</p>` : ''}${hs.mae_before_m3s != null ? `<p>In hindsight, error ${fmt(hs.mae_before_m3s, 1)} m³/s before the check, ${fmt(hs.mae_after_m3s, 1)} after.</p>` : ''}`); })() +
    fold('s4', 'Checks', warns.length ? warns.length + ' warning' + (warns.length > 1 ? 's' : '') : 'no warnings', warns.length ? '<ul>' + warns.map((w) => `<li>${esc(w)}</li>`).join('') + '</ul>' : '<p>No warnings.</p>') +
    fold('s5', 'Audit trail', c && c.trace && c.trace.langfuse_trace_id ? 'trace ' + String(c.trace.langfuse_trace_id).slice(0, 8) : '', c ? `<p>Forecast: ${esc((D.fc && D.fc.meta && D.fc.meta.model) || 'Timestral')}. Agents: Mistral Large 4${c.trace && c.trace.latency_ms ? ', ' + (c.trace.latency_ms / 1000).toFixed(0) + ' s' : ''}${c.trace && c.trace.output_tokens ? ', ' + fmt((c.trace.input_tokens || 0) + c.trace.output_tokens) + ' tokens' : ''}.</p>${c.trace && c.trace.langfuse_trace_id ? `<p>Langfuse trace ${esc(c.trace.langfuse_trace_id)}</p>` : ''}${traceLink(c) ? `<p>${traceLink(c)}</p>` : ''}<p><a data-open="audit">Open the agent log</a></p>` : '');
  wireFolds(box); for (const el of box.querySelectorAll('a[data-open]')) el.onclick = () => openAudit(true);
}

function openAudit(on) { if (on) $('copilot').classList.add('hidden'); $('audit').classList.toggle('hidden', !on); S.auKey = null; if (on) { const c = cycleAt(D.adv, tw().cur.i); if (c) S.open['c' + c.t_idx] = true; } }
function renderAudit(i) {
  if ($('audit').classList.contains('hidden') || !D.adv) return;
  const cur = cycleAt(D.adv, i), key = [cur && cur.as_of_utc, JSON.stringify(S.open), JSON.stringify(S.decisions)].join('|');
  if (key === S.auKey) return; S.auKey = key;
  const list = D.adv.cycles.filter((c) => c.t_idx <= i).sort((x, y) => y.t_idx - x.t_idx), body = $('auBody');
  body.innerHTML = list.length ? list.map((c) => {
    const rx = c.prescription || {}, nc = rx.national_context || {}, acts = actionsOf(c), crit = c.critic || {}, id = idOf(c), dec = S.decisions[id], need = needsApproval(c);
    const red = acts.filter((a) => !isKeep(a)).length, risk = RISK[c.risk_level] ? c.risk_level : 'normal';
    const reqs = requestsOf(c), pend = pendingOf(c).length, ten = c.tension || null;
    const sum = reqs.length ? (pend ? `${pend} derogation request${pend > 1 ? 's' : ''} to approve` : `${reqs.length} request${reqs.length > 1 ? 's' : ''} decided`) : need ? (dec ? (dec.status === 'approved' ? 'approved' : 'rejected') : 'needs your approval') : red ? `${red} site${red > 1 ? 's' : ''} reduced by notice` : 'no change';
    const dtu = (x) => (/^\d{4}-/.test(String(x)) ? new Date(x).toLocaleString('en-GB', { timeZone: 'Europe/Paris', day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' }) : esc(x));
    const reqHtml = reqs.map((r) => { const d = S.decisions[r.request_id], br = (c.branches || {})[r.request_id], out = d && br ? (d.status === 'approved' ? br.if_approved : br.if_rejected) : null;
      const liveReplan = d && d.status === 'approved' && d.replan ? d.replan : null;
      const recLabel = d && d.rec ? (d.rec === 'recorded' ? 'Recorded in SQLite, JSONL, and Langfuse.' : d.rec === 'sending' ? 'Recording...' : d.rec === 'revoking' ? 'Revoking...' : d.rec.startsWith('saved') ? 'Persisted in SQLite + JSONL decision log.' : 'Not recorded: ' + esc(d.rec)) : '';
      return `<div class="req${d ? ' done' : ''}"><div class="reqh"><b>${esc(plantName(r.plant_key))}</b><span>${(r.units || []).map(esc).join(', ')}</span></div>
        <div class="reqn">Would return <em>${fmt(mwOf(r))} MW</em> at the demand peak${mwMax(r) != null && mwMax(r) !== mwOf(r) ? ', up to ' + fmt(mwMax(r)) + ' MW within 72 h' : ''}. From ${dtu(r.from_utc)}${r.until_utc ? ' until ' + dtu(r.until_utc) : ''}.</div>
        ${S.open['r' + r.request_id] ? `<div class="reqw">${esc(r.rationale || '')}</div>` : `<a data-why="r${esc(r.request_id)}">Why</a>`}
        ${d ? `<div class="stat"><b style="color:var(--text-1)">${d.status === 'approved' ? 'Approved' : 'Rejected'}</b> by ${esc(d.operator || 'the duty officer')}, ${esc(d.at)}. <a data-undo="${esc(r.request_id)}">Undo / revoke</a>${recLabel ? `<br><span class="rec${/recorded|Persisted|Recording|Revoking/.test(recLabel) ? '' : ' err'}">${recLabel}</span>` : ''}</div>${out ? `<div class="branch ${d.status}"><b>${esc(out.headline || '')}</b>${(out.plant_actions || []).map((pa) => `<div class="site"><b>${esc(plantName(pa.plant_key))}</b>: <span class="w">${esc(actLine(pa))}</span></div>`).join('')}${out.plant_report && out.plant_report.summary ? `<p>${esc(out.plant_report.summary)}</p>` : ''}</div>` : ''}${liveReplan ? `<div class="branch approved"><b>On-demand live re-plan (${esc(liveReplan.plant_name || r.plant_key)})</b><p>${esc(liveReplan.summary || 'Environmental curtailment lifted for this window.')}</p></div>` : ''}` : `<div class="mini"><button class="primary" data-ok="${esc(r.request_id)}">${!DATA && !br ? 'Approve & re-plan' : 'Approve'}</button><button data-no="${esc(r.request_id)}">Reject</button></div>`}</div>`; }).join('');
    const tenLine = ten ? `<span>Grid tension</span><span>${esc(String(ten.level || '').replace(/^./, (x) => x.toUpperCase()))}</span>` : '';
    const aps = c.approval_summary && c.approval_summary.if_all_approved;
    const sites = acts.slice().sort((x, y) => (isKeep(x) ? 1 : 0) - (isKeep(y) ? 1 : 0)).map((a) => `<div class="site"><b>${esc(plantName(a.plant_key))}</b>: <span class="w">${esc(actLine(a))}</span>${a.rationale ? '<br>' + esc(a.rationale) : ''}</div>`).join('');
    const slr = (c.plant_reports || []).find((r) => /laurent/i.test(r.plant_key || ''));
    const hH = horizonOf(c, cycleAt(D.fc, c.t_idx));
    const isLive = c.origin_kind === 'live_run';
    const provTag = isLive ? `<i class="taglive">LIVE RUN</i>` : `<i class="tagcached">CACHED</i>`;
    const carried = c.active_derogations_applied || [];
    const carriedHtml = carried.length ? `<div class="carried"><b>Carried-over active derogation${carried.length > 1 ? 's' : ''}:</b> ${carried.map((x) => `${esc(plantName(x.plant_key || x.plant_name))} (until ${dtu(x.until_utc || '72 h')})`).join(', ')}</div>` : '';
    const hva = c.heuristic_vs_agent;
    const hvaHtml = hva ? `<div class="stat">Provenance: <em>${esc(c.data_source || 'snapshot')}</em>${c.execution_mode ? ' · ' + esc(c.execution_mode) : ''} · demand check: <em>${esc(hva.demand_calendar || 'n/a')}</em> · flow check: <em>${esc(hva.upstream_flow || 'n/a')}</em>.</div>` : '';
    const b = `<p>${esc(c.headline || '')}</p>${hvaHtml}${carriedHtml}${traceLink(c) ? `<p>${traceLink(c)}</p>` : ''}
      ${tensionHtml(c)}${reviewHtml(c, !!S.open['c' + c.t_idx + 'f'])}${flowReview(c) ? `<div class="stat">River flow forecast, checked by the Saint-Laurent agent: ${esc(flowReview(c).verdict || flowReview(c).flow_review || (flowShift(flowReview(c)) != null ? shiftWords(flowShift(flowReview(c))) : 'kept'))}</div>` : ''}${plantAgentHtml(slr, 'c' + c.t_idx + 'p', !!S.open['c' + c.t_idx + 'p'])}
      ${reqs.length ? `<div class="reqs"><div class="reqt">Derogation requests to the nuclear safety authority (ASN)</div>${reqHtml}${aps ? `<div class="stat">If all are approved: ${fmt(aps.returns_mw_at_demand_peak)} MW back at the demand peak; offline for environmental constraints at the peak goes from ${fmt(aps.environmental_offline_at_peak_mw_before)} to ${fmt(aps.environmental_offline_at_peak_mw_after)} MW.</div>` : ''}</div>` : ''}
      <div class="kv">${tenLine}<span>Peak demand, next ${hH} h (forecast)</span><span>${gw(nc.peak_demand_q50_mw)} GW, up to ${gw(nc.peak_demand_q90_mw)}</span>
        <span>Nuclear offline (EDF notices)</span><span>${gw(nc.offline_nuclear_remit_mw)} GW</span>
        ${nc.offline_environmental_remit_mw != null ? `<span>of which environmental constraints</span><span>${gw(nc.offline_environmental_remit_mw)} GW</span>` : ''}
        ${nc.day_ahead_price_published && nc.day_ahead_price_published.peak_eur_mwh != null ? `<span>Day-ahead price, peak (published)</span><span>${fmt(nc.day_ahead_price_published.peak_eur_mwh)} €/MWh</span>` : ''}</div>
      ${fold('c' + c.t_idx + 's', 'By site', acts.length + ' site' + (acts.length === 1 ? '' : 's'), sites || '<p>No action.</p>')}
      ${fold('c' + c.t_idx + 'k', 'Checks', (crit.warnings || []).length + ' warning' + ((crit.warnings || []).length === 1 ? '' : 's') + ((crit.blocking_issues || []).length ? ', ' + crit.blocking_issues.length + ' blocking' : ''), '<ul>' + (((crit.blocking_issues || []).map((w) => `<li style="color:var(--risk-critical)"><b>BLOCKING:</b> ${esc(w)}</li>`).join('')) + ((crit.warnings || []).map((w) => `<li>${esc(w)}</li>`).join('')) || '<li>No warnings.</li>') + '</ul>')}
      ${stressHtml(c)}
      ${fold('c' + c.t_idx + 't', 'Trade-off', '', `<p>${esc(rx.tradeoff_summary || '')}</p>`)}
      ${fold('c' + c.t_idx + 'a', 'Audit trail', c.trace && c.trace.langfuse_trace_id ? 'trace ' + String(c.trace.langfuse_trace_id).slice(0, 8) : '', `<p>Forecast: ${esc(c.forecasts_source || (D.fc && D.fc.meta && D.fc.meta.model) || 'Timestral')}. Origin: ${isLive ? 'live run (' + esc(c.run_id || 'local') + ')' : 'cached replay'}${c.trace && c.trace.latency_ms ? ', ' + (c.trace.latency_ms / 1000).toFixed(1) + ' s' : ''}${c.trace && c.trace.output_tokens ? ', ' + fmt((c.trace.input_tokens || 0) + c.trace.output_tokens) + ' tokens' : ''}.</p>${c.trace && c.trace.langfuse_trace_id ? `<p>Langfuse trace ${esc(c.trace.langfuse_trace_id)}</p>` : ''}${traceLink(c) ? `<p>${traceLink(c)}</p>` : ''}`)}
      ${reqs.length ? '' : need ? (dec ? `<div class="stat">${dec.status === 'approved' ? 'Approved' : 'Rejected'} by the duty officer, ${esc(dec.at)}. <a data-undo="${esc(id)}">Undo</a></div>` : `<div class="mini"><button class="primary" data-ok="${esc(id)}">Approve</button><button data-no="${esc(id)}">Reject</button></div>`) : '<div class="stat">Logged automatically: no new change to plant output was requested, so no approval is needed.</div>'}`;
    return fold('c' + c.t_idx, `<i class="rd" style="display:inline-block;background:${RISK[risk]};margin-right:8px"></i>${when(new Date(c.as_of_utc))}${provTag}${c === cur && i - c.t_idx <= 24 ? '<i class="tagnow" style="font-style:normal">CURRENT</i>' : ''}`, sum, b, 'cyc' + (c === cur ? ' now' : '') + (isLive ? ' live' : ''));
  }).join('') : '<p class="stat" style="padding:14px 0">No decision cycle yet at this point of the replay.</p>';
  wireFolds(body);
  const findReqCycle = (id) => {
    for (const c of D.adv.cycles) {
      const rq = requestsOf(c).find((r) => r.request_id === id);
      if (rq) return { c, rq };
    }
    return null;
  };
  const decide = (id, status) => {
    const hit = findReqCycle(id);
    S.decisions[id] = { status, at: when(dateAt(tw().cur.i)), operator: 'duty officer' }; save(); S.auKey = null; S.orKey = null;
    if (DATA || !hit) return;
    const needsReplan = status === 'approved' && !(hit.c.branches && hit.c.branches[id] && hit.c.branches[id].if_approved);
    S.decisions[id].rec = 'sending';
    fetch('/api/decisions', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ request_id: id, decision: status, operator: 'duty officer', note: 'from the control room', replan: needsReplan }),
    })
      .then((r) => r.json())
      .then((j) => {
        if (j.ok && j.recorded) {
          S.decisions[id] = formatServerDecision(j.recorded);
          if (j.active_derogations) S.activeDerogs = j.active_derogations;
        } else if (S.decisions[id]) {
          S.decisions[id].rec = j.error || 'error';
        }
        S.auKey = null; S.orKey = null;
      })
      .catch((e) => { if (S.decisions[id]) { S.decisions[id].rec = String(e.message || e); S.auKey = null; S.orKey = null; } });
  };
  const revoke = (id) => {
    if (DATA) { delete S.decisions[id]; save(); S.auKey = null; S.orKey = null; return; }
    if (S.decisions[id]) { S.decisions[id].rec = 'revoking'; S.auKey = null; }
    fetch('/api/decisions/' + encodeURIComponent(id) + '/revoke', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ operator: 'duty officer', note: 'revoked from control room UI' }),
    })
      .then((r) => r.json())
      .then((j) => {
        if (j.ok) {
          delete S.decisions[id];
          if (j.active_derogations) S.activeDerogs = j.active_derogations;
        } else if (S.decisions[id]) {
          S.decisions[id].rec = j.error || 'revoke failed';
        }
        S.auKey = null; S.orKey = null;
      })
      .catch((e) => { if (S.decisions[id]) { S.decisions[id].rec = String(e.message || e); S.auKey = null; } });
  };
  for (const el of body.querySelectorAll('[data-ok]')) el.onclick = () => decide(el.dataset.ok, 'approved');
  for (const el of body.querySelectorAll('[data-no]')) el.onclick = () => decide(el.dataset.no, 'rejected');
  for (const el of body.querySelectorAll('[data-undo]')) el.onclick = () => revoke(el.dataset.undo);
  for (const el of body.querySelectorAll('[data-why]')) el.onclick = () => { S.open[el.dataset.why] = true; S.auKey = null; };
}
function renderStatus(i) {
  const c = cycleAt(D.adv, i), risk = c && RISK[c.risk_level] ? c.risk_level : 'normal';
  const pend = c ? (requestsOf(c).length ? pendingOf(c).length : (needsApproval(c) && !S.decisions[idOf(c)] ? 1 : 0)) : 0;
  $('auditDot').style.background = c ? RISK[risk] : RISK.normal; $('auditWord').textContent = c ? RISK_WORD[risk] + (pend ? ` · ${pend} to approve` : '') : 'No cycle yet';
}

// ------------------------------------------------------------------ Copilotstral (questions and answers, small Mistral model)
const CO = { msgs: [], busy: false };
const API = location.protocol.startsWith('http') ? '/api/copilot' : 'http://127.0.0.1:8777/api/copilot';
function copilotContext() {
  const t = tw(), i = t.cur.i, rp = t.replay, c = cycleAt(D.adv, i), fc = cycleAt(D.fc, i), n = D.nat, r1 = (v, d = 1) => (v == null ? null : +Number(v).toFixed(d));
  const mx = (a) => (a && a.length ? Math.max(...a) : null), mn = (a) => (a && a.length ? Math.min(...a) : null), sl = fc && fc.saint_laurent;
  return {
    replay_time_paris: when(dateAt(i)), note: 'Replay of June–July 2026 heatwave window (with optional live server runs).', view: S.view === 'twin' ? 'Saint-Laurent B plant view' : 'France map',
    national: n ? { demand_gw_eco2mix_cons_def: r1(lerp(n.national.demand_mw, i) / 1000), demand_gw_energy_charts_load: D.load && D.load.load_mw ? r1(lerp(D.load.load_mw, i) / 1000) : null, nuclear_available_gw_from_edf_notices: r1(lerp(n.avail, i) / 1000), nuclear_installed_gw: r1(n.installed / 1000), day_ahead_price_eur_mwh: r1(lerp(n.national.price_eur_mwh, i), 0) } : null,
    fleet_sites_below_full_availability: n ? n.plants.map((p) => ({ site: p.name, available_mw: Math.round(lerp(p.avail_mw, i)), installed_mw: p.installed_mw })).filter((p) => p.available_mw < p.installed_mw - 20).sort((a, b) => (b.installed_mw - b.available_mw) - (a.installed_mw - a.available_mw)) : [],
    saint_laurent: { river: 'Loire', reactors: '2 x 915 MW, cooling towers', loire_temperature_c_measured_6km_downstream: r1(lerp(rp.river_temp_c, i)), loire_flow_m3s_measured_at_orleans: r1(lerp(rp.river_flow_m3s, i)), air_temperature_c_weather_model: r1(lerp(rp.air_temp_c, i)),
      available_power_mw: { B1: Math.round(lerp(rp.unit_avail_mw.B1, i)), B2: Math.round(lerp(rp.unit_avail_mw.B2, i)) }, what_if_plant_output_pct: Math.round(t.cur.what * 100),
      river_heating_by_plant_c_simulated: r1(t.heating(i, t.cur.what), 2), heating_limit_c: 1.0, regulation: 'River heating at most 1.0 C as a daily mean (ASN decision 2015-DC-0498, EDF open data); no absolute temperature limit is listed for this plant. Heating is simulated with a simple heat balance, not measured.',
      forecast_timestral: sl ? { horizon_h: sl.river_temp_c.t_idx.length, loire_temperature_c_max_median: r1(mx(sl.river_temp_c.q50)), loire_temperature_c_max_1_in_10: r1(mx(sl.river_temp_c.q90)), loire_flow_m3s_min_median: r1(mn(sl.river_flow_m3s.q50)), loire_flow_m3s_min_1_in_10: r1(mn(sl.river_flow_m3s.q10)), heating_c_max_median: r1(mx(sl.heating_c.q50), 2), heating_c_max_1_in_10: r1(mx(sl.heating_c.q90), 2) } : null },
    demand_forecast_timestral: fc && fc.national_demand_mw ? { horizon_h: horizonOf(c, fc), target_series: 'energy_charts_public_power.Load', peak_gw_median: r1(mx(fc.national_demand_mw.q50) / 1000), peak_gw_1_in_10: r1(mx(fc.national_demand_mw.q90) / 1000) } : null,
    agents_latest_cycle: c ? { issued_paris: when(new Date(c.as_of_utc)), fleet_level: c.risk_level, headline: c.headline, offline_nuclear_gw: r1((c.prescription.national_context || {}).offline_nuclear_remit_mw / 1000), offline_environmental_constraints_gw: r1((c.prescription.national_context || {}).offline_environmental_remit_mw / 1000),
      recommendations_by_site: actionsOf(c).map((a) => ({ site: plantName(a.plant_key), recommendation: actLine(a), why: a.rationale })), checks_warnings: ((c.critic || {}).warnings || []).slice(0, 4), human_approval: needsApproval(c) ? 'needed' : 'not needed: no new change to plant output was requested' } : null,
    glossary: { measured: 'sensor or operator data', forecast: 'Timestral time-series model, median and 8 in 10 band', simulated: 'computed by a simple model, not measured', EDF_notice: 'outage or reduction published by EDF' },
  };
}
function renderCopilot() {
  const b = $('coBody');
  b.innerHTML = CO.msgs.length ? CO.msgs.map((m) => `<div class="msg ${m.role === 'user' ? 'u' : m.role === 'error' ? 'e' : 'a'}${m.wait ? ' wait' : ''}">${esc(m.content)}${m.meta ? `<small>${esc(m.meta)}</small>` : ''}</div>`).join('') : '<div class="msg a">Ask me about what you see: a plant, the fleet, a forecast, a term. I read the same data as the dashboard at the current replay time.</div>';
  b.scrollTop = b.scrollHeight;
  const sug = S.view === 'twin' ? ['How much margin does Saint-Laurent have?', 'What would change that margin?', 'Is the river temperature measured?'] : ['Why is the fleet at this level?', 'Which sites are reduced and why?', 'Will demand peak higher tomorrow?'];
  $('coSug').innerHTML = CO.msgs.length > 1 ? '' : sug.map((q) => `<button type="button">${esc(q)}</button>`).join('');
  for (const el of $('coSug').children) el.onclick = () => ask(el.textContent);
}
async function ask(q) {
  q = (q || '').trim(); if (!q || CO.busy) return; CO.busy = true; $('coSend').disabled = true; $('coIn').value = '';
  CO.msgs.push({ role: 'user', content: q }); CO.msgs.push({ role: 'assistant', content: 'Thinking...', wait: true }); renderCopilot();
  try {
    const r = await fetch(API, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ messages: CO.msgs.filter((m) => !m.wait && m.role !== 'error').map((m) => ({ role: m.role, content: m.content })), context: copilotContext() }) });
    const j = await r.json(); CO.msgs.pop();
    if (j.reply) CO.msgs.push({ role: 'assistant', content: j.reply, meta: `${j.model || 'Mistral Small'} · ${(j.latency_ms / 1000).toFixed(1)} s · data at ${when(dateAt(tw().cur.i))}` }); else CO.msgs.push({ role: 'error', content: j.error || 'No answer.' });
  } catch (e) { CO.msgs.pop(); CO.msgs.push({ role: 'error', content: 'Copilotstral needs the local server: python3 twin/server.py' }); }
  CO.busy = false; $('coSend').disabled = false; renderCopilot(); $('coIn').focus();
}
function openCopilot(on) { if (on) $('audit').classList.add('hidden'); $('copilot').classList.toggle('hidden', !on); if (on) { renderCopilot(); setTimeout(() => $('coIn').focus(), 50); } }
$('bCopilot').onclick = () => openCopilot($('copilot').classList.contains('hidden')); $('coClose').onclick = () => openCopilot(false);
$('coForm').onsubmit = (e) => { e.preventDefault(); ask($('coIn').value); };
$('coIn').addEventListener('keydown', (e) => e.stopPropagation());

// the Saint-Laurent plant agent's check of the Timestral river flow forecast (key flow_forecast_review, optional)
const flowReview = (c) => (c && c.flow_forecast_review) || null;
const flowShift = (fr) => (fr && fr.correction && fr.correction.shift_pct != null ? fr.correction.shift_pct : null);
const shiftWords = (p) => `${p < 0 ? 'lowered' : 'raised'} ${Math.abs(p).toFixed(Math.abs(p) < 10 ? 1 : 0).replace(/\.0$/, '')}%`;

// ------------------------------------------------------------------ live agent run (Starlette + SSE, hot-swaps UI, persists in SQLite)
const LIVE = {
  serverOk: false,
  health: null,
  state: 'idle', // idle | running | done | failed | cancelled
  runId: null,
  date: null,
  step: '',
  detail: '',
  elapsed: 0,
  traceUrl: '',
  runTimestral: false,
  useLlm: false,
  es: null,
  ingestMsg: '',
};
async function checkServerHealth() {
  if (DATA || !location.protocol.startsWith('http')) { LIVE.serverOk = false; return; }
  try {
    const r = await fetch('/api/health', { cache: 'no-store' });
    if (!r.ok) { LIVE.serverOk = false; return; }
    LIVE.health = await r.json();
    LIVE.serverOk = !!LIVE.health.ok;
    if (LIVE.useLlm === false && LIVE.health.mistral_configured && LIVE.state === 'idle' && !LIVE._userToggledLlm) {
      LIVE.useLlm = true;
    }
    S.orKey = null;
  } catch (e) { LIVE.serverOk = false; }
}
function updateLiveBox() {
  const box = $('orLive');
  if (box) { box.innerHTML = liveHtml(); wireLive(); }
}
function liveHtml() {
  if (!LIVE.serverOk) return '';
  const h = LIVE.health || {}, link = safeUrl(LIVE.traceUrl);
  const srcChip = `<span class="lchip">${esc(h.data_source === 'clickhouse' ? 'ClickHouse live' : 'Local snapshot')}</span>`;
  if (LIVE.state === 'running') {
    const stepTxt = LIVE.step ? ` · ${esc(LIVE.step)}` : '';
    return `<span class="lv on"><i></i>Running ${esc(LIVE.date)}${stepTxt} (${Math.round(LIVE.elapsed)} s)</span>`
      + (LIVE.detail ? `<span class="lvsub" title="${esc(LIVE.detail)}">${esc(LIVE.detail.slice(0, 72))}</span>` : '')
      + `<button id="orCancel" class="sec danger">Cancel</button>`;
  }
  const tsChk = `<label class="ltog" title="${h.timestral_cached ? 'Run local Timestral-209M live instead of cached pack' : 'Timestral weights not cached locally'}"><input id="chkTs" type="checkbox" ${LIVE.runTimestral ? 'checked' : ''} ${h.timestral_cached ? '' : 'disabled'}>Timestral</label>`;
  const llmChk = `<label class="ltog" title="${h.mistral_configured ? 'Run Mistral agents (uncheck for fast deterministic physics)' : 'MISTRAL_API_KEY not set — deterministic physics mode active'}"><input id="chkLlm" type="checkbox" ${LIVE.useLlm && h.mistral_configured ? 'checked' : ''} ${h.mistral_configured ? '' : 'disabled'}>LLM</label>`;
  const ingestBtn = h.clickhouse_write_configured ? `<button id="orIngest" class="sec" title="Trigger incremental scripts/ingest.py live">Sync live</button>` : '';
  let statusTxt = srcChip;
  if (LIVE.state === 'done') statusTxt += ` <span class="lv ok">Live cycle ready (${LIVE.elapsed.toFixed(1)} s)</span>${link ? ` <a href="${link}" target="_blank" rel="noopener">Langfuse</a>` : ''}`;
  else if (LIVE.state === 'cancelled') statusTxt += ` <span class="lv">Cancelled</span>`;
  else if (LIVE.state === 'failed') statusTxt += ` <span class="lv err" title="${esc(LIVE.detail)}">Failed: ${esc((LIVE.detail || '').slice(0, 64))}</span>`;
  if (LIVE.ingestMsg) statusTxt += ` <span class="lvsub">${esc(LIVE.ingestMsg)}</span>`;
  const runNowBtn = h.clickhouse_ok ? `<button id="orRunNow" class="sec" title="Run cycle for current UTC clock">Now</button>` : '';
  return `${statusTxt}${tsChk}${llmChk}<button id="orRun" class="sec">Run live</button>${runNowBtn}${ingestBtn}`;
}
function attachRunStream(runId) {
  if (LIVE.es) { try { LIVE.es.close(); } catch (e) {} LIVE.es = null; }
  const es = new EventSource('/api/runs/' + encodeURIComponent(runId) + '/events');
  LIVE.es = es;
  es.addEventListener('step', (e) => {
    try {
      const ev = JSON.parse(e.data);
      LIVE.step = ev.step || '';
      LIVE.detail = ev.detail || '';
      LIVE.elapsed = Number(ev.elapsed_s || 0);
      updateLiveBox();
    } catch (err) {}
  });
  es.addEventListener('complete', (e) => {
    es.close(); LIVE.es = null;
    try {
      const ev = JSON.parse(e.data), d = ev.data || {};
      LIVE.state = 'done';
      LIVE.step = 'complete';
      LIVE.detail = ev.detail || 'Live cycle complete';
      LIVE.elapsed = Number(ev.elapsed_s || 0);
      LIVE.traceUrl = d.langfuse_url || '';
      if (d.cycle) mergeLiveCycleIntoState(d.cycle);
    } catch (err) { LIVE.state = 'done'; }
    syncDecisionsFromServer();
    S.orKey = null; S.auKey = null; S.key = null;
    updateLiveBox();
  });
  es.addEventListener('cancelled', (e) => {
    es.close(); LIVE.es = null;
    try { const ev = JSON.parse(e.data); LIVE.detail = ev.detail || 'Cancelled'; LIVE.elapsed = Number(ev.elapsed_s || 0); } catch (err) {}
    LIVE.state = 'cancelled'; updateLiveBox();
  });
  es.addEventListener('error', (e) => {
    es.close(); LIVE.es = null;
    let msg = 'SSE connection error';
    try { if (e && e.data) { const ev = JSON.parse(e.data); msg = ev.detail || (ev.data && ev.data.error) || msg; } } catch (err) {}
    if (LIVE.state === 'running') { LIVE.state = 'failed'; LIVE.detail = msg; updateLiveBox(); }
  });
}
async function startLiveRun(target) {
  const h = LIVE.health || {};
  const useLlm = !!(LIVE.useLlm && h.mistral_configured);
  LIVE.state = 'running'; LIVE.date = target; LIVE.step = 'queued'; LIVE.detail = 'Submitting run...'; LIVE.elapsed = 0; LIVE.traceUrl = '';
  updateLiveBox();
  try {
    const r = await fetch('/api/runs', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ target, run_timestral: !!LIVE.runTimestral, use_llm: useLlm, horizon_h: 48 }),
    });
    const j = await r.json();
    if (!r.ok || !j.run_id) { LIVE.state = 'failed'; LIVE.detail = j.error || ('HTTP ' + r.status); updateLiveBox(); return; }
    LIVE.runId = j.run_id;
    attachRunStream(j.run_id);
  } catch (e) {
    LIVE.state = 'failed'; LIVE.detail = String(e.message || e); updateLiveBox();
  }
}
function wireLive() {
  const ts = $('chkTs'); if (ts) ts.onchange = () => { LIVE.runTimestral = ts.checked; };
  const lm = $('chkLlm'); if (lm) lm.onchange = () => { LIVE.useLlm = lm.checked; LIVE._userToggledLlm = true; };
  const b = $('orRun');
  if (b) b.onclick = () => {
    const c = cycleAt(D.adv, tw().cur.i);
    const target = c ? c.as_of_utc.slice(0, 10) : dateAt(tw().cur.i).toISOString().slice(0, 10);
    startLiveRun(target);
  };
  const bn = $('orRunNow'); if (bn) bn.onclick = () => startLiveRun('now');
  const bc = $('orCancel');
  if (bc) bc.onclick = async () => {
    if (!LIVE.runId) return;
    bc.disabled = true; LIVE.detail = 'Cancelling...';
    try { await fetch('/api/runs/' + encodeURIComponent(LIVE.runId) + '/cancel', { method: 'POST' }); } catch (e) {}
  };
  const bi = $('orIngest');
  if (bi) bi.onclick = async () => {
    bi.disabled = true; LIVE.ingestMsg = 'Syncing live sources...'; updateLiveBox();
    try {
      const r = await fetch('/api/ingest/live', { method: 'POST' });
      const j = await r.json();
      LIVE.ingestMsg = r.ok ? 'Ingest started (' + (j.job_id || 'bg') + ')' : (j.error || 'ingest error');
    } catch (e) { LIVE.ingestMsg = String(e.message || e); }
    updateLiveBox();
  };
}

// ------------------------------------------------------------------ orchestrator strip (map view)
function renderOrch(i) {
  const box = $('orch'); if (!box) return;
  const c = cycleAt(D.adv, i), key = [c && c.as_of_utc, c && c.run_id, c && c.origin_kind, LIVE.serverOk, JSON.stringify(S.decisions)].join('|'); if (key === S.orKey) return; S.orKey = key;
  if (!c) { box.innerHTML = `<div class="orh"><b>Orchestrator</b><span>no cycle yet</span></div>${LIVE.serverOk ? `<div class="orl" id="orLive">${liveHtml()}</div>` : ''}`; wireLive(); return; }
  const rv = c.forecast_review || {}, cor = (rv.corrections || []).filter((x) => x.applied !== false), ten = c.tension || {}, reqs = requestsOf(c), pend = pendingOf(c).length, nc = (c.prescription || {}).national_context || {};
  const dw = (d) => new Date(d + 'T12:00:00Z').toLocaleDateString('en-GB', { day: 'numeric', month: 'short', timeZone: 'UTC' });
  const s1 = cor.length ? cor.map((x) => `<em>${dw(x.date)}</em> lowered ${Math.round((1 - x.factor) * 100)}%: peak ${gw(x.day_peak_q50_mw_before)} to <em>${gw(x.day_peak_q50_mw_after)} GW</em>`).join('; ') : 'Timestral demand forecast kept as it is';
  const lv = String(ten.level || '').toLowerCase(), s2 = ten.level ? `<em>${esc(lv.replace(/^./, (x) => x.toUpperCase()))}</em>: demand up to ${gw(ten.peak_demand_q90_mw ?? nc.peak_demand_q90_mw)} GW (${horizonOf(c, cycleAt(D.fc, i))} h), price ${fmt(ten.published_day_ahead_peak_eur_mwh)} €/MWh` : 'not computed';
  const reps = c.plant_reports || [], env = reps.filter((r) => /ENVIRON/i.test(r.mode || '')), s3 = `${reps.length} sites read, <em>${env.length}</em> limited by the environment${env.length ? ': ' + env.slice(0, 4).map((r) => esc(plantName(r.plant_key))).join(', ') + (env.length > 4 ? '…' : '') : ''}`;
  const fsh = flowShift(flowReview(c)), s3b = fsh != null ? `. Saint-Laurent's agent <em>${fsh < 0 ? 'lowered' : 'raised'}</em> the river flow forecast by <em>${Math.abs(fsh).toFixed(1).replace(/\.0$/, '')}%</em>` : '';
  const carried = c.active_derogations_applied || [];
  const tot = reqs.reduce((a, r) => a + (mwOf(r) || 0), 0), s4 = reqs.length ? `Asks ASN for <em>${reqs.length} derogation${reqs.length > 1 ? 's' : ''}</em>: ${reqs.map((r) => esc(plantName(r.plant_key))).join(', ')}, <em>+${fmt(tot)} MW</em> at peak` : (carried.length ? `No new request (${carried.length} approved derogation${carried.length > 1 ? 's' : ''} carried over)` : 'No request: every plant stays within its published plan');
  const done = reqs.filter((r) => S.decisions[r.request_id]), ok = done.filter((r) => S.decisions[r.request_id].status === 'approved').length;
  const provBadge = c.origin_kind === 'live_run' ? '<i class="taglive">LIVE RUN</i>' : '<i class="tagcached">CACHED</i>';
  box.innerHTML = `<div class="orh"><b>What the orchestrator did ${provBadge}</b><span>cycle of ${when(new Date(c.as_of_utc))}</span></div>
    <div class="ost ${cor.length ? 'chg' : 'ok'}"><i>1</i><b>Checked the forecast</b><span>${s1}</span></div>
    <div class="ost ${lv === 'high' ? 'act' : lv === 'medium' ? 'chg' : 'ok'}"><i>2</i><b>Rated grid tension</b><span>${s2}</span></div>
    <div class="ost ${env.length || fsh != null ? 'chg' : 'ok'}"><i>3</i><b>Read the plant agents</b><span>${s3}${s3b}</span></div>
    <div class="ost ${reqs.length ? 'act' : 'ok'}"><i>4</i><b>Decided</b><span>${s4}</span></div>
    ${LIVE.serverOk ? `<div class="orl" id="orLive">${liveHtml()}</div>` : ''}
    <div class="orf"><span>${reqs.length ? (pend ? `<b style="color:var(--risk-warning)">Waiting for you: ${pend} to approve</b>` : `${ok} approved, ${done.length - ok} rejected`) : (carried.length ? `${carried.length} derogation active` : 'Nothing to approve')}</span><button class="${reqs.length && pend ? '' : 'sec'}" id="orOpen">${reqs.length && pend ? 'Review requests' : 'Open the agent log'}</button></div>`;
  $('orOpen').onclick = () => openAudit(true); wireLive();
}

// ------------------------------------------------------------------ charts
const chart = $('chart'), scrubC = $('scrub');
function sizeCanvas(c) { const dpr = Math.min(devicePixelRatio, 2), r = c.getBoundingClientRect(); if (c._w !== r.width || c._h !== r.height) { c._w = r.width; c._h = r.height; c.width = r.width * dpr; c.height = r.height * dpr; } const x = c.getContext('2d'); x.setTransform(dpr, 0, 0, dpr, 0, 0); x.clearRect(0, 0, r.width, r.height); return [x, r.width, r.height]; }
// shared frame: window of 4 days back and 3 days ahead, day grid, shaded future, "now" line
function chartFrame(canvas, i, title, R = 16) {
  const [c, W, H] = sizeCanvas(canvas), L = 42, Tp = 40, B = 18, w = W - L - R, h = H - Tp - B, a = i - 96, b = i + 72, X = (t) => L + (t - a) / (b - a) * w;
  c.font = `500 11.5px ${FONT}`; c.textBaseline = 'middle';
  c.fillStyle = 'rgba(125,180,255,.055)'; c.fillRect(X(i), Tp, X(b) - X(i), h);
  const dayPx = 24 / (b - a) * w;
  for (let t = Math.ceil(a / 24) * 24; t <= b; t += 24) { const x = X(t); c.strokeStyle = T.hair; c.lineWidth = 1; c.beginPath(); c.moveTo(x, Tp); c.lineTo(x, Tp + h); c.stroke(); c.fillStyle = T.t3; c.textAlign = 'left'; if (x > L - 2 && x < L + w - 44 && (dayPx > 80 || (t / 24) % 2 === 0)) c.fillText(dateAt(t).toLocaleDateString('en-GB', dayPx > 80 ? { weekday: 'short', day: 'numeric', month: 'short', timeZone: 'UTC' } : { day: 'numeric', month: 'short', timeZone: 'UTC' }), x + 4, H - 7); }
  c.fillStyle = T.ink; c.font = `600 12px ${FONT}`; c.textAlign = 'left'; c.fillText(title, L, 9);
  return { c, W, H, L, R, Tp, B, w, h, a, b, X };
}
function yAxis(f, lo, hi, unit = '', ticks = 2) {
  const pad = (hi - lo) * 0.1 || 1; lo -= pad; hi += pad; const Y = (v) => f.Tp + (1 - (v - lo) / (hi - lo)) * f.h, c = f.c;
  c.font = `500 11.5px ${FONT}`; c.textAlign = 'right';
  for (let j = 0; j <= ticks; j++) { const v = lo + pad + (hi - lo - 2 * pad) * j / ticks; c.strokeStyle = T.hair; c.beginPath(); c.moveTo(f.L, Y(v)); c.lineTo(f.L + f.w, Y(v)); c.stroke(); c.fillStyle = T.t3; c.fillText(v.toFixed(0) + unit, f.L - 6, Y(v)); }
  return Y;
}
function nowLine(f, i) { const c = f.c; c.strokeStyle = 'rgba(255,255,255,.85)'; c.lineWidth = 1; c.beginPath(); c.moveTo(f.X(i), f.Tp - 4); c.lineTo(f.X(i), f.Tp + f.h + 2); c.stroke(); c.font = `600 10.5px ${FONT}`; c.textAlign = 'left'; c.fillStyle = T.ink; c.fillText('NOW', f.X(i) + 5, f.Tp + 7); }
function legend(f, items) { const c = f.c; c.font = `500 11.5px ${FONT}`; c.textAlign = 'left'; let lx = f.L; for (const [col, txt, dash] of items) { c.strokeStyle = col; c.lineWidth = 2; c.setLineDash(dash || []); c.beginPath(); c.moveTo(lx, 26); c.lineTo(lx + 18, 26); c.stroke(); c.setLineDash([]); c.fillStyle = T.t2; c.fillText(txt, lx + 23, 26); lx += 36 + c.measureText(txt).width; } }
function pathOf(c, X, Y, tt, vv, k = 1) { c.beginPath(); let st = false; for (let j = 0; j < tt.length; j++) { if (vv[j] == null) continue; st ? c.lineTo(X(tt[j]), Y(vv[j] * k)) : c.moveTo(X(tt[j]), Y(vv[j] * k)); st = true; } }
function band(f, Y, ser, k, fill) { const c = f.c; c.fillStyle = fill; c.beginPath(); ser.t_idx.forEach((t, j) => (j ? c.lineTo(f.X(t), Y(ser.q90[j] * k)) : c.moveTo(f.X(t), Y(ser.q90[j] * k)))); for (let j = ser.t_idx.length - 1; j >= 0; j--) c.lineTo(f.X(ser.t_idx[j]), Y(ser.q10[j] * k)); c.closePath(); c.fill(); }
function measured(f, Y, arr, i, k = 1) { const c = f.c, n = arr.length; c.strokeStyle = T.measured; c.lineWidth = 2; c.beginPath(); let st = false; for (let t = Math.max(0, Math.floor(f.a)); t <= Math.min(n - 1, Math.floor(i)); t++) { if (arr[t] == null) continue; st ? c.lineTo(f.X(t), Y(arr[t] * k)) : c.moveTo(f.X(t), Y(arr[t] * k)); st = true; } const vi = lerp(arr, i); if (vi != null) { c.lineTo(f.X(i), Y(vi * k)); c.stroke(); c.fillStyle = '#fff'; c.beginPath(); c.arc(f.X(i), Y(vi * k), 3.5, 0, 7); c.fill(); } else c.stroke(); }
function rangeOf(arr, a, i, k = 1) { let lo = 1e9, hi = -1e9; for (let t = Math.max(0, Math.floor(a)); t <= Math.min(arr.length - 1, Math.ceil(i)); t++) if (arr[t] != null) { lo = Math.min(lo, arr[t] * k); hi = Math.max(hi, arr[t] * k); } return [lo, hi]; }

// What-if curve with the plant's inertia: output moves at the ramp rates of heatwave/physics.py
// (25% of full power per hour down, 6.5% up) and the heat sent to the river follows with a 2 h lag.
// The curve starts on the forecast at "now" and leaves it gradually, so it has no jump.
const RAMP_DOWN = 0.25, RAMP_UP = 0.065, TAU_H = 2.0;
function rampCurve(ser, hs, i, target) {
  const at = (arr, t) => { const tt = ser.t_idx; if (t <= tt[0]) return arr[0]; for (let j = 1; j < tt.length; j++) if (t <= tt[j]) { const f = (t - tt[j - 1]) / (tt[j] - tt[j - 1]); return arr[j - 1] * (1 - f) + arr[j] * f; } return arr[arr.length - 1]; };
  const end = ser.t_idx[ser.t_idx.length - 1], t = [], v = [], dt = 0.25; let p = 1, th = 1, hours = null;
  for (let x = Math.max(i, ser.t_idx[0]); x <= end + 1e-6; x += dt) {
    t.push(x); v.push(at(ser.q50, x) - at(hs.q50, x) * (1 - th));
    const d = target - p; p += Math.sign(d) * Math.min(Math.abs(d), (d < 0 ? RAMP_DOWN : RAMP_UP) * dt); th += (p - th) * (1 - Math.exp(-dt / TAU_H));
    if (hours == null && Math.abs(th - target) < 0.02) hours = Math.max(1, Math.round(x + dt - i));
  }
  return { t, v, hours: hours == null ? Math.round(end - i) + '+' : hours };
}
function drawChart(i) {
  const rp = tw().replay, twin = S.view === 'twin', fcyc = cycleAt(D.fc, i);
  if (!twin) { // France: national demand (prefer Energy-Charts Load matching Timestral target series)
    const useLoad = !!(D.load && D.load.load_mw);
    const f = chartFrame(chart, i, useLoad ? 'National electricity demand (Load), GW' : 'National electricity demand, GW');
    const arr = useLoad ? D.load.load_mw : (D.nat ? D.nat.national.demand_mw : null), ser = fcyc && fcyc.national_demand_mw; if (!arr) return;
    let [lo, hi] = rangeOf(arr, f.a, i, 1e-3); if (ser) for (let j = 0; j < ser.t_idx.length; j++) { lo = Math.min(lo, ser.q10[j] / 1000); hi = Math.max(hi, ser.q90[j] / 1000); }
    const Y = yAxis(f, lo, hi); f.c.save(); f.c.beginPath(); f.c.rect(f.L, f.Tp - 3, f.w, f.h + 6); f.c.clip();
    if (ser) { band(f, Y, ser, 1e-3, 'rgba(125,180,255,.2)'); f.c.strokeStyle = T.forecast; f.c.lineWidth = 1.8; f.c.setLineDash([6, 4]); pathOf(f.c, f.X, Y, ser.t_idx, ser.q50, 1e-3); f.c.stroke(); f.c.setLineDash([]); }
    const ac = cycleAt(D.adv, i), rv = ac && ac.forecast_review && (ac.forecast_review.corrections || []).some((x) => x.applied !== false) && ac.demand_forecast_used && i - ac.t_idx <= 24 ? ac.demand_forecast_used : null;
    if (rv) { f.c.strokeStyle = T.simulated; f.c.lineWidth = 2; pathOf(f.c, f.X, Y, rv.t_idx, rv.q50, 1e-3); f.c.stroke(); }
    measured(f, Y, arr, i, 1e-3); f.c.restore(); nowLine(f, i);
    const hLab = ser ? ` (${ser.t_idx.length} h)` : '';
    const mLab = useLoad ? 'measured Load' : (f.w > 460 ? 'éCO2mix cons-def (+0.9 GW vs Load)' : 'cons-def');
    legend(f, [[T.measured, mLab], [T.forecast, f.w > 430 ? `Timestral${hLab}, 8 in 10 band` : `Timestral${hLab}`, [6, 4]], ...(rv ? [[T.simulated, f.w > 430 ? 'after review' : 'reviewed']] : [])]); return;
  }
  // plant: downstream temperature against the highest temperature the rule allows
  const cw = chart.getBoundingClientRect().width || 500;
  const f = chartFrame(chart, i, cw < 430 ? 'Loire temp, °C' : 'Loire temperature downstream, °C', 16), arr = rp.river_temp_c, sl = fcyc && fcyc.saint_laurent, ser = sl && sl.river_temp_c, hs = sl && sl.heating_c, heat = tw().heating, what = tw().cur.what, c = f.c;
  const limPast = (t) => (arr[t] == null ? null : arr[t] - heat(t, 1) + 1.0), limFut = ser && hs ? ser.q50.map((v, j) => v - hs.q50[j] + 1.0) : null, cfc = what < 0.999 && ser && hs ? rampCurve(ser, hs, i, what) : null, cf = cfc && cfc.v;
  let [lo, hi] = rangeOf(arr, f.a, i);   if (ser) for (let j = 0; j < ser.t_idx.length; j++) { lo = Math.min(lo, ser.q10[j]); hi = Math.max(hi, ser.q90[j]); }
  const Y = yAxis(f, lo, hi, '°'); c.save(); c.beginPath(); c.rect(f.L, f.Tp - 3, f.w, f.h + 6); c.clip();
  if (ser) { band(f, Y, ser, 1, 'rgba(125,180,255,.2)'); c.strokeStyle = T.forecast; c.lineWidth = 1.8; c.setLineDash([6, 4]); pathOf(c, f.X, Y, ser.t_idx, ser.q50); c.stroke(); c.setLineDash([]); }
  if (cf) { c.strokeStyle = T.simulated; c.lineWidth = 2.2; c.setLineDash([2, 4]); c.lineCap = 'round'; pathOf(c, f.X, Y, cfc.t, cf); c.stroke(); c.setLineDash([]); c.lineCap = 'butt'; }
  const acyc = cycleAt(D.adv, i), srep = acyc && (acyc.plant_reports || []).find((r) => /laurent/i.test(r.plant_key || '')), cv = srep && srep.curves, agentDiff = cv && cv.decision && cv.baseline && cv.decision.power_mw.some((v, j) => Math.abs(v - cv.baseline.power_mw[j]) > 5);
  if (agentDiff) { c.strokeStyle = '#7fe0b0'; c.lineWidth = 2.2; c.setLineDash([8, 3, 2, 3]); pathOf(c, f.X, Y, cv.decision.t_idx, cv.decision.downstream_temp_q50_c); c.stroke(); c.setLineDash([]); }
  measured(f, Y, arr, i); c.restore(); nowLine(f, i);
  { const m = 1 - heat(i, what), tight = f.w < 380; c.font = `600 11.5px ${FONT}`; c.textAlign = 'right'; c.fillStyle = m < 0 ? RISK.critical : m < 0.15 ? RISK.warning : T.ink; c.fillText(tight ? (m >= 0 ? `${m.toFixed(2)} °C margin` : `${(-m).toFixed(2)} °C over`) : (m >= 0 ? `now ${m.toFixed(2)} °C below the limit` : `now ${(-m).toFixed(2)} °C over the limit`), f.L + f.w, 9); }
  const wide = f.w > 470 && !cf; legend(f, [[T.measured, 'measured'], [T.forecast, wide ? 'forecast if nothing changes' : cf ? 'if nothing changes' : 'forecast', [6, 4]], ...(cf ? [[T.simulated, `plant to ${Math.round(what * 100)}%, reached in about ${cfc.hours} h`, [2, 4]]] : []), ...(agentDiff ? [['#7fe0b0', 'as the agent recommends', [8, 3, 2, 3]]] : [])]);
}
function drawPrice(i) {
  const n = D.nat, arr = n && n.national.price_eur_mwh, fcyc = cycleAt(D.fc, i), ser = fcyc && fcyc.day_ahead_price_eur_mwh, f = chartFrame($('chart2'), i, 'Day-ahead price, €/MWh'), c = f.c; if (!arr) return;
  let [lo, hi] = rangeOf(arr, f.a, i); if (ser) for (let j = 0; j < ser.t_idx.length; j++) { if (ser.q10[j] != null) lo = Math.min(lo, ser.q10[j]); if (ser.q90[j] != null) hi = Math.max(hi, ser.q90[j]); }
  const Y = yAxis(f, lo, hi); c.save(); c.beginPath(); c.rect(f.L, f.Tp - 3, f.w, f.h + 6); c.clip();
  if (ser) { band(f, Y, ser, 1, 'rgba(125,180,255,.2)'); c.strokeStyle = T.forecast; c.lineWidth = 1.8; c.setLineDash([6, 4]); pathOf(c, f.X, Y, ser.t_idx, ser.q50); c.stroke(); c.setLineDash([]); }
  measured(f, Y, arr, i); c.restore(); nowLine(f, i);
  legend(f, [[T.measured, 'published'], [T.forecast, 'Timestral forecast, 8 in 10 band', [6, 4]]]);
}
function drawFlow(i) {
  if (S.view !== 'twin') return; // France view shows demand only: the price curve follows it closely
  const rp = tw().replay, fcyc = cycleAt(D.fc, i), f = chartFrame($('chart2'), i, 'Loire flow, m³/s', 44), arr = rp.river_flow_m3s, ser = fcyc && fcyc.saint_laurent && fcyc.saint_laurent.river_flow_m3s, c = f.c;
  const fr = flowReview(cycleAt(D.adv, i)), fsh = flowShift(fr), bef = fr && fr.flow_before_review && fr.flow_before_review.t_idx ? fr.flow_before_review : null, tser = bef || ser, corr = fsh != null && tser ? tser.q50.map((v) => v * (1 + fsh / 100)) : null;
  let [lo, hi] = rangeOf(arr, f.a, i); if (tser) for (let j = 0; j < tser.t_idx.length; j++) { lo = Math.min(lo, tser.q10[j], corr ? corr[j] : 1e9); hi = Math.max(hi, tser.q90[j], corr ? corr[j] : -1e9); }
  const Y = yAxis(f, lo, hi); c.save(); c.beginPath(); c.rect(f.L, f.Tp - 3, f.w, f.h + 6); c.clip();
  // rain upstream: bars hanging from the top, solid when it has fallen, outlined when forecast
  const wx = D.wx, PM = 4, bw = Math.max(1.5, f.w / 168 - 0.6), yb = (mm) => Math.min(f.h * 0.5, mm / PM * f.h * 0.5);
  if (wx) { c.fillStyle = 'rgba(96,160,214,.85)'; for (let t = Math.max(0, Math.floor(f.a)); t <= Math.min(wx.precip_mm.length - 1, Math.floor(i)); t++) { const v = wx.precip_mm[t]; if (v > 0.02) c.fillRect(f.X(t) - bw / 2, f.Tp, bw, yb(v)); }
    const wc = cycleAt(wx, i); if (wc) { c.fillStyle = 'rgba(96,160,214,.4)'; wc.precip_fc.t_idx.forEach((t, j) => { const v = wc.precip_fc.mm[j]; if (t > i && v > 0.02) c.fillRect(f.X(t) - bw / 2, f.Tp, bw, yb(v)); }); } }
  if (tser) { band(f, Y, tser, 1, 'rgba(125,180,255,.2)'); c.strokeStyle = T.forecast; c.lineWidth = 1.8; c.setLineDash([6, 4]); pathOf(c, f.X, Y, tser.t_idx, tser.q50); c.stroke(); c.setLineDash([]); }
  if (corr) { c.strokeStyle = T.simulated; c.lineWidth = 2; pathOf(c, f.X, Y, tser.t_idx, corr); c.stroke(); }
  measured(f, Y, arr, i); c.restore(); nowLine(f, i);
  c.font = `500 11px ${FONT}`; c.textAlign = 'left'; c.fillStyle = 'rgba(150,196,236,.9)'; c.fillText('rain', f.L + f.w + 5, f.Tp + 6); c.fillText(PM + ' mm/h', f.L + f.w + 5, f.Tp + f.h * 0.5);
  c.strokeStyle = 'rgba(150,196,236,.35)'; c.setLineDash([2, 3]); c.beginPath(); c.moveTo(f.L, f.Tp + f.h * 0.5); c.lineTo(f.L + f.w, f.Tp + f.h * 0.5); c.stroke(); c.setLineDash([]);
  legend(f, [[T.measured, 'measured'], [T.forecast, corr ? 'Timestral' : 'Timestral forecast', [6, 4]], ...(corr ? [[T.simulated, `after the plant agent's check (${shiftWords(fsh)})`]] : []), ['rgba(96,160,214,.9)', f.w > 380 && !corr ? 'rain upstream (bars, from the top)' : 'rain']]);
}
function drawScrub(i) {
  const [c, W, H] = sizeCanvas(scrubC); const n = tw().replay.t.length, L = 42, R = 16, w = W - L - R, X = (t) => L + t / (n - 1) * w, y = H / 2;
  c.fillStyle = 'rgba(233,238,244,.1)'; c.fillRect(L, y - 2, w, 4); c.fillStyle = 'rgba(233,238,244,.34)'; c.fillRect(L, y - 2, X(i) - L, 4);
  for (let t = 0; t < n; t += 24) { c.fillStyle = T.border; c.fillRect(X(t), y - 5, 1, 10); }
  if (D.adv) for (const cy of D.adv.cycles) {
    const dec = requestsOf(cy).some((r) => S.decisions[r.request_id]) || !!S.decisions[idOf(cy)];
    const x = X(cy.t_idx), rad = RANK[cy.risk_level] >= 1 ? 4.5 : 3;
    c.fillStyle = RISK[cy.risk_level] || RISK.normal; c.beginPath(); c.arc(x, y, rad, 0, 7); c.fill();
    if (cy.origin_kind === 'live_run') { c.strokeStyle = '#7fe0b0'; c.lineWidth = 1.5; c.beginPath(); c.arc(x, y, rad + 2.5, 0, 7); c.stroke(); }
    if (dec) { c.strokeStyle = T.ink; c.lineWidth = 1.5; c.beginPath(); c.moveTo(x - 3, y - 9); c.lineTo(x - 0.5, y - 6.5); c.lineTo(x + 4, y - 12); c.stroke(); }
  }
  c.fillStyle = '#fff'; c.beginPath(); c.arc(X(i), y, 6, 0, 7); c.fill();
  scrubC._g = { L, w, n };
}
let drag = false;
const scrubTo = (ev) => { const g = scrubC._g, r = scrubC.getBoundingClientRect(); tw().cur.i = Math.max(0, Math.min(g.n - 1, (ev.clientX - r.left - g.L) / g.w * (g.n - 1))); S.key = null; S.lastCycle = 'scrub'; };
scrubC.addEventListener('pointerdown', (e) => { drag = true; scrubTo(e); scrubC.setPointerCapture(e.pointerId); });
scrubC.addEventListener('pointermove', (e) => { if (drag) scrubTo(e); });
scrubC.addEventListener('pointerup', () => { drag = false; });

// ------------------------------------------------------------------ legend, wiring, loop
function renderLegend() {
  const m = S.metric, grad = m === 'balance' ? `linear-gradient(90deg, ${mixc(C_LAND, C_DEF, 1)}, ${mixc(C_LAND, C_LAND, 0)}, ${mixc(C_LAND, C_SUR, 1)})` : `linear-gradient(90deg, ${mixc(C_LAND, C_LAND, 0)}, ${mixc(C_LAND, C_SEQ, 1)})`;
  $('mapLegend').innerHTML = `<b>${m === 'balance' ? 'Regional balance: production minus demand' : m === 'demand' ? 'Regional demand' : 'Regional nuclear output'}</b>
    <div class="steps" style="background:${grad}"></div><div class="ends"><span>${m === 'balance' ? 'uses 6 GW more' : '0'}</span><span>${m === 'balance' ? 'produces 6 GW more' : '9 GW'}</span></div>
    <div class="ln"><span class="ring"></span>Plant: white arc is the available share</div>
    ${m === 'balance' ? '<div class="ln"><span class="arc"></span>Net transfer, simulated from the balance</div>' : ''}<div class="ln hidden" id="regGap">Regional data ends on 5 July: regions are grey after that.</div>`;
}
for (const b of document.querySelectorAll('#metricSeg button')) b.onclick = () => { S.metric = b.dataset.m; for (const o of document.querySelectorAll('#metricSeg button')) o.classList.toggle('on', o === b); renderLegend(); };
$('crumbFrance').onclick = () => setView('map'); $('crumbPlant').onclick = () => setView('twin');
$('bAudit').onclick = () => openAudit($('audit').classList.contains('hidden')); $('auClose').onclick = () => openAudit(false);
addEventListener('keydown', (e) => {
  if (e.key === 'R' && e.shiftKey) {
    S.choice = {};
    if (DATA) { S.decisions = {}; save(); }
    else if (Object.keys(S.decisions).length && confirm('Revoke all server-recorded operator decisions?')) {
      const ids = Object.keys(S.decisions);
      Promise.all(ids.map((id) => fetch('/api/decisions/' + encodeURIComponent(id) + '/revoke', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ operator: 'duty officer', note: 'Shift+R reset' }) }))).then(() => syncDecisionsFromServer());
    }
    S.key = null; S.auKey = null; S.orKey = null;
  }
  if (e.key === 'Escape' && S.view === 'twin') setView('map');
});

let last = performance.now(), time = 0;
function frame(now) {
  requestAnimationFrame(frame);
  const t = tw(); if (!t || !t.replay) return;
  const dt = Math.min(0.1, (now - last) / 1000); last = now; time += dt; const i = t.cur.i;
  const curCyc = cycleAt(D.adv, i), isLiveCur = !!(curCyc && curCyc.origin_kind === 'live_run');
  const rb = $('ribbon');
  rb.classList.toggle('whatif', t.cur.what < 0.999);
  rb.classList.toggle('live', t.cur.what >= 0.999 && isLiveCur);
  rb.textContent = t.cur.what < 0.999 ? 'WHAT IF' : (isLiveCur ? 'LIVE RUN' : 'REPLAY');
  renderKPIs(i); renderStatus(i); { const g = $('regGap'), r0 = D.nat && Object.values(D.nat.regions)[0]; if (g && r0) g.classList.toggle('hidden', r0.demand_mw[Math.min(r0.demand_mw.length - 1, Math.floor(i))] != null); } if (S.view === 'map') { drawMap(i); renderFleet(false); } else renderSite(i);
  renderAudit(i); if (S.view === 'map') renderOrch(i); drawChart(i); drawFlow(i); drawScrub(i);
}
(async function start() {
  while (!tw() || !tw().replay) await new Promise((r) => setTimeout(r, 60));
  await Promise.all([loadAll(), checkServerHealth()]); renderLegend();
  const q = new URLSearchParams(location.search);
  setView(q.get('view') === 'twin' ? 'twin' : 'map'); layout();
  if (q.has('metric')) { S.metric = q.get('metric'); renderLegend(); }
  if (q.has('audit')) openAudit(true);
  if (q.has('copilot')) { openCopilot(true); if (q.get('copilot').length > 1) ask(q.get('copilot')); }
  $('loading').classList.add('done');
  requestAnimationFrame(frame);
  if (!DATA) setInterval(() => { if (LIVE.state !== 'running') loadAll(); }, 10000); // keep live cycles & HITL state fresh
  window.__dash = { D, S, LIVE, setView, selectPlant, startLiveRun, syncDecisionsFromServer };
})();

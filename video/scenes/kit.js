// Motion kit for the Heatwave video scenes.
// Every scene is a pure function of time: render(t) sets each property from t alone,
// so the renderer can jump to any frame. Times can be keyed to the voice-over with W('word').
(function () {
  const NS = 'http://www.w3.org/2000/svg';
  const clamp = (v, a = 0, b = 1) => Math.min(b, Math.max(a, v));
  const lerp = (a, b, p) => a + (b - a) * p;
  const E = {
    lin: p => p,
    out: p => 1 - Math.pow(1 - p, 3),                       // fades, small moves
    expo: p => (p >= 1 ? 1 : 1 - Math.pow(2, -10 * p)),       // entrances that land firmly
    io: p => (p < .5 ? 4 * p * p * p : 1 - Math.pow(-2 * p + 2, 3) / 2), // strokes, camera
  };
  // progress of a window [a, a+d], eased
  const P = (t, a, d, e = E.out) => e(clamp((t - a) / d));

  const scene = document.body.dataset.scene;
  const words = ((window.TIMING || {})[scene]) || [];
  const norm = s => s.toLowerCase().replace(/[^a-z0-9à-ÿ]/g, '');
  // time (s, scene-relative) at which the nth occurrence of `word` is spoken
  function W(word, n = 1) {
    const w = norm(word);
    for (const [x, t] of words) if (norm(x) === w && --n === 0) return t;
    throw new Error(`scene ${scene}: word "${word}" not in its voice-over line`);
  }

  function S(tag, attrs = {}, parent) {
    const e = document.createElementNS(NS, tag);
    for (const k in attrs) {
      if (k === 'text') e.textContent = attrs.text;
      else if (attrs[k] != null) e.setAttribute(k, attrs[k]);
    }
    (parent || K.root).appendChild(e);
    return e;
  }
  // a stroke that draws itself: draw(e, p) with p 0..1
  function drawable(e) { e.setAttribute('pathLength', 1); e.style.strokeDasharray = '1 1'; e.style.strokeDashoffset = 1; return e; }
  const draw = (e, p) => { e.style.strokeDashoffset = 1 - p; };
  const op = (e, p) => { e.style.opacity = p; };
  // fade + rise, for text and cards
  const rise = (e, p, dy = 16) => { e.style.opacity = p; e.style.transform = `translateY(${(1 - p) * dy}px)`; };
  // text revealed character by character
  const type = (e, str, p) => { e.textContent = str.slice(0, Math.round(str.length * clamp(p))); };
  const fmt = (v, d = 0) => v.toLocaleString('en-US', { minimumFractionDigits: d, maximumFractionDigits: d });
  // point at fraction p along a path element
  const along = (path, p) => path.getPointAtLength(clamp(p) * path.getTotalLength());
  // smooth path through points (Catmull-Rom → cubic Bézier)
  function smooth(pts) {
    let d = `M${pts[0][0]},${pts[0][1]}`;
    for (let i = 0; i < pts.length - 1; i++) {
      const p0 = pts[i - 1] || pts[i], p1 = pts[i], p2 = pts[i + 1], p3 = pts[i + 2] || p2;
      d += ` C${p1[0] + (p2[0] - p0[0]) / 6},${p1[1] + (p2[1] - p0[1]) / 6} ${p2[0] - (p3[0] - p1[0]) / 6},${p2[1] - (p3[1] - p1[1]) / 6} ${p2[0]},${p2[1]}`;
    }
    return d;
  }
  // band between an upper and a lower line (both left→right)
  const band = (up, lo) => `M${up.map(p => p.join(',')).join(' L')} L${lo.slice().reverse().map(p => p.join(',')).join(' L')} Z`;
  // deterministic wiggle for schematic series
  const wig = (x, seed) => Math.sin(x * .021 + seed) * .55 + Math.sin(x * .053 + seed * 2.3) * .3 + Math.sin(x * .11 + seed * 4.1) * .15;
  const mix = (a, b, p) => a.map((v, i) => [lerp(v[0], b[i][0], p), lerp(v[1], b[i][1], p)]);

  // drawing-style dimension: line with two arrowheads and a label; returns {g, line, label}
  function dim(x1, y1, x2, y2, label, o = {}) {
    const g = S('g', { class: 'dim' }, o.parent);
    const line = drawable(S('line', { x1, y1, x2, y2 }, g));
    const ang = Math.atan2(y2 - y1, x2 - x1), a = 14, w = 5;
    const head = (x, y, th) => S('path', { d: `M${x},${y} L${x - a * Math.cos(th) + w * Math.sin(th)},${y - a * Math.sin(th) - w * Math.cos(th)} L${x - a * Math.cos(th) - w * Math.sin(th)},${y - a * Math.sin(th) + w * Math.cos(th)} Z`, class: 'head' }, g);
    const h1 = head(x2, y2, ang), h2 = head(x1, y1, ang + Math.PI);
    const lab = S('text', { x: o.lx ?? (x1 + x2) / 2, y: o.ly ?? (y1 + y2) / 2 - 14, 'text-anchor': o.anchor || 'middle', class: o.cls || 'dimlab', text: label }, g);
    return { g, set(p) { draw(line, P(p, 0, .6, E.io)); op(h1, P(p, .45, .2)); op(h2, P(p, .45, .2)); op(lab, P(p, .6, .4)); } };
  }

  const K = { NS, clamp, lerp, E, P, W, S, drawable, draw, op, rise, type, fmt, along, smooth, band, wig, mix, dim, root: null };
  window.K = K;
  K.run = render => { window.seek = t => render(Math.max(0, t)); render(0); };
})();

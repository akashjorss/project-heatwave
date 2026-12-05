// Saint-Laurent B thermal twin: site view.
// Geometry: OpenStreetMap footprints + IGN orthophoto + public specs (twin/data/specs.json).
// Data: twin/data/replay.json (measured river temperature and flow, EDF notices, weather model).
import * as THREE from 'three';
import { OrbitControls } from 'three/addons/OrbitControls.js';
import { Sky } from 'three/addons/Sky.js';
import { mergeGeometries } from 'three/addons/BufferGeometryUtils.js';

const $ = (id) => document.getElementById(id);
const DATA = window.__TWIN_DATA__ || null; // set by the single-file build
async function getJSON(name, url) {
  if (DATA && DATA[name]) return DATA[name];
  const r = await fetch(url);
  if (!r.ok) return null;
  return r.json();
}
const TEX = (name, url) => (DATA && DATA[name]) || url;

// ------------------------------------------------------------------ helpers
const V2 = (p) => new THREE.Vector2(p[0], p[1]);
const P3 = (x, y, h = 0) => new THREE.Vector3(x, h, -y); // site (x east, y north) to three
function hash(n) { const s = Math.sin(n * 127.1 + 311.7) * 43758.5453; return s - Math.floor(s); }
function col(hex) { return new THREE.Color(hex); }

function extrude(ring, h, y0 = 0) {
  const g = new THREE.ExtrudeGeometry(new THREE.Shape(ring.map(V2)), { depth: h, bevelEnabled: false });
  g.rotateX(-Math.PI / 2);
  if (y0) g.translate(0, y0, 0);
  return g;
}
function paint(g, wall, roof) {
  g = g.index ? g.toNonIndexed() : g;
  g.computeVertexNormals();
  const n = g.attributes.normal, c = new Float32Array(n.count * 3);
  for (let i = 0; i < n.count; i++) {
    const k = n.getY(i) > 0.6 ? roof : wall, y = g.attributes.position.getY(i), ao = n.getY(i) > 0.6 ? 1 : 0.62 + 0.38 * Math.min(1, Math.max(0, y) / 16);
    const j = 0.97 + 0.06 * hash(Math.round(g.attributes.position.getX(i) * 0.37) + Math.round(g.attributes.position.getZ(i) * 0.53) * 7);
    c[i * 3] = k.r * ao * j; c[i * 3 + 1] = k.g * ao * j; c[i * 3 + 2] = k.b * ao * j;
  }
  g.setAttribute('color', new THREE.BufferAttribute(c, 3));
  if (!g.attributes.uv) g.setAttribute('uv', new THREE.BufferAttribute(new Float32Array(n.count * 2), 2));
  return g;
}
function boxAt(cx, cy, len, wid, h, ang, y0, wall, roof) {
  const g = new THREE.BoxGeometry(len, h, wid);
  g.translate(0, h / 2 + y0, 0);
  g.rotateY(ang);
  g.translate(cx, 0, -cy);
  return paint(g, wall, roof);
}
function cylAt(cx, cy, r, h, y0, wall, roof, seg = 40, rTop = null) {
  const g = new THREE.CylinderGeometry(rTop ?? r, r, h, seg);
  g.translate(cx, h / 2 + y0, -cy);
  return paint(g, wall, roof);
}
function canvasTex(w, h, draw) {
  const c = document.createElement('canvas'); c.width = w; c.height = h;
  draw(c.getContext('2d'), w, h);
  const t = new THREE.CanvasTexture(c); t.colorSpace = THREE.SRGBColorSpace; return t;
}

// ------------------------------------------------------------------ scene
const renderer = new THREE.WebGLRenderer({ canvas: $('gl'), antialias: true, preserveDrawingBuffer: true });
renderer.setPixelRatio(Math.min(window.devicePixelRatio, 1.5));
renderer.toneMapping = THREE.ACESFilmicToneMapping;
renderer.toneMappingExposure = 0.5;
renderer.outputColorSpace = THREE.SRGBColorSpace;
renderer.shadowMap.enabled = true;
renderer.shadowMap.type = THREE.PCFSoftShadowMap;
renderer.shadowMap.autoUpdate = false; // refreshed every few frames in the loop: the sun moves slowly

const scene = new THREE.Scene();
scene.fog = new THREE.Fog(0xc3d1de, 2700, 6800);
const camera = new THREE.PerspectiveCamera(36, 1, 5, 60000);
camera.position.set(-1520, 720, -960);
const controls = new OrbitControls(camera, renderer.domElement);
controls.target.set(-40, 0, 150);
controls.enableDamping = true;
controls.maxPolarAngle = Math.PI * 0.485;
controls.minDistance = 120; controls.maxDistance = 4200;
controls.autoRotate = false;
renderer.domElement.addEventListener('pointerdown', () => { controls.autoRotate = false; });

const sky = new Sky(); sky.scale.setScalar(45000); scene.add(sky);
const SU = sky.material.uniforms;
SU.turbidity.value = 2.6; SU.rayleigh.value = 1.15; SU.mieCoefficient.value = 0.004; SU.mieDirectionalG.value = 0.8;
const sun = new THREE.DirectionalLight(0xfff3df, 3.2);
sun.castShadow = true;
sun.shadow.mapSize.set(4096, 4096);
Object.assign(sun.shadow.camera, { left: -1100, right: 1100, top: 1100, bottom: -1100, near: 100, far: 9000 });
sun.shadow.bias = -0.0005; sun.shadow.normalBias = 1.2;
scene.add(sun, sun.target);
const hemi = new THREE.HemisphereLight(0xcfe2ff, 0x6b6a55, 1.25);
scene.add(hemi);

const M = {
  std: new THREE.MeshStandardMaterial({ vertexColors: true, roughness: 0.88, metalness: 0.02 }),
  metal: new THREE.MeshStandardMaterial({ vertexColors: true, roughness: 0.55, metalness: 0.25 }),
};

// ------------------------------------------------------------------ build
let site, replay, model, specs;
const anchors = [];   // 3D labels
const steam = [];     // plume emitters
let waterMats = [];
const uni = {
  uTime: { value: 0 }, uMode: { value: 0 }, uTup: { value: 24 }, uDT: { value: 0.2 }, uS0: { value: 0 },
  uSide: { value: 1 }, uT0: { value: 20 }, uT1: { value: 34 }, uD1: { value: 1.5 }, uField: { value: null },
  uFrame: { value: new THREE.Vector4() }, uSun: { value: new THREE.Vector3(0, 1, 0) },
  uSky: { value: new THREE.Color(0xa9c4e0) }, uDay: { value: 1 },
};

function buildGround() {
  const [x0, y0, x1, y1] = site.frame;
  const tex = new THREE.TextureLoader().load(TEX('ground', '../assets/ground.jpg'));
  tex.colorSpace = THREE.SRGBColorSpace; tex.anisotropy = renderer.capabilities.getMaxAnisotropy();
  const fade = canvasTex(512, 512, (c, w, h) => {
    c.fillStyle = '#000'; c.fillRect(0, 0, w, h);
    const m = 46; c.filter = 'blur(22px)'; c.fillStyle = '#fff'; c.fillRect(m, m, w - 2 * m, h - 2 * m);
  });
  fade.colorSpace = THREE.NoColorSpace;
  const g = new THREE.PlaneGeometry(x1 - x0, y1 - y0); g.rotateX(-Math.PI / 2);
  const mesh = new THREE.Mesh(g, new THREE.MeshStandardMaterial({ map: tex, alphaMap: fade, transparent: true, roughness: 1 }));
  mesh.position.set((x0 + x1) / 2, 0, -(y0 + y1) / 2); mesh.receiveShadow = true; scene.add(mesh);
  const far = new THREE.Mesh(new THREE.CircleGeometry(30000, 48).rotateX(-Math.PI / 2), new THREE.MeshStandardMaterial({ color: 0x55633f, roughness: 1 }));
  far.position.y = -0.8; far.receiveShadow = true; scene.add(far);
}

function buildHouses() {
  const gs = [];
  const wall = col(0xd9d0be);
  for (const b of site.buildings) {
    if (b.cls !== 'house') continue;
    const roof = new THREE.Color(b.col[0] / 255, b.col[1] / 255, b.col[2] / 255).convertSRGBToLinear();
    gs.push(paint(extrude(b.ring, b.h), wall, roof));
  }
  if (!gs.length) return;
  const m = new THREE.Mesh(mergeGeometries(gs), M.std); m.castShadow = m.receiveShadow = true; scene.add(m);
}

const AUX_WALL = [0xc9cbcb, 0xb9bdc0, 0xd3d1ca, 0xb0b8bf, 0xc4bdac, 0xd6d6d2];
const AUX_ROOF = [0x8f9295, 0xa9acae, 0x808488, 0xbfc2c3, 0x74859a, 0x9c998f];
function buildAux() {
  const gs = [];
  for (const b of site.buildings) {
    if (!b.in_plant) continue;
    const k = Math.floor(hash(b.id) * AUX_WALL.length), k2 = Math.floor(hash(b.id + 9) * AUX_ROOF.length);
    if (b.cls === 'aux') {
      gs.push(paint(extrude(b.ring, b.h), col(AUX_WALL[k]), col(AUX_ROOF[k2])));
      if (b.area > 700) { // roof plant and a parapet step make big roofs read as real buildings
        const n = 1 + Math.floor(hash(b.id + 3) * 3);
        for (let i = 0; i < n; i++) {
          const ox = (hash(b.id + i * 7) - 0.5) * b.W * 0.45, oy = (hash(b.id + i * 13) - 0.5) * b.W * 0.45;
          gs.push(boxAt(b.c[0] + ox, b.c[1] + oy, 6 + hash(b.id + i) * 9, 4 + hash(b.id + i * 5) * 6, 2.5 + hash(b.id + i * 3) * 2.5, 0, b.h, col(0xbfc3c6), col(0x8f9498)));
        }
      }
    } else if (b.cls === 'tank') {
      gs.push(cylAt(b.c[0], b.c[1], b.r, b.h, 0, col(0xe6e7e4), col(0xcfd2d2), 28));
      gs.push(cylAt(b.c[0], b.c[1], b.r, b.r * 0.18, b.h, col(0xd8dad8), col(0xd8dad8), 28, 0.4));
    }
  }
  const m = new THREE.Mesh(mergeGeometries(gs), M.std); m.castShadow = m.receiveShadow = true; scene.add(m);
}

// One 900 MW unit: reactor building (cylinder and dome) at the wide end of the OSM footprint,
// turbine hall along the long axis. Sizes are typical CP-series values, not surveyed.
function buildUnit(b, tag) {
  const pts = b.ring;
  let mx = 0, my = 0; for (const p of pts) { mx += p[0]; my += p[1]; } mx /= pts.length; my /= pts.length;
  let sxx = 0, sxy = 0, syy = 0;
  for (const p of pts) { const dx = p[0] - mx, dy = p[1] - my; sxx += dx * dx; sxy += dx * dy; syy += dy * dy; }
  const th = 0.5 * Math.atan2(2 * sxy, sxx - syy);
  let ux = Math.cos(th), uy = Math.sin(th);
  const proj = pts.map((p) => [(p[0] - mx) * ux + (p[1] - my) * uy, -(p[0] - mx) * uy + (p[1] - my) * ux]);
  let umin = Math.min(...proj.map((q) => q[0])), umax = Math.max(...proj.map((q) => q[0]));
  const span = (lo, hi) => { const v = proj.filter((q) => q[0] >= lo && q[0] <= hi).map((q) => q[1]); return [Math.min(...v), Math.max(...v)]; };
  const L = umax - umin;
  let a = span(umin, umin + 0.35 * L), z = span(umax - 0.35 * L, umax);
  if (z[1] - z[0] > a[1] - a[0]) { ux = -ux; uy = -uy; for (const q of proj) { q[0] = -q[0]; q[1] = -q[1]; } [umin, umax] = [-umax, -umin]; a = span(umin, umin + 0.35 * L); z = span(umax - 0.35 * L, umax); }
  // now u = umin is the reactor (wide) end
  const at = (fu, v) => { const u = umin + fu * L; return [mx + u * ux - v * uy, my + u * uy + v * ux]; };
  const ang = Math.atan2(uy, ux); // BoxGeometry length runs along +x, rotateY by ang maps it to the axis
  const vWide = (a[0] + a[1]) / 2, vHall = (z[0] + z[1]) / 2, wHall = Math.min(48, (z[1] - z[0]) * 0.92);
  const gs = [], gm = [];
  const conc = col(0xcdc6b4), concRoof = col(0xb5b0a2);
  gs.push(paint(extrude(pts, 9), col(0xc9c0a8), col(0xaeb0ae)));                                   // podium
  // turbine hall: concrete base, silver band, blue upper cladding
  let c = at(0.72, vHall); const hl = 0.54 * L;
  gs.push(boxAt(c[0], c[1], hl, wHall, 12, ang, 0, col(0xcdbf9f), col(0xcdbf9f)));
  gm.push(boxAt(c[0], c[1], hl * 0.995, wHall * 0.99, 10, ang, 12, col(0xb4bec8), col(0xb4bec8)));
  gm.push(boxAt(c[0], c[1], hl, wHall * 1.01, 14, ang, 22, col(0x3f6c9c), col(0xcfd4d8)));
  for (let i = 0; i < 6; i++) { const q = at(0.50 + i * 0.085, vHall); gm.push(boxAt(q[0], q[1], 5, 5, 1.8, ang, 36, col(0xc9cdd0), col(0xaab0b5))); }
  // reactor building
  const rc = at(0.24, vWide), R = 20.5, HC = 45;
  gs.push(cylAt(rc[0], rc[1], R, HC, 0, conc, concRoof, 56));
  const dome = new THREE.SphereGeometry(R * 1.0, 48, 14, 0, Math.PI * 2, 0, Math.PI / 2);
  dome.scale(1, 0.46, 1); dome.translate(rc[0], HC, -rc[1]);
  gs.push(paint(dome, col(0x8f6248), col(0x9a6c50)));
  // fuel building, electrical building, nuclear auxiliary building, stack
  c = at(0.07, vWide); gs.push(boxAt(c[0], c[1], 0.13 * L, 44, 34, ang, 0, col(0xd3ccba), col(0xa9a79e)));
  c = at(0.40, vWide); gs.push(boxAt(c[0], c[1], 0.11 * L, Math.min(70, (a[1] - a[0]) * 0.8), 26, ang, 0, col(0xd8d3c4), col(0xa3a39c)));
  const sideV = tag === 'B1' ? a[1] - 14 : a[0] + 14;
  c = at(0.22, sideV); gs.push(boxAt(c[0], c[1], 0.2 * L, 22, 24, ang, 0, col(0xcfc9b9), col(0x9d9c95)));
  c = at(0.33, vWide + (tag === 'B1' ? -27 : 27)); gs.push(cylAt(c[0], c[1], 1.7, 60, 0, col(0xdadbd8), col(0xdadbd8), 14, 1.3));
  const m1 = new THREE.Mesh(mergeGeometries(gs), M.std), m2 = new THREE.Mesh(mergeGeometries(gm), M.metal);
  for (const m of [m1, m2]) { m.castShadow = m.receiveShadow = true; scene.add(m); }
  anchors.push({ id: tag, pos: P3(rc[0], rc[1], HC + 24), html: () => `${tag} <small>${fmtMW(cur.avail[tag])}</small>`, hot: () => cur.avail[tag] < 900 });
  return { reactor: rc, hallEnd: at(0.99, vHall) };
}

function towerTex() {
  const t = canvasTex(1024, 512, (c, w, h) => {
    const g = c.createLinearGradient(0, 0, 0, h);
    g.addColorStop(0, '#a9a9a4'); g.addColorStop(0.12, '#bdbcb6'); g.addColorStop(0.75, '#c4c3bc'); g.addColorStop(1, '#a5a49d');
    c.fillStyle = g; c.fillRect(0, 0, w, h);
    for (let i = 0; i < 128; i++) { c.fillStyle = `rgba(60,60,58,${0.10 + hash(i) * 0.10})`; c.fillRect(i * 8, 0, 1.5, h); }
    for (let i = 0; i < 260; i++) { // rain streaks from the rim
      const x = hash(i * 3.1) * w, len = 40 + hash(i * 1.7) * 220;
      c.fillStyle = `rgba(70,68,62,${0.04 + hash(i * 9.3) * 0.08})`; c.fillRect(x, 0, 2 + hash(i) * 5, len);
    }
    for (let j = 0; j < 14; j++) { c.fillStyle = 'rgba(80,80,78,0.07)'; c.fillRect(0, (j / 14) * h, w, 1); }
  });
  t.wrapS = THREE.RepeatWrapping; t.repeat.set(3, 1); t.anisotropy = 8; return t;
}
function buildTower(b, idx, tex) {
  const R = b.r, H = (specs.tower_height_m || 120), g = new THREE.Group();
  const rb = R * 0.66, yb = 15; // shell base
  const prof = [];
  for (let i = 0; i <= 40; i++) {
    const t = i / 40, y = yb + t * (H - yb);
    const waist = 0.72, a = (t - waist) / (t < waist ? waist : 1 - waist);
    const r = rb * (0.815 + (t < waist ? 0.185 * a * a : 0.055 * a * a));
    prof.push(new THREE.Vector2(r, y));
  }
  const shell = new THREE.Mesh(new THREE.LatheGeometry(prof, 96), new THREE.MeshStandardMaterial({ map: tex, roughness: 0.95, side: THREE.FrontSide }));
  const inner = new THREE.Mesh(new THREE.LatheGeometry(prof, 64), new THREE.MeshStandardMaterial({ color: 0x4a4b4a, roughness: 1, side: THREE.BackSide }));
  // wide low skirt: dark open air inlet under a sloped rust-brown roof
  const skirtRoof = new THREE.Mesh(new THREE.LatheGeometry([new THREE.Vector2(R, 8.5), new THREE.Vector2(R * 0.86, 11.5), new THREE.Vector2(rb, yb + 1)], 96),
    new THREE.MeshStandardMaterial({ color: 0x80695a, roughness: 0.95, side: THREE.DoubleSide }));
  const skirtWall = new THREE.Mesh(new THREE.CylinderGeometry(R, R, 8.5, 96, 1, true), new THREE.MeshStandardMaterial({
    map: canvasTex(2048, 64, (c, w, h) => { c.fillStyle = '#1d1f21'; c.fillRect(0, 0, w, h); c.fillStyle = '#8c8a84'; for (let i = 0; i < 128; i++) c.fillRect(i * 16, 0, 4, h); c.fillRect(0, 0, w, 7); }),
    roughness: 1 }));
  skirtWall.position.y = 4.25;
  const lid = new THREE.Mesh(new THREE.CircleGeometry(prof[40].x * 1.25, 48).rotateX(-Math.PI / 2), new THREE.MeshBasicMaterial({ color: 0xf2f4f5, map: puffTex, transparent: true, opacity: 0.0, depthWrite: false }));
  lid.position.y = H - 3;
  g.add(shell, inner, skirtRoof, skirtWall, lid);
  g.position.copy(P3(b.c[0], b.c[1], 0));
  g.traverse((o) => { if (o.isMesh && o !== lid) { o.castShadow = true; o.receiveShadow = true; } });
  scene.add(g);
  const unit = idx === 0 ? 'B2' : 'B1';
  steam.push(makePlume(P3(b.c[0], b.c[1], H - 4), prof[40].x * 0.8, unit, lid));
  anchors.push({ id: 'T' + idx, pos: P3(b.c[0], b.c[1], H + 16), html: () => `Cooling tower <small>${H} m</small>` });
}

function buildUngg(b, i) {
  const gs = [];
  const h = i === 0 ? 62 : 54;
  gs.push(paint(extrude(b.ring, h * 0.62), col(0x5c6875), col(0x7f8891)));
  const s = 0.82, ring2 = b.ring.map((p) => [b.c[0] + (p[0] - b.c[0]) * s, b.c[1] + (p[1] - b.c[1]) * s]);
  gs.push(paint(extrude(ring2, h * 0.3, h * 0.62), col(0xc9cdd0), col(0xe6e8e8)));
  gs.push(paint(extrude(ring2.map((p) => [b.c[0] + (p[0] - b.c[0]) * 1.1, b.c[1] + (p[1] - b.c[1]) * 1.1]), h * 0.08, h * 0.92), col(0x4d5864), col(0xdfe2e3)));
  const m = new THREE.Mesh(mergeGeometries(gs), M.metal); m.castShadow = m.receiveShadow = true; scene.add(m);
  if (i === 0) anchors.push({ id: 'A', pos: P3(b.c[0], b.c[1], h + 18), html: () => 'A1 and A2 <small>old reactors, being dismantled</small>' });
}

// ------------------------------------------------------------------ steam
const puffTex = canvasTex(128, 128, (c, w, h) => {
  const g = c.createRadialGradient(w / 2, h / 2, 2, w / 2, h / 2, w / 2);
  g.addColorStop(0, 'rgba(255,255,255,0.95)'); g.addColorStop(0.45, 'rgba(255,255,255,0.55)'); g.addColorStop(1, 'rgba(255,255,255,0)');
  c.fillStyle = g; c.fillRect(0, 0, w, h);
});
function makePlume(origin, radius, unit, lid) {
  const N = 84, sprites = [];
  for (let i = 0; i < N; i++) {
    const s = new THREE.Sprite(new THREE.SpriteMaterial({ map: puffTex, transparent: true, depthWrite: false, opacity: 0, color: 0xffffff }));
    s.userData = { ph: i / N, ox: (hash(i * 3.3) - 0.5) * 2, oz: (hash(i * 5.1) - 0.5) * 2, sp: 0.75 + hash(i * 7.7) * 0.5 };
    scene.add(s); sprites.push(s);
  }
  return { origin, radius, unit, sprites, lid };
}
function updatePlumes(time, wind, day) {
  for (const p of steam) {
    const load = Math.max(0, Math.min(1, (cur.avail[p.unit] ?? 0) / 915)) * cur.what;
    p.lid.material.opacity = 0.9 * load;
    for (const s of p.sprites) {
      const u = s.userData, t = (u.ph + time * 0.028 * u.sp) % 1;
      const rise = t * 560, spread = p.radius * (0.7 + t * 2.6);
      s.position.set(p.origin.x + u.ox * p.radius * 0.6 + wind.x * rise * 0.55 * t + u.ox * spread * 0.25,
        p.origin.y + rise * (1 - 0.25 * t), p.origin.z + u.oz * p.radius * 0.6 + wind.z * rise * 0.55 * t + u.oz * spread * 0.25);
      const sc = spread * 1.9; s.scale.set(sc, sc * 0.9, 1);
      s.material.opacity = load * 0.95 * Math.min(1, t * 14) * Math.pow(1 - t, 1.15);
      const b = (0.36 + 0.64 * day) * (0.86 + 0.14 * (1 - t)); s.material.color.setRGB(b, b, b * 1.02);
    }
  }
}

// ------------------------------------------------------------------ water
const WATER_VS = `varying vec3 vW; void main(){ vec4 w = modelMatrix * vec4(position,1.0); vW = w.xyz; gl_Position = projectionMatrix * viewMatrix * w; }`;
const WATER_FS = `
precision highp float;
uniform float uTime, uMode, uTup, uDT, uS0, uSide, uT0, uT1, uD1, uDay, uRiver;
uniform sampler2D uField; uniform vec4 uFrame; uniform vec3 uSun, uSky;
varying vec3 vW;
float h21(vec2 p){ p = fract(p*vec2(123.34,456.21)); p += dot(p,p+45.32); return fract(p.x*p.y); }
float vn(vec2 p){ vec2 i=floor(p), f=fract(p); f=f*f*(3.0-2.0*f);
  return mix(mix(h21(i),h21(i+vec2(1,0)),f.x), mix(h21(i+vec2(0,1)),h21(i+vec2(1,1)),f.x), f.y); }
float fbm(vec2 p){ return 0.55*vn(p)+0.3*vn(p*2.1+3.1)+0.15*vn(p*4.3+7.7); }
vec3 ramp(float t){ t = clamp(t,0.0,1.0);
  vec3 c0=vec3(0.10,0.25,0.70), c1=vec3(0.10,0.70,0.85), c2=vec3(0.98,0.90,0.30), c3=vec3(0.97,0.50,0.12), c4=vec3(0.78,0.08,0.10);
  if(t<0.25) return mix(c0,c1,t/0.25); if(t<0.5) return mix(c1,c2,(t-0.25)/0.25);
  if(t<0.75) return mix(c2,c3,(t-0.5)/0.25); return mix(c3,c4,(t-0.75)/0.25); }
void main(){
  vec2 sp = vec2(vW.x, -vW.z);
  vec2 uv = (sp - uFrame.xy) / (uFrame.zw - uFrame.xy);
  vec2 f = texture2D(uField, uv).rg;
  float ds = f.r - uS0, dd = f.g * uSide;
  float m = 1.0 - exp(-max(ds,0.0)/1400.0);
  float wdt = 28.0 + 0.11*max(ds,0.0);
  float core = exp(-pow((dd - 95.0 + 0.02*max(ds,0.0))/wdt, 2.0));
  float wob = 0.75 + 0.5*fbm(sp*0.012 + vec2(uTime*0.05, 0.0));
  float excess = uRiver * uDT * smoothstep(-20.0, 90.0, ds) * (m + (1.0-m)*5.0*core*wob);
  float T = uTup + excess;
  // ripples and reflection
  vec2 q = sp*0.035 + vec2(uTime*0.06, uTime*0.045);
  float e = 0.6;
  float hx = fbm(q+vec2(e,0.0)) - fbm(q-vec2(e,0.0)), hz = fbm(q+vec2(0.0,e)) - fbm(q-vec2(0.0,e));
  vec3 n = normalize(vec3(-hx*0.22, 1.0, -hz*0.22));
  vec3 v = normalize(cameraPosition - vW);
  float fr = pow(1.0 - max(dot(n,v),0.0), 3.0);
  vec3 deep = uRiver > 0.5 ? vec3(0.105,0.135,0.115) : vec3(0.06,0.17,0.15);
  float streak = 0.82 + 0.36*fbm(vec2((f.r - uTime*7.0)*0.016, f.g*0.07));
  vec3 base = mix(deep*streak*(0.3+0.7*uDay), uSky, 0.10 + 0.55*fr);
  float sp1 = pow(max(dot(reflect(-normalize(uSun), n), v), 0.0), 260.0);
  base += vec3(1.0,0.95,0.85) * sp1 * 0.9 * uDay;
  vec3 colr = base;
  if(uMode > 0.5 && uRiver > 0.5){
    float shape = uRiver * smoothstep(-20.0, 90.0, ds) * clamp(0.62*m + (1.0-m)*1.25*core*wob + 0.38, 0.0, 1.0);
    vec3 th = uMode < 1.5 ? ramp((T - uT0)/(uT1 - uT0)) : mix(vec3(0.10,0.24,0.46), ramp(0.12 + 0.88*clamp(uDT/1.0, 0.0, 1.0)), shape);
    colr = mix(base, th * (0.55 + 0.45*uDay) + sp1*0.4, 0.86);
  }
  gl_FragColor = vec4(colr, 1.0);
  #include <tonemapping_fragment>
  #include <colorspace_fragment>
}`;
function buildWater() {
  const [x0, y0, x1, y1] = site.frame;
  // main channel centre line, upstream (north east) to downstream
  const cl = site.centerlines;
  let main = cl[0].slice();
  const tail = cl.slice(1).filter((c) => Math.hypot(c[0][0] - main[main.length - 1][0], c[0][1] - main[main.length - 1][1]) < 5).sort((a, b) => b.length - a.length)[0];
  if (tail) main = main.concat(tail.slice(1));
  const cum = [0]; for (let i = 1; i < main.length; i++) cum.push(cum[i - 1] + Math.hypot(main[i][0] - main[i - 1][0], main[i][1] - main[i - 1][1]));
  const near = (x, y) => {
    let best = 1e18, s = 0, d = 0;
    for (let i = 0; i < main.length - 1; i++) {
      const ax = main[i][0], ay = main[i][1], bx = main[i + 1][0], by = main[i + 1][1], vx = bx - ax, vy = by - ay;
      const L2 = vx * vx + vy * vy; let t = ((x - ax) * vx + (y - ay) * vy) / L2; t = Math.max(0, Math.min(1, t));
      const px = ax + t * vx, py = ay + t * vy, dist = Math.hypot(x - px, y - py);
      if (dist < best) { best = dist; s = cum[i] + t * Math.sqrt(L2); d = Math.sign(vx * (y - ay) - vy * (x - ax)) * dist; }
    }
    return [s, d];
  };
  const N = 256, data = new Float32Array(N * N * 4);
  for (let j = 0; j < N; j++) for (let i = 0; i < N; i++) {
    const r = near(x0 + (i + 0.5) / N * (x1 - x0), y0 + (j + 0.5) / N * (y1 - y0));
    data[(j * N + i) * 4] = r[0]; data[(j * N + i) * 4 + 1] = r[1]; data[(j * N + i) * 4 + 3] = 1;
  }
  const ft = new THREE.DataTexture(data, N, N, THREE.RGBAFormat, THREE.FloatType);
  const lin = renderer.extensions.has('OES_texture_float_linear');
  ft.minFilter = ft.magFilter = lin ? THREE.LinearFilter : THREE.NearestFilter; ft.needsUpdate = true;
  uni.uField.value = ft; uni.uFrame.value.set(x0, y0, x1, y1);
  const out = site.outfall || [-335, -250];
  uni.uS0.value = near(out[0], out[1])[0]; uni.uSide.value = Math.sign(near(0, 0)[1]) || 1;
  const mk = (river) => new THREE.ShaderMaterial({ vertexShader: WATER_VS, fragmentShader: WATER_FS, uniforms: { ...uni, uRiver: { value: river } } });
  const mr = mk(1), ml = mk(0); waterMats = [mr, ml];
  for (const w of site.water) {
    const sh = new THREE.Shape(w.outer.map(V2));
    for (const h of w.holes) sh.holes.push(new THREE.Path(h.map(V2)));
    const g = new THREE.ShapeGeometry(sh); g.rotateX(-Math.PI / 2);
    const m = new THREE.Mesh(g, w.kind === 'river' ? mr : ml); m.position.y = w.kind === 'river' ? 0.5 : 0.35; scene.add(m);
  }
  // weirs: a low concrete sill with white water below it
  for (const w of site.weirs) {
    for (let i = 0; i < w.length - 1; i++) {
      const a = w[i], b = w[i + 1], len = Math.hypot(b[0] - a[0], b[1] - a[1]); if (len < 3) continue;
      const ang = Math.atan2(b[1] - a[1], b[0] - a[0]);
      const sill = new THREE.Mesh(boxAt((a[0] + b[0]) / 2, (a[1] + b[1]) / 2, len, 5, 2.2, ang, 0, col(0xc9c7c0), col(0xd5d3cc)), M.std);
      sill.castShadow = true; scene.add(sill);
      const foam = new THREE.Mesh(new THREE.PlaneGeometry(len, 16).rotateX(-Math.PI / 2), new THREE.MeshBasicMaterial({ color: 0xf4f7f8, transparent: true, opacity: 0.55 }));
      const nx = -Math.sin(ang), ny = Math.cos(ang), sgn = (nx * -1 + ny * -1) > 0 ? 1 : -1; // downstream is to the south west
      foam.rotation.y = ang; foam.position.copy(P3((a[0] + b[0]) / 2 + nx * 9 * sgn, (a[1] + b[1]) / 2 + ny * 9 * sgn, 0.7)); scene.add(foam);
    }
  }
  const o3 = P3(out[0], out[1], 14);
  anchors.push({ id: 'out', pos: o3, html: () => 'Outfall <small>position illustrative</small>' });
  const longest = site.weirs.slice().sort((a, b) => b.length - a.length)[0];
  if (longest) anchors.push({ id: 'weir', pos: P3(longest[0][0], longest[0][1] + 60, 16), html: () => 'Weir' });
}

// ------------------------------------------------------------------ power lines and trees
const pulseLines = []; let pulsePts = null;
function buildPower() {
  const seg = [], wire = [];
  const pylon = (x, y, dx, dy, H) => {
    const b = 5.5, t = 0.9, c = [[-1, -1], [1, -1], [1, 1], [-1, 1]];
    for (let i = 0; i < 4; i++) {
      const p = c[i], q = c[(i + 1) % 4];
      seg.push(P3(x + p[0] * b, y + p[1] * b, 0), P3(x + p[0] * t, y + p[1] * t, H));
      for (const f of [0.3, 0.55, 0.78]) { const r1 = b + (t - b) * f; seg.push(P3(x + p[0] * r1, y + p[1] * r1, H * f), P3(x + q[0] * r1, y + q[1] * r1, H * f)); }
      seg.push(P3(x + p[0] * b, y + p[1] * b, 0), P3(x + q[0] * (b + (t - b) * 0.3), y + q[1] * (b + (t - b) * 0.3), H * 0.3));
    }
    const nx = -dy, ny = dx;
    for (const [f, w] of [[0.72, 15], [0.86, 11], [1.0, 7]]) seg.push(P3(x - nx * w, y - ny * w, H * f), P3(x + nx * w, y + ny * w, H * f));
  };
  for (const l of site.power_lines) {
    if (l.kind !== 'line' || l.len < 260) continue;
    const H = 44, pts = l.pts;
    { const a = pts[0], b = pts[pts.length - 1], out = Math.hypot(a[0], a[1]) <= Math.hypot(b[0], b[1]) ? pts : pts.slice().reverse(); const cum = [0]; for (let k = 1; k < out.length; k++) cum.push(cum[k - 1] + Math.hypot(out[k][0] - out[k - 1][0], out[k][1] - out[k - 1][1])); pulseLines.push({ pts: out, cum, len: cum[cum.length - 1], H: H * 0.86 }); }
    for (let i = 0; i < pts.length; i++) {
      const a = pts[Math.max(0, i - 1)], b = pts[Math.min(pts.length - 1, i + 1)];
      const d = Math.hypot(b[0] - a[0], b[1] - a[1]) || 1, dx = (b[0] - a[0]) / d, dy = (b[1] - a[1]) / d;
      if (i > 0 && i < pts.length - 1 || pts.length === 2) pylon(pts[i][0], pts[i][1], dx, dy, H);
      if (i < pts.length - 1) {
        const p = pts[i], q = pts[i + 1], dd = Math.hypot(q[0] - p[0], q[1] - p[1]), ex = (q[0] - p[0]) / dd, ey = (q[1] - p[1]) / dd;
        for (const [f, w] of [[0.72, 15], [0.72, -15], [0.86, 11], [0.86, -11], [1.0, 7], [1.0, -7]]) {
          let prev = null;
          for (let k = 0; k <= 10; k++) {
            const t = k / 10, sag = 4 * t * (1 - t) * Math.min(9, dd * 0.03);
            const v = P3(p[0] + ex * dd * t - ey * w, p[1] + ey * dd * t + ex * w, H * f - 1 - sag);
            if (prev) wire.push(prev, v); prev = v;
          }
        }
      }
    }
  }
  if (seg.length) scene.add(new THREE.LineSegments(new THREE.BufferGeometry().setFromPoints(seg), new THREE.LineBasicMaterial({ color: 0x4f5760 })));
  if (wire.length) scene.add(new THREE.LineSegments(new THREE.BufferGeometry().setFromPoints(wire), new THREE.LineBasicMaterial({ color: 0x2b3036, transparent: true, opacity: 0.7 })));
  if (false && pulseLines.length) {
    const N = 90, g = new THREE.BufferGeometry(); g.setAttribute('position', new THREE.BufferAttribute(new Float32Array(N * 3), 3));
    pulsePts = new THREE.Points(g, new THREE.PointsMaterial({ color: 0xffd98a, size: 5, sizeAttenuation: false, transparent: true, opacity: 0.95, depthWrite: false }));
    pulsePts.userData.p = Array.from({ length: N }, (_, k) => ({ l: k % pulseLines.length, t: hash(k * 3.7) })); pulsePts.frustumCulled = false; scene.add(pulsePts);
  }
}
function updatePulses(dt) {
  if (!pulsePts) return; const load = Math.max(0, (cur.avail.B1 + cur.avail.B2) / 1830) * cur.what, pos = pulsePts.geometry.attributes.position;
  pulsePts.material.opacity = 0.25 + 0.7 * Math.min(1, load);
  pulsePts.userData.p.forEach((q, k) => {
    const L = pulseLines[q.l]; q.t += dt * (60 + 140 * load) / L.len; if (q.t > 1) q.t -= 1;
    const d = q.t * L.len; let j = 1; while (j < L.cum.length - 1 && L.cum[j] < d) j++;
    const a = L.pts[j - 1], b = L.pts[j], f = (d - L.cum[j - 1]) / Math.max(1e-6, L.cum[j] - L.cum[j - 1]);
    pos.setXYZ(k, a[0] + (b[0] - a[0]) * f, L.H, -(a[1] + (b[1] - a[1]) * f));
  });
  pos.needsUpdate = true;
}
let nightLights = null;
function buildNightLights() {
  const pts = [], cols = [], warm = col(0xffd7a0), red = col(0xff4a3a);
  for (const b of site.buildings) {
    if (!b.in_plant) continue;
    if (b.cls === 'cooling_tower') { const H = (specs.tower_height_m || 120); for (let k = 0; k < 8; k++) { const an = k / 8 * Math.PI * 2; pts.push(P3(b.c[0] + Math.cos(an) * b.r * 0.57, b.c[1] + Math.sin(an) * b.r * 0.57, H + 1)); cols.push(red.r, red.g, red.b); } continue; }
    const n = b.area > 3000 ? 6 : b.area > 600 ? 3 : 1;
    for (let k = 0; k < n; k++) { const q = b.ring[Math.floor(hash(b.id + k * 11) * b.ring.length)]; pts.push(P3(q[0], q[1], Math.min(b.h || 12, 14) * (0.5 + 0.5 * hash(b.id + k)))); cols.push(warm.r, warm.g, warm.b); }
  }
  for (const r of site.roads) for (let k = 0; k < r.pts.length; k += 3) { pts.push(P3(r.pts[k][0], r.pts[k][1], 9)); cols.push(warm.r, warm.g, warm.b); }
  const g = new THREE.BufferGeometry().setFromPoints(pts); g.setAttribute('color', new THREE.Float32BufferAttribute(cols, 3));
  nightLights = new THREE.Points(g, new THREE.PointsMaterial({ size: 3.2, sizeAttenuation: false, vertexColors: true, transparent: true, opacity: 0, depthWrite: false, fog: false }));
  scene.add(nightLights);
}
function buildTrees() {
  const T = site.trees || []; if (!T.length) return;
  const g = new THREE.IcosahedronGeometry(1, 1);
  const p = g.attributes.position; for (let i = 0; i < p.count; i++) { const k = 0.85 + 0.3 * hash(i * 2.3); p.setXYZ(i, p.getX(i) * k, p.getY(i) * k, p.getZ(i) * k); }
  g.computeVertexNormals();
  const im = new THREE.InstancedMesh(g, new THREE.MeshStandardMaterial({ roughness: 1 }), T.length);
  const o = new THREE.Object3D(), c = new THREE.Color();
  T.forEach((t, i) => {
    const s = t[2] * (0.5 + 0.34 * hash(i * 1.9)); o.position.copy(P3(t[0], t[1], s * 1.0)); o.scale.set(s * (0.9 + 0.4 * hash(i * 2.7)), s * (1.1 + 0.7 * hash(i * 4.1)), s * (0.9 + 0.4 * hash(i * 6.3))); o.rotation.y = hash(i) * 6; o.updateMatrix();
    im.setMatrixAt(i, o.matrix); const v = 0.92 + hash(i * 7) * 0.22; c.setRGB(Math.min(1, t[3] / 255 * v), Math.min(1, t[4] / 255 * v), Math.min(1, t[5] / 255 * v), THREE.SRGBColorSpace); im.setColorAt(i, c);
  });
  im.castShadow = false; im.receiveShadow = true; scene.add(im);
}

// ------------------------------------------------------------------ replay state
const cur = { i: 0, T: 0, Q: 0, A: 0, dT: 0, avail: { B1: 915, B2: 915 }, what: 1, playing: true, speed: 4, mode: 'natural', sunFollow: true, view: 'map' };
const fmtMW = (v) => (v == null ? '--' : `${Math.round(v)} MW`);
const lerp = (arr, x) => { const i = Math.max(0, Math.min(arr.length - 1.001, x)), a = Math.floor(i), b = Math.min(arr.length - 1, a + 1), f = i - a; return arr[a] == null ? arr[b] : arr[b] == null ? arr[a] : arr[a] * (1 - f) + arr[b] * f; };
function heating(i, what) {
  // simple heat balance scaled to EDF's reported 2025 peak; see data/model.json
  const P = (lerp(replay.unit_avail_mw.B1, i) + lerp(replay.unit_avail_mw.B2, i)) / 1830 * what;
  return model.k * P / Math.max(5, lerp(replay.river_flow_m3s, i));
}
function sunDir(date) {
  const rad = Math.PI / 180, lat = site.origin.lat * rad;
  const doy = (Date.UTC(date.getUTCFullYear(), date.getUTCMonth(), date.getUTCDate()) - Date.UTC(date.getUTCFullYear(), 0, 0)) / 864e5;
  const decl = 23.44 * rad * Math.sin(2 * Math.PI * (284 + doy) / 365);
  const ha = ((date.getUTCHours() + date.getUTCMinutes() / 60 + site.origin.lon / 15) - 12) * 15 * rad;
  const e = -Math.cos(decl) * Math.sin(ha), n = Math.cos(lat) * Math.sin(decl) - Math.sin(lat) * Math.cos(decl) * Math.cos(ha);
  const u = Math.sin(lat) * Math.sin(decl) + Math.cos(lat) * Math.cos(decl) * Math.cos(ha);
  return new THREE.Vector3(e, u, -n);
}
const T0 = () => Date.parse(replay.t[0]);
const dateAt = (i) => new Date(T0() + i * 3600e3);
const fmtDate = (d) => d.toLocaleString('en-GB', { timeZone: 'Europe/Paris', weekday: 'short', day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' });

function applyState() {
  const i = cur.i, d = dateAt(i);
  cur.T = lerp(replay.river_temp_c, i); cur.Q = lerp(replay.river_flow_m3s, i); cur.A = lerp(replay.air_temp_c, i);
  cur.avail.B1 = lerp(replay.unit_avail_mw.B1, i); cur.avail.B2 = lerp(replay.unit_avail_mw.B2, i);
  cur.dT = heating(i, cur.what);
  $('clock').textContent = fmtDate(d);
  $('vT').textContent = cur.T.toFixed(1); $('vQ').textContent = cur.Q.toFixed(0); $('vA').textContent = cur.A.toFixed(1);
  for (const u of ['B1', 'B2']) { $('v' + u).textContent = fmtMW(cur.avail[u] * cur.what); $('b' + u).style.width = (cur.avail[u] * cur.what / 915 * 100) + '%'; }
  $('vD').textContent = cur.dT.toFixed(2);
  const gf = $('gFill'); gf.style.width = Math.min(100, cur.dT / 1.5 * 100) + '%'; gf.style.background = cur.dT >= 1 ? '#f2584c' : cur.dT >= 0.85 ? '#ee8a3a' : cur.dT >= 0.7 ? '#e6b84a' : '#8fa3b8';
  const mg = $('vMargin'); if (mg) { const m = 1 - cur.dT; mg.textContent = m >= 0 ? `${m.toFixed(2)} °C of margin` : `${(-m).toFixed(2)} °C over the limit`; mg.className = m < 0 ? 'over' : m < 0.15 ? 'near' : ''; }
  uni.uDT.value = cur.dT; uni.uTup.value = cur.T - cur.dT;
  // sun, sky, fog
  const sd = cur.sunFollow ? sunDir(d) : new THREE.Vector3(-0.45, 0.62, 0.64).normalize();
  const el = sd.y, day = THREE.MathUtils.smoothstep(el, -0.08, 0.22);
  // night is a clear moonlit dusk, never black: the plant must stay readable at every hour
  const moon = new THREE.Vector3(0.42, 0.72, 0.55).normalize();
  const vis = sd.clone(); if (vis.y < 0.07) { vis.y = 0.07; vis.normalize(); }
  const ldir = moon.clone().lerp(vis, day).normalize();
  SU.sunPosition.value.copy(sd.y < 0.015 ? new THREE.Vector3(sd.x, 0.015, sd.z).normalize() : sd);
  sun.position.copy(ldir).multiplyScalar(4000); sun.target.position.set(0, 0, 0);
  const warm = (1 - THREE.MathUtils.smoothstep(el, 0.05, 0.4)) * day;
  sun.color.setRGB(0.62 + 0.38 * day, 0.72 + 0.23 * day - 0.25 * warm, 1.0 - 0.13 * day - 0.4 * warm); sun.intensity = 1.9 + 1.55 * day;
  hemi.intensity = 0.95 + 0.37 * day; hemi.color.setRGB(0.5 + 0.31 * day, 0.62 + 0.26 * day, 0.95 + 0.05 * day);
  renderer.toneMappingExposure = 0.46 + 0.18 * day;
  const fogc = new THREE.Color().setRGB(0.16 + 0.50 * day + 0.16 * warm, 0.22 + 0.55 * day, 0.34 + 0.56 * day - 0.12 * warm);
  scene.fog.color.copy(fogc); uni.uSky.value.setRGB(0.30 * day + 0.10, 0.42 * day + 0.14, 0.62 * day + 0.24).lerp(fogc, 0.25); uni.uDay.value = 0.55 + 0.45 * day; uni.uSun.value.copy(ldir);
  if (nightLights) nightLights.material.opacity = 0.95 * (1 - day);
  cur.day = day;
}

// ------------------------------------------------------------------ labels, chart, UI
function drawLabels() {
  const host = $('labels'), w = host.clientWidth, h = host.clientHeight, v = new THREE.Vector3(), placed = [];
  for (const a of anchors) {
    if (!a.el) { a.el = document.createElement('div'); a.el.className = 'tag'; host.appendChild(a.el); }
    v.copy(a.pos).project(camera);
    let vis = cur.labels !== false && v.z < 1 && Math.abs(v.x) < 1 && Math.abs(v.y) < 1;
    if (vis) {
      const html = a.html(); if (a.last !== html) { a.el.innerHTML = html; a.last = html; a.w = 0; }
      a.el.style.display = ''; if (!a.w) a.w = a.el.offsetWidth || 120;
      const x = (v.x * 0.5 + 0.5) * w; let y = (-v.y * 0.5 + 0.5) * h - 8, ok = false;
      for (let k = 0; k < 4 && !ok; k++) { ok = !placed.some((q) => Math.abs(q.x - x) < (q.w + a.w) / 2 + 6 && Math.abs(q.y - y) < 26); if (!ok) y -= 28; }
      vis = ok; if (ok) { placed.push({ x, y, w: a.w }); a.el.style.left = x + 'px'; a.el.style.top = y + 'px'; a.el.classList.toggle('hot', !!(a.hot && a.hot())); }
    }
    a.el.style.display = vis ? '' : 'none';
  }
}
const chart = $('chart'); let cw = 0, chh = 0;
function drawChart() {
  const dpr = Math.min(devicePixelRatio, 2), r = chart.getBoundingClientRect();
  if (cw !== r.width || chh !== r.height) { cw = r.width; chh = r.height; chart.width = cw * dpr; chart.height = chh * dpr; }
  const c = chart.getContext('2d'); c.setTransform(dpr, 0, 0, dpr, 0, 0); c.clearRect(0, 0, cw, chh);
  const n = replay.t.length, L = 34, R = 40, Tp = 16, B = 18, W = cw - L - R, H = chh - Tp - B;
  const X = (i) => L + i / (n - 1) * W, tmin = 20, tmax = 34, Y = (t) => Tp + (1 - (t - tmin) / (tmax - tmin)) * H, YD = (d) => Tp + (1 - d / 1.5) * H;
  c.font = '10px -apple-system, sans-serif'; c.textBaseline = 'middle';
  for (let i = 0; i < n; i += 24) { // days (data starts at 00 UTC)
    c.fillStyle = (i / 24) % 2 ? 'rgba(255,255,255,0.035)' : 'rgba(255,255,255,0)'; c.fillRect(X(i), Tp, X(Math.min(n - 1, i + 24)) - X(i), H);
    const d = dateAt(i); if ((i / 24) % 2 === 0) { c.fillStyle = 'rgba(255,255,255,0.55)'; c.textAlign = 'left'; c.fillText(d.toLocaleDateString('en-GB', { day: 'numeric', month: 'short', timeZone: 'UTC' }), X(i) + 3, chh - 8); }
  }
  c.textAlign = 'right';
  for (const t of [22, 26, 30, 34]) { c.strokeStyle = 'rgba(255,255,255,0.08)'; c.beginPath(); c.moveTo(L, Y(t)); c.lineTo(L + W, Y(t)); c.stroke(); c.fillStyle = 'rgba(255,255,255,0.55)'; c.fillText(t + '°', L - 5, Y(t)); }
  // heating (right axis) with its limit
  c.strokeStyle = 'rgba(255,90,79,0.8)'; c.setLineDash([5, 4]); c.beginPath(); c.moveTo(L, YD(1)); c.lineTo(L + W, YD(1)); c.stroke(); c.setLineDash([]);
  c.textAlign = 'left'; c.fillStyle = 'rgba(255,120,110,0.95)'; c.fillText('limit 1.0', L + W + 4, YD(1));
  c.fillStyle = 'rgba(255,190,90,0.9)'; c.fillText('0.5', L + W + 4, YD(0.5)); c.fillText('0 °C', L + W + 4, YD(0));
  c.strokeStyle = 'rgba(255,190,90,0.95)'; c.lineWidth = 1.4; c.beginPath();
  for (let i = 0; i < n; i++) { const y = YD(Math.min(1.5, heating(i, 1))); i ? c.lineTo(X(i), y) : c.moveTo(X(i), y); } c.stroke();
  if (cur.what < 0.999) { c.strokeStyle = 'rgba(255,255,255,0.8)'; c.setLineDash([2, 3]); c.beginPath(); for (let i = 0; i < n; i++) { const y = YD(Math.min(1.5, heating(i, cur.what))); i ? c.lineTo(X(i), y) : c.moveTo(X(i), y); } c.stroke(); c.setLineDash([]); }
  // forecast band if the team's forecast is present
  const fc = replay.forecast;
  if (fc && fc.q10) { c.fillStyle = 'rgba(120,180,255,0.22)'; c.beginPath(); fc.t_idx.forEach((ti, k) => (k ? c.lineTo(X(ti), Y(fc.q90[k])) : c.moveTo(X(ti), Y(fc.q90[k])))); for (let k = fc.t_idx.length - 1; k >= 0; k--) c.lineTo(X(fc.t_idx[k]), Y(fc.q10[k])); c.closePath(); c.fill(); }
  // measured river temperature
  c.lineWidth = 1.8; c.strokeStyle = '#ff7b54'; c.beginPath();
  for (let i = 0; i < n; i++) { const y = Y(replay.river_temp_c[i]); i ? c.lineTo(X(i), y) : c.moveTo(X(i), y); } c.stroke();
  // notices
  for (const nt of replay.notices || []) {
    if (nt.status === 'Annulée' || nt.available_mw == null || nt.available_mw > 850) continue;
    const a = (Date.parse(nt.start) - T0()) / 3600e3, b = (Date.parse(nt.end) - T0()) / 3600e3; if (b < 0 || a > n - 1) continue;
    c.fillStyle = nt.unit === 'B1' ? 'rgba(110,190,255,0.85)' : 'rgba(190,150,255,0.85)';
    c.fillRect(X(Math.max(0, a)), Tp + (nt.unit === 'B1' ? 0 : 4), Math.max(2, X(Math.min(n - 1, b)) - X(Math.max(0, a))), 3);
  }
  c.fillStyle = 'rgba(255,255,255,0.8)'; c.textAlign = 'left'; c.textBaseline = 'top';
  c.fillStyle = '#ff7b54'; c.fillText('Loire temperature (measured)', L + 4, 2);
  c.fillStyle = 'rgba(255,190,90,0.95)'; c.fillText('heating by the plant (simulated)', L + 170, 2);
  c.fillStyle = 'rgba(110,190,255,0.95)'; c.fillText('B1 / B2 reduced power (EDF notices)', L + 362, 2);
  // cursor
  const x = X(cur.i); c.strokeStyle = '#fff'; c.lineWidth = 1; c.beginPath(); c.moveTo(x, Tp - 2); c.lineTo(x, Tp + H + 2); c.stroke();
  c.fillStyle = '#fff'; c.beginPath(); c.arc(x, Y(cur.T), 3.5, 0, 7); c.fill();
  chart._geom = { L, W, n };
}
function scrub(ev) { const g = chart._geom, r = chart.getBoundingClientRect(); cur.i = Math.max(0, Math.min(g.n - 1, (ev.clientX - r.left - g.L) / g.W * (g.n - 1))); }
function bindUI() {
  $('play').onclick = () => { cur.playing = !cur.playing; $('play').textContent = cur.playing ? 'Pause' : 'Play'; };
  $('speed').onchange = (e) => { cur.speed = +e.target.value; };
  $('what').oninput = (e) => { cur.what = +e.target.value / 100; $('vW').textContent = e.target.value + '% of its available power'; };
  for (const b of document.querySelectorAll('#views button[data-v]')) b.onclick = () => setMode(b.dataset.v);
  addEventListener('keydown', (e) => { if (e.code === 'Space' && !/INPUT|TEXTAREA/.test((e.target && e.target.tagName) || '')) { e.preventDefault(); $('play').click(); } });
}
function setMode(v) {
  cur.mode = v; uni.uMode.value = v === 'natural' ? 0 : v === 'temp' ? 1 : 2;
  for (const b of document.querySelectorAll('#views button[data-v]')) b.classList.toggle('on', b.dataset.v === v);
  const lg = $('legend'); lg.classList.toggle('hidden', v === 'natural');
  if (v === 'natural') return;
  $('legTitle').textContent = v === 'temp' ? 'Loire temperature, measured at Muides, plume simulated' : 'Share of the 1.0 °C heating limit used (simulated)';
  $('leg0').textContent = v === 'temp' ? '20 °C' : '0%'; $('leg1').textContent = v === 'temp' ? '34 °C' : 'limit reached';
  const c = $('legBar').getContext('2d'), stops = v === 'temp' ? ['#1a40b3', '#1ab3d9', '#fae64d', '#f7801f', '#c7141a'] : ['#1a40b3', '#1ab3d9', '#fae64d', '#f7801f', '#c7141a'];
  const g = c.createLinearGradient(0, 0, 220, 0); stops.forEach((s, i) => g.addColorStop(i / (stops.length - 1), s)); c.fillStyle = g; c.fillRect(0, 0, 220, 12);
}

// ------------------------------------------------------------------ main
function resize() {
  const el = renderer.domElement, w = el.clientWidth || innerWidth, h = el.clientHeight || innerHeight;
  renderer.setPixelRatio(Math.max(1, Math.min(window.devicePixelRatio, 1.5, Math.sqrt(2.1e6 / (w * h))))); // full-screen on a Retina display: cap the pixel count
  renderer.setSize(w, h, false); camera.aspect = w / h;
  // keep the plant centred in the free area between the floating panels
  const cs = getComputedStyle(document.documentElement), n = (k) => parseFloat(cs.getPropertyValue(k)) || 0;
  camera.setViewOffset(w, h, (n('--right') - n('--left')) / 2, (n('--bottom') - n('--top')) / 2, w, h);
  camera.updateProjectionMatrix();
}
addEventListener('resize', resize);

async function main() {
  [site, replay, model, specs] = await Promise.all([
    getJSON('site', '../assets/site.json'), getJSON('replay', '../data/replay.json'),
    getJSON('model', '../data/model.json'), getJSON('specs', '../data/specs.json')]);
  const sp = {}; for (const s of specs || []) if (typeof s.value === 'number') sp[s.key] = s.value; specs = sp;
  model = model || { k: 20, note: 'placeholder' };
  buildGround(); buildHouses(); buildAux();
  const tex = towerTex();
  site.buildings.filter((b) => b.cls === 'cooling_tower').forEach((b, i) => buildTower(b, i, tex));
  site.buildings.filter((b) => b.cls === 'turbine_hall').forEach((b) => buildUnit(b, b.name.includes('B1') ? 'B1' : 'B2'));
  site.buildings.filter((b) => b.cls === 'ungg').forEach(buildUngg);
  buildWater(); buildPower(); buildTrees(); buildNightLights();
  bindUI(); resize();
  const q = new URLSearchParams(location.search);
  if (q.has('i')) { cur.i = +q.get('i'); cur.playing = false; $('play').textContent = 'Play'; }
  if (q.has('mode')) setMode(q.get('mode'));
  if (q.has('still')) controls.autoRotate = false;
  if (q.has('cam')) { const v = q.get('cam').split(',').map(Number); camera.position.set(v[0], v[1], v[2]); if (v.length > 5) controls.target.set(v[3], v[4], v[5]); }
  const clock = new THREE.Clock(); let time = 0, frameNo = 0;
  const wind = new THREE.Vector3(0.75, 0, -0.35);
  renderer.setAnimationLoop(() => {
    const dt = Math.min(0.1, clock.getDelta()); time += dt;
    if (cur.playing) { cur.i += dt * cur.speed; if (cur.i > replay.t.length - 1) cur.i = 0; }
    applyState(); uni.uTime.value = time;
    if (cur.view !== 'twin') return;
    updatePlumes(time, wind, cur.day); updatePulses(dt); controls.update();
    if ((frameNo++ % 6) === 0) renderer.shadowMap.needsUpdate = true;
    renderer.render(scene, camera); drawLabels();
  });
  window.__twin = { cur, scene, camera, controls, site, replay, model, anchors, setMode, heating, onView: (v) => { if (v === 'twin') resize(); } };
}
main().catch((e) => { $('loading').textContent = 'Failed to load: ' + e.message; console.error(e); });

"""The page of atlas_view3d (kept as a string so it travels inside the packaged app). Three.js from jsDelivr.

Coordinates are atlas um as atlas_view3d sends them (x left-right, y dorsal-ventral pointing down, z anterior-posterior);
the camera's up is -y, so dorsal is up on the screen without mirroring anything.

Beside the 3D view, the 2D panel shows the selected section with the atlas cut along its plane (atlas_slice, from
/cut/<id>.png): region borders, zoom and pan (kept while stepping), region names under the pointer, the previous / next
section with the arrow keys. By default the atlas is held still and the picture placed into it ("Aligned to the atlas");
unchecked, the picture is shown as in the JPX with the atlas drawn into it. The same borders lie on the selected section in 3D. Both follow edits as they arrive."""

PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITLE__</title>
<style>
  :root { --bg: #12141a; --panel: rgba(28, 31, 40, 0.92); --text: #dde3ee; --muted: #8b94a7; --accent: #ffd166;
          --line: #3c4458; --twod: 46%; }
  html, body { margin: 0; height: 100%; background: var(--bg); color: var(--text);
               font: 13px/1.4 "Segoe UI", system-ui, sans-serif; overflow: hidden; }
  #view { position: fixed; top: 0; left: 0; bottom: 0; right: 0; }
  body.split #view { right: var(--twod); }
  #panel { position: fixed; top: 12px; left: 12px; width: 250px; padding: 12px 14px; background: var(--panel);
           border-radius: 8px; box-shadow: 0 2px 12px rgba(0,0,0,.4); }
  #panel h1 { font-size: 14px; margin: 0 0 8px; font-weight: 600; }
  label { display: block; margin: 8px 0 2px; color: var(--muted); }
  input[type=range] { width: 100%; }
  .row { display: flex; gap: 6px; margin-top: 10px; flex-wrap: wrap; align-items: center; }
  button, select { background: #2c3242; color: var(--text); border: 1px solid var(--line); border-radius: 4px;
                   padding: 3px 9px; cursor: pointer; font: inherit; }
  button:hover { background: #38405a; }
  .check { display: flex; align-items: center; gap: 6px; margin-top: 8px; color: var(--text); }
  .check label { margin: 0; color: inherit; }
  #status { position: fixed; left: 12px; bottom: 10px; color: var(--muted); }
  #picked { color: var(--accent); margin-top: 10px; min-height: 1.4em; }
  #busy { position: fixed; inset: 0; display: flex; align-items: center; justify-content: center; color: var(--muted);
          font-size: 15px; pointer-events: none; }
  #twod { position: fixed; top: 0; right: 0; bottom: 0; width: var(--twod); display: none; flex-direction: column;
          background: #0d0f14; border-left: 1px solid var(--line); }
  body.split #twod { display: flex; }
  #twodBar { display: flex; flex-wrap: wrap; gap: 6px 10px; align-items: center; padding: 8px 10px;
             border-bottom: 1px solid var(--line); background: #171a22; }
  #twodBar .title { color: var(--accent); font-weight: 600; flex: 1 1 100%; overflow: hidden; text-overflow: ellipsis;
                    white-space: nowrap; }
  #twodBar .group { display: flex; align-items: center; gap: 6px; }
  #twodBar input[type=range] { width: 90px; }
  #twodBar label { margin: 0; }
  #cutHost { position: relative; flex: 1; min-height: 0; }
  #cut { position: absolute; inset: 0; width: 100%; height: 100%; cursor: crosshair; }
  #cutMsg { position: absolute; left: 0; right: 0; top: 45%; text-align: center; color: var(--muted); pointer-events: none; }
  #where { padding: 6px 10px; border-top: 1px solid var(--line); min-height: 2.8em; color: var(--text); background: #171a22; }
  #where .acr { color: var(--accent); font-weight: 600; }
  #where .dim { color: var(--muted); }
</style>
<script type="importmap">
{ "imports": { "three": "https://cdn.jsdelivr.net/npm/three@0.160.0/build/three.module.js",
               "three/addons/": "https://cdn.jsdelivr.net/npm/three@0.160.0/examples/jsm/" } }
</script>
</head>
<body>
<div id="view"></div>
<div id="busy">Loading…</div>
<div id="panel">
  <h1>__TITLE__</h1>
  <label for="brainOp">Brain</label><input id="brainOp" type="range" min="0" max="100" value="35">
  <label for="secOp">Sections</label><input id="secOp" type="range" min="0" max="100" value="15">
  <label for="every">Show every <span id="everyN">1</span> section</label>
  <input id="every" type="range" min="1" max="20" value="1">
  <div class="check"><input id="only" type="checkbox"><label for="only">Only the selected section</label></div>
  <div class="check"><input id="show2d" type="checkbox" checked><label for="show2d">Atlas cut beside it (2D)</label></div>
  <div class="check"><input id="borders3d" type="checkbox" checked><label for="borders3d">Atlas borders on it in 3D</label></div>
  <div class="row">
    <button data-view="side">Side</button><button data-view="top">Top</button>
    <button data-view="front">Front</button><button data-view="oblique">Oblique</button>
  </div>
  <div id="picked"></div>
</div>
<div id="twod">
  <div id="twodBar">
    <div class="title" id="twodTitle"></div>
    <div class="group"><button id="prev" title="Previous section (←)">◄</button><button id="next" title="Next section (→)">►</button></div>
    <div class="group"><label for="level">Regions</label>
      <select id="level"><option value="division">Divisions</option><option value="structure" selected>Structures</option>
        <option value="substructure">Substructures</option></select></div>
    <div class="group" title="Checked: the atlas held still, each picture placed into it (rotated, shifted and stretched as the registration places it). Unchecked: the picture as in the JPX, with the atlas drawn into it.">
      <input id="aligned" type="checkbox" checked><label for="aligned">Aligned to the atlas</label></div>
    <div class="group"><input id="fill" type="checkbox"><label for="fill">Fill</label></div>
    <div class="group"><label for="cutOp">Atlas</label><input id="cutOp" type="range" min="0" max="100" value="85"></div>
    <div class="group"><button id="fit" title="Fit the section in the panel">Fit</button>
      <button id="close2d" title="Close the 2D panel">✕</button></div>
  </div>
  <div id="cutHost"><canvas id="cut"></canvas><div id="cutMsg"></div></div>
  <div id="where"><span class="dim">Point at the section to name the region there. Wheel zooms, drag pans.</span></div>
</div>
<div id="status">Drag to turn, right-drag to pan, wheel to zoom. Click a section to select it.</div>
<script type="module">
import * as THREE from 'three';
import { OrbitControls } from 'three/addons/controls/OrbitControls.js';

const $ = id => document.getElementById(id);
const host = $('view');
const renderer = new THREE.WebGLRenderer({ antialias: true });
renderer.setPixelRatio(window.devicePixelRatio);
renderer.setClearColor(0x12141a);
host.appendChild(renderer.domElement);
const scene = new THREE.Scene();
const camera = new THREE.PerspectiveCamera(35, 1, 10, 200000);
camera.up.set(0, -1, 0);                       // dorsal (-y in the atlas) is up
const controls = new OrbitControls(camera, renderer.domElement);
controls.enableDamping = true;

let shell = null, center = new THREE.Vector3(5700, 4000, 6600), radius = 9000;
const sections = new Map();                    // id -> {mesh, edge, label, order, aspect}
let selected = null;
const loader = new THREE.TextureLoader();

// A see-through brain: brighter where the surface turns away from the eye (its outline).
const shellMaterial = new THREE.ShaderMaterial({
  uniforms: { opacity: { value: 0.35 }, color: { value: new THREE.Color(0xc9d1e0) } },
  vertexShader: `varying vec3 vN; varying vec3 vV;
    void main() { vec4 p = modelViewMatrix * vec4(position, 1.0); vN = normalize(normalMatrix * normal); vV = -p.xyz;
                  gl_Position = projectionMatrix * p; }`,
  fragmentShader: `uniform float opacity; uniform vec3 color; varying vec3 vN; varying vec3 vV;
    void main() { float f = 1.0 - abs(dot(normalize(vN), normalize(vV))); float a = opacity * (0.08 + 0.92 * pow(f, 2.5));
                  gl_FragColor = vec4(color, a); }`,
  transparent: true, depthWrite: false, side: THREE.FrontSide,
});

function unitQuad() {                            // (s, t) in 0..1, t down the picture
  const g = new THREE.BufferGeometry();
  g.setAttribute('position', new THREE.Float32BufferAttribute([0,0,0, 1,0,0, 1,1,0, 0,1,0], 3));
  g.setAttribute('uv', new THREE.Float32BufferAttribute([0,1, 1,1, 1,0, 0,0], 2));
  g.setIndex([0, 1, 2, 0, 2, 3]);
  return g;
}
const quad = unitQuad();
const frameGeometry = new THREE.BufferGeometry().setFromPoints(
  [[0,0],[1,0],[1,1],[0,1]].map(([s, t]) => new THREE.Vector3(s, t, 0)));

function setMatrix(obj, m) { obj.matrix.set(...m); obj.matrixWorldNeedsUpdate = true; }

async function loadShell(info) {
  if (shell) { scene.remove(shell); shell.geometry.dispose(); shell = null; }
  if (!info) return;
  const buf = await (await fetch('shell.bin')).arrayBuffer();
  const v = new Float32Array(buf, 0, info.vertices * 3);
  const f = new Uint32Array(buf, info.vertices * 12, info.triangles * 3);
  const g = new THREE.BufferGeometry();
  g.setAttribute('position', new THREE.BufferAttribute(v, 3));
  g.setIndex(new THREE.BufferAttribute(f, 1));
  g.computeVertexNormals();
  g.computeBoundingSphere();
  center.copy(g.boundingSphere.center); radius = g.boundingSphere.radius;
  shell = new THREE.Mesh(g, shellMaterial);
  shell.renderOrder = 10;                        // after the sections, so they show through it
  scene.add(shell);
}

function disposeSection(s) {
  scene.remove(s.mesh); s.mesh.material.map?.dispose(); s.mesh.material.dispose();
  if (s.edge.geometry !== frameGeometry) s.edge.geometry.dispose();
}
function clearSections() { for (const s of sections.values()) disposeSection(s); sections.clear(); }

function addSection(info, order) {
  const material = new THREE.MeshBasicMaterial({ side: THREE.DoubleSide, transparent: true, alphaTest: 0.5,
                                                 opacity: 1, depthWrite: true });
  const entry = { label: info.label, aspect: info.aspect || 1, image: null, box: [0, 0, 1, 1] };
  const o = info.outline || [];                  // (Fit frames the section's outline, not the whole canvas)
  if (o.length >= 6) {
    const xs = o.filter((_, i) => i % 2 === 0), ys = o.filter((_, i) => i % 2 === 1);
    entry.box = [Math.min(...xs), Math.min(...ys), Math.max(...xs), Math.max(...ys)];
  }
  loader.load('tex/' + info.id + '.png?' + Date.now(), t => { t.colorSpace = THREE.SRGBColorSpace;
    t.anisotropy = renderer.capabilities.getMaxAnisotropy(); material.map = t; material.needsUpdate = true;
    entry.image = t.image; if (info.id === selected) drawCut(); draw(); });
  const mesh = new THREE.Mesh(quad, material);
  mesh.matrixAutoUpdate = false;
  setMatrix(mesh, info.m);
  order = info.order ?? order;
  mesh.userData = { id: info.id, label: info.label, order };
  const pts = [];
  for (let i = 0; i + 1 < (info.outline || []).length; i += 2) pts.push(new THREE.Vector3(info.outline[i], info.outline[i + 1], 0));
  const edge = new THREE.LineLoop(pts.length > 2 ? new THREE.BufferGeometry().setFromPoints(pts) : frameGeometry,
                                  new THREE.LineBasicMaterial({ color: 0xffd166 }));
  edge.visible = false;
  mesh.add(edge);
  scene.add(mesh);
  Object.assign(entry, { mesh, edge, order });
  sections.set(info.id, entry);
}

async function loadScene() {
  const data = await (await fetch('scene.json', { cache: 'no-store' })).json();
  await loadShell(data.shell);
  clearSections();
  data.sections.forEach((s, i) => addSection(s, i));
  $('busy').style.display = data.sections.length || data.shell ? 'none' : 'flex';
  expected = data.expected || data.sections.length;
  planeFrame = data.frame;
  if (selected !== null && !sections.has(selected)) selected = null;
  applyVisibility();
  if (!loadScene.viewed && (data.sections.length || data.shell)) firstView();
  if (selected !== null) refreshCut();
}

let expected = 0;
function firstView() {        // about 40 sections, evenly spread (all of them look solid)
  $('every').value = Math.max(1, Math.min(20, Math.round(expected / 40)));
  applyVisibility(); setView('oblique'); loadScene.viewed = true;
  draw();
}

function applyVisibility() {
  const every = +$('every').value;
  const only = $('only').checked && selected !== null;
  const op = +$('secOp').value / 100;
  $('everyN').textContent = every === 1 ? '' : every === 2 ? 'other' : every + 'th';
  for (const [id, s] of sections) {
    const isSel = id === selected;
    // (at 0 only the selected section is drawn: the brain on its own)
    s.mesh.visible = only || op === 0 ? isSel : (isSel || s.order % every === 0);
    s.mesh.material.opacity = isSel ? 1 : op;
    s.mesh.material.alphaTest = op < 1 && !isSel ? 0.01 : 0.5;
    s.mesh.material.depthWrite = isSel || op >= 1;
    s.mesh.material.needsUpdate = true;
    s.edge.visible = isSel;
  }
  shellMaterial.uniforms.opacity.value = +$('brainOp').value / 100;
  shell && (shell.visible = shellMaterial.uniforms.opacity.value > 0);
  borders.visible = $('borders3d').checked && selected !== null && !!borders.material.map;
  draw();
}

function select(id, tell) {
  const was = selected;
  selected = id !== null && sections.has(id) ? id : null;
  $('picked').textContent = selected === null ? '' : 'Section ' + sections.get(selected).label;
  // (stepping keeps the zoom; the previous cut stays until the new one arrives: when aligned, it is of the same window)
  layout();
  applyVisibility();
  if (selected !== null) refreshCut(); else drawCut();
  if (tell && selected !== null)
    fetch('select', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ id: selected }) });
}

function step(delta) {                           // the previous / next section in the stack (of those loaded)
  const list = [...sections.entries()].sort((a, b) => a[1].order - b[1].order).map(e => e[0]);
  if (!list.length) return;
  const i = selected === null ? -1 : list.indexOf(selected);
  const j = i < 0 ? 0 : Math.max(0, Math.min(list.length - 1, i + delta));
  select(list[j], true);
}

function setView(kind) {
  const d = radius * 2.6;
  const dirs = { side: [-1, 0, 0], top: [0, -1, 0.0001], front: [0, 0, -1], oblique: [-0.75, -0.45, -0.55] };
  const v = new THREE.Vector3(...dirs[kind]).normalize().multiplyScalar(d);
  camera.position.copy(center).add(v);
  controls.target.copy(center);
  controls.update(); draw();
}

// ---- the atlas cut: one picture of the region borders (atlas_slice), and its place on the selected section in 3D
const borders = new THREE.Mesh(quad, new THREE.MeshBasicMaterial({ transparent: true, depthWrite: false, side: THREE.DoubleSide,
  polygonOffset: true, polygonOffsetFactor: -2, polygonOffsetUnits: -2 }));
borders.matrixAutoUpdate = false; borders.visible = false; borders.renderOrder = 5;
scene.add(borders);

// Two ways to show the selected section in 2D:
//   aligned to the atlas (the default): the atlas held still in one plane frame shared by all sections (u left-right,
//     v dorsal-ventral, um; from the server), the picture placed into it by its own 2D transform (rotated, shifted and
//     stretched as NeuroInfo's registration places it); the cut covers the frame's fixed window (the brain's extent).
//   as in the JPX: the picture as the frame holds it, the cut drawn into its square.
// Each keeps its own zoom and pan while stepping through the sections; Fit frames the brain (aligned) or every
// section's outline together (JPX).
let planeFrame = null;                                 // {m: 16 numbers, row by row, atlas -> (u, v, w); box: [u0, v0, u1, v1]}
const aligned = () => $('aligned').checked && !!(planeFrame && planeFrame.box);
const views = { atlas: { k: 1, ox: 0, oy: 0, fitted: false }, jpx: { k: 1, ox: 0, oy: 0, fitted: false } };
const viewNow = () => views[aligned() ? 'atlas' : 'jpx'];

function rowMajor(m4) { const e = m4.elements; return [0, 1, 2, 3].map(r => [0, 1, 2, 3].map(c => e[c * 4 + r])); }
function pictureTransform(s) {
  // [a, b, c, d, e, f]: texture (s, t) -> the 2D view's coordinates (x = a s + c t + e, y = b s + d t + f): frame um when
  // aligned (the frame's rows times the section's matrix), or the section's square with its true shape in the JPX
  if (!aligned()) return [1, 0, 0, s.aspect, 0, 0];
  const M = rowMajor(s.mesh.matrix), P = planeFrame.m;
  const A = (r, c) => P[r * 4] * M[0][c] + P[r * 4 + 1] * M[1][c] + P[r * 4 + 2] * M[2][c] + P[r * 4 + 3] * M[3][c];
  return [A(0, 0), A(1, 0), A(0, 1), A(1, 1), A(0, 3), A(1, 3)];
}

let cutImage = null, cutMode = null, cutBusy = false, cutAgain = false, cutTimer = null;
function refreshCut() {      // (at most every 60 ms, even while edits keep coming; one request at a time, a change meanwhile asks again)
  if (cutTimer) return;
  cutTimer = setTimeout(() => {
    cutTimer = null;
    if (selected === null) return;
    if (cutBusy) { cutAgain = true; return; }
    cutBusy = true;
    const id = selected, mode = aligned() ? 'atlas' : 'jpx';
    const url = `cut/${id}.png?level=${$('level').value}&fill=${$('fill').checked ? 1 : 0}` +
                (mode === 'atlas' ? '&frame=atlas' : '') + `&_=${Date.now()}`;
    let placed = null;
    fetch(url).then(async r => {
      if (!r.ok) throw new Error(await r.text());
      placed = (r.headers.get('X-Cut-Matrix') || '').split(',').map(Number);
      const img = new Image();                    // (an <img>, not an ImageBitmap: WebGL ignores flipY for those)
      const blobUrl = URL.createObjectURL(await r.blob());
      img.src = blobUrl; await img.decode(); URL.revokeObjectURL(blobUrl);
      return img;
    }).then(img => {
      if (id !== selected || mode !== (aligned() ? 'atlas' : 'jpx')) return;
      cutImage = img; cutMode = mode; $('cutMsg').textContent = '';
      const tex = new THREE.Texture(img); tex.colorSpace = THREE.SRGBColorSpace; tex.needsUpdate = true;
      borders.material.map?.dispose(); borders.material.map = tex; borders.material.needsUpdate = true;
      if (placed && placed.length === 16) setMatrix(borders, placed);     // (where the server made this cut)
      applyVisibility(); drawCut();
    }).catch(e => { $('cutMsg').textContent = 'No atlas cut: ' + e.message; drawCut(); })
      .finally(() => { cutBusy = false; if (cutAgain) { cutAgain = false; refreshCut(); } });
  }, 60);
}

const cut = $('cut'), ctx = cut.getContext('2d');
function layout() {
  const split = $('show2d').checked && selected !== null;
  document.body.classList.toggle('split', split);
  resize();
}
function sizeCut() {
  const r = cut.getBoundingClientRect(), dpr = window.devicePixelRatio || 1;
  if (cut.width !== Math.round(r.width * dpr) || cut.height !== Math.round(r.height * dpr)) {
    cut.width = Math.round(r.width * dpr); cut.height = Math.round(r.height * dpr);
  }
  return [r.width, r.height, dpr];
}
function fit() {
  const v = viewNow();
  const [w, h] = sizeCut();
  let box;
  if (aligned()) box = planeFrame.box;
  else {                                          // (every section's outline, in its square: the stack's extent)
    box = [Infinity, Infinity, -Infinity, -Infinity];
    let aspect = 1;
    for (const s of sections.values()) {
      aspect = s.aspect;
      box = [Math.min(box[0], s.box[0]), Math.min(box[1], s.box[1] * s.aspect),
             Math.max(box[2], s.box[2]), Math.max(box[3], s.box[3] * s.aspect)];
    }
    if (!isFinite(box[0])) box = [0, 0, 1, aspect];
  }
  v.k = Math.min(w / Math.max(box[2] - box[0], 1e-9), h / Math.max(box[3] - box[1], 1e-9)) * 0.94;
  v.ox = w / 2 - v.k * (box[0] + box[2]) / 2; v.oy = h / 2 - v.k * (box[1] + box[3]) / 2;
  v.fitted = true;
}
function drawCut() {
  if (!document.body.classList.contains('split')) return;
  const [w, h, dpr] = sizeCut();
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.fillStyle = '#0d0f14'; ctx.fillRect(0, 0, w, h);
  const s = sections.get(selected); if (!s) return;
  const v = viewNow();
  if (!v.fitted) fit();
  $('twodTitle').textContent = 'Section ' + s.label;
  ctx.setTransform(dpr * v.k, 0, 0, dpr * v.k, dpr * v.ox, dpr * v.oy);       // (view coordinates -> screen)
  ctx.imageSmoothingEnabled = true;
  if (s.image) {
    ctx.save(); ctx.transform(...pictureTransform(s)); ctx.drawImage(s.image, 0, 0, 1, 1); ctx.restore();
  }
  if (cutImage && cutMode === (aligned() ? 'atlas' : 'jpx')) {
    ctx.globalAlpha = +$('cutOp').value / 100;
    if (aligned()) {
      const [u0, v0, u1, v1] = planeFrame.box;
      ctx.imageSmoothingEnabled = v.k * (u1 - u0) > cutImage.width;      // (sharp borders when zoomed in)
      ctx.drawImage(cutImage, u0, v0, u1 - u0, v1 - v0);
    } else {
      ctx.imageSmoothingEnabled = v.k > cutImage.width;
      ctx.drawImage(cutImage, 0, 0, 1, s.aspect);
    }
    ctx.globalAlpha = 1;
  }
}
function viewToTexture(s, x, y) {                 // view coordinates -> texture (s, t), through the picture's transform
  const [a, b, c, d, e, f] = pictureTransform(s), det = a * d - b * c;
  const X = x - e, Y = y - f;
  return [(d * X - c * Y) / det, (a * Y - b * X) / det];
}
cut.addEventListener('wheel', e => {
  e.preventDefault();
  const v = viewNow(), r = cut.getBoundingClientRect(), x = e.clientX - r.left, y = e.clientY - r.top;
  const f = Math.exp(-e.deltaY * 0.0015);
  v.ox = x - (x - v.ox) * f; v.oy = y - (y - v.oy) * f; v.k *= f;
  drawCut();
}, { passive: false });
let drag = null;
cut.addEventListener('pointerdown', e => { const v = viewNow(); drag = [e.clientX, e.clientY, v.ox, v.oy]; cut.setPointerCapture(e.pointerId); });
cut.addEventListener('pointerup', () => { drag = null; });
let whereBusy = false, whereNext = null;
cut.addEventListener('pointermove', e => {
  const v = viewNow();
  if (drag) { v.ox = drag[2] + e.clientX - drag[0]; v.oy = drag[3] + e.clientY - drag[1]; drawCut(); return; }
  const s = sections.get(selected); if (!s) return;
  const r = cut.getBoundingClientRect();
  const [u, t] = viewToTexture(s, (e.clientX - r.left - v.ox) / v.k, (e.clientY - r.top - v.oy) / v.k);
  if (!aligned() && (u < 0 || u > 1 || t < 0 || t > 1)) { $('where').innerHTML = '<span class="dim">Outside the section.</span>'; return; }
  whereNext = [selected, u, t];
  if (!whereBusy) askWhere();
});
function askWhere() {                            // (the newest pointer position only, one request at a time)
  if (!whereNext) return;
  const [id, u, v] = whereNext; whereNext = null; whereBusy = true;
  fetch(`region?id=${id}&s=${u}&t=${v}`).then(r => r.json()).then(info => {
    if (info.error) { $('where').textContent = info.error; return; }
    const lv = info.levels || {}, a = info.atlas || [0, 0, 0];
    const at = `<span class="dim">ML ${a[0]}, DV ${a[1]}, AP ${a[2]} µm</span>`;
    const esc = t => String(t).replace(/[&<>]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;' }[c]));
    $('where').innerHTML = lv.substructure
      ? `<span class="acr">${esc(lv.substructure[0])}</span> ${esc(lv.substructure[1])}<br>` +
        `<span class="dim">${esc(lv.structure[1])} · ${esc(lv.division[1])}</span> · ${at}`
      : `<span class="dim">Outside the brain</span> · ${at}`;
  }).catch(() => {}).finally(() => { whereBusy = false; if (whereNext) askWhere(); });
}
cut.addEventListener('pointerleave', () => { whereNext = null; });
$('prev').addEventListener('click', () => step(-1));
$('next').addEventListener('click', () => step(1));
$('fit').addEventListener('click', () => { fit(); drawCut(); });
$('close2d').addEventListener('click', () => { $('show2d').checked = false; layout(); });
$('level').addEventListener('change', refreshCut);
$('fill').addEventListener('change', refreshCut);
$('aligned').addEventListener('change', () => { cutImage = null; drawCut(); refreshCut(); });
$('cutOp').addEventListener('input', () => { borders.material.opacity = +$('cutOp').value / 100; drawCut(); draw(); });
$('show2d').addEventListener('change', () => { layout(); if (selected !== null) refreshCut(); });
window.addEventListener('keydown', e => {
  if (e.target.tagName === 'INPUT' && e.target.type !== 'checkbox' && e.target.type !== 'range') return;
  if (e.target.tagName === 'SELECT') return;
  if (e.key === 'ArrowLeft' || e.key === 'ArrowUp') { step(-1); e.preventDefault(); }
  else if (e.key === 'ArrowRight' || e.key === 'ArrowDown') { step(1); e.preventDefault(); }
});

// clicks (not drags) pick a section
const ray = new THREE.Raycaster(), pointer = new THREE.Vector2();
let downAt = null;
renderer.domElement.addEventListener('pointerdown', e => { downAt = [e.clientX, e.clientY]; });
renderer.domElement.addEventListener('pointerup', e => {
  if (!downAt || Math.hypot(e.clientX - downAt[0], e.clientY - downAt[1]) > 4 || e.button !== 0) return;
  const r = renderer.domElement.getBoundingClientRect();
  pointer.set(((e.clientX - r.left) / r.width) * 2 - 1, -((e.clientY - r.top) / r.height) * 2 + 1);
  ray.setFromCamera(pointer, camera);
  const hits = ray.intersectObjects([...sections.values()].filter(s => s.mesh.visible).map(s => s.mesh), false)
    .filter(h => { const map = h.object.material.map; return !map || alphaAt(map, h.uv) > 0.5; });
  select(hits.length ? hits[0].object.userData.id : null, true);
});
const probe = document.createElement('canvas').getContext('2d', { willReadFrequently: true });
function alphaAt(texture, uv) {                  // (a click on the transparent part of a section passes through it)
  const img = texture.image; if (!img || !uv) return 1;
  probe.canvas.width = 1; probe.canvas.height = 1;
  probe.drawImage(img, uv.x * img.width, (1 - uv.y) * img.height, 1, 1, 0, 0, 1, 1);
  return probe.getImageData(0, 0, 1, 1).data[3] / 255;
}

for (const id of ['brainOp', 'secOp', 'every', 'only', 'borders3d']) $(id).addEventListener('input', applyVisibility);
document.querySelectorAll('button[data-view]').forEach(b => b.addEventListener('click', () => setView(b.dataset.view)));

let pending = false;
function draw() { if (!pending) { pending = true; requestAnimationFrame(frame); } }
function frame() { pending = false; if (controls.update()) draw(); renderer.render(scene, camera); }
controls.addEventListener('change', draw);
function resize() {
  const w = host.clientWidth, h = host.clientHeight; renderer.setSize(w, h); camera.aspect = w / h;
  camera.updateProjectionMatrix(); draw();
  if (document.body.classList.contains('split')) drawCut();
}
window.addEventListener('resize', () => { views.atlas.fitted = views.jpx.fitted = false; resize(); }); resize();
borders.material.opacity = +$('cutOp').value / 100;

const events = new EventSource('events');
events.onmessage = e => {
  const msg = JSON.parse(e.data);
  if (msg.kind === 'reload') loadScene();
  else if (msg.kind === 'add') {
    for (const info of msg.sections) {
      const old = sections.get(info.id);
      if (old) { disposeSection(old); sections.delete(info.id); }
      addSection(info, info.order);
    }
    $('busy').style.display = 'none';
    if (!loadScene.viewed) firstView();
    applyVisibility();
  }
  else if (msg.kind === 'matrices') {
    for (const [id, m] of Object.entries(msg.m)) { const s = sections.get(id); if (s) setMatrix(s.mesh, m); }
    if (selected !== null && msg.m[selected]) {
      if (!aligned()) setMatrix(borders, msg.m[selected]);   // (the old borders move with it until the new cut arrives)
      drawCut();                                 // (aligned: the picture moves in the still atlas)
      refreshCut();
    }
    window.movesReceived = (window.movesReceived || 0) + 1;
    draw();
  } else if (msg.kind === 'select') select(msg.id, false);
};
events.onerror = () => { $('status').textContent = 'Not connected to the Section Assembler (closed?).'; };
events.onopen = () => { $('status').textContent =
  'Drag to turn, right-drag to pan, wheel to zoom. Click a section to select it; ← → step through them.'; };
loadScene();
</script>
</body>
</html>
"""

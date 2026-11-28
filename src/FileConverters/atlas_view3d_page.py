"""The page of atlas_view3d (kept as a string so it travels inside the packaged app). Three.js from jsDelivr.

Coordinates are atlas um as atlas_view3d sends them (x left-right, y dorsal-ventral pointing down, z anterior-posterior);
the camera's up is -y, so dorsal is up on the screen without mirroring anything."""

PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITLE__</title>
<style>
  :root { --bg: #12141a; --panel: rgba(28, 31, 40, 0.92); --text: #dde3ee; --muted: #8b94a7; --accent: #ffd166; }
  html, body { margin: 0; height: 100%; background: var(--bg); color: var(--text);
               font: 13px/1.4 "Segoe UI", system-ui, sans-serif; overflow: hidden; }
  #view { position: fixed; inset: 0; }
  #panel { position: fixed; top: 12px; left: 12px; width: 250px; padding: 12px 14px; background: var(--panel);
           border-radius: 8px; box-shadow: 0 2px 12px rgba(0,0,0,.4); }
  #panel h1 { font-size: 14px; margin: 0 0 8px; font-weight: 600; }
  label { display: block; margin: 8px 0 2px; color: var(--muted); }
  input[type=range] { width: 100%; }
  .row { display: flex; gap: 6px; margin-top: 10px; flex-wrap: wrap; }
  button { background: #2c3242; color: var(--text); border: 1px solid #3c4458; border-radius: 4px; padding: 3px 9px;
           cursor: pointer; font: inherit; }
  button:hover { background: #38405a; }
  .check { display: flex; align-items: center; gap: 6px; margin-top: 8px; color: var(--text); }
  #status { position: fixed; left: 12px; bottom: 10px; color: var(--muted); }
  #picked { color: var(--accent); margin-top: 10px; min-height: 1.4em; }
  #busy { position: fixed; inset: 0; display: flex; align-items: center; justify-content: center; color: var(--muted);
          font-size: 15px; pointer-events: none; }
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
  <label for="secOp">Sections</label><input id="secOp" type="range" min="5" max="100" value="100">
  <label for="every">Show every <span id="everyN">1</span> section</label>
  <input id="every" type="range" min="1" max="20" value="1">
  <div class="check"><input id="only" type="checkbox"><label for="only" style="margin:0;color:inherit">Only the selected section</label></div>
  <div class="row">
    <button data-view="side">Side</button><button data-view="top">Top</button>
    <button data-view="front">Front</button><button data-view="oblique">Oblique</button>
  </div>
  <div id="picked"></div>
</div>
<div id="status">Drag to turn, right-drag to pan, wheel to zoom. Click a section to select it.</div>
<script type="module">
import * as THREE from 'three';
import { OrbitControls } from 'three/addons/controls/OrbitControls.js';

const host = document.getElementById('view');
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
const sections = new Map();                    // id -> {mesh, frame, label}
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

function clearSections() {
  for (const s of sections.values()) {
    scene.remove(s.mesh); s.mesh.material.map?.dispose(); s.mesh.material.dispose();
    if (s.edge.geometry !== frameGeometry) s.edge.geometry.dispose();
  }
  sections.clear();
}

function addSection(info, order) {
  const material = new THREE.MeshBasicMaterial({ side: THREE.DoubleSide, transparent: true, alphaTest: 0.5,
                                                 opacity: 1, depthWrite: true });
  loader.load('tex/' + info.id + '.png?' + Date.now(), t => { t.colorSpace = THREE.SRGBColorSpace;
    t.anisotropy = renderer.capabilities.getMaxAnisotropy(); material.map = t; material.needsUpdate = true; draw(); });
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
  sections.set(info.id, { mesh, edge, label: info.label, order });
}

async function loadScene() {
  const data = await (await fetch('scene.json', { cache: 'no-store' })).json();
  await loadShell(data.shell);
  clearSections();
  data.sections.forEach((s, i) => addSection(s, i));
  document.getElementById('busy').style.display = data.sections.length || data.shell ? 'none' : 'flex';
  applyVisibility();
  expected = data.expected || data.sections.length;
  if (!loadScene.viewed && (data.sections.length || data.shell)) firstView();
}

let expected = 0;
function firstView() {        // about 40 sections, evenly spread (all of them look solid)
  document.getElementById('every').value = Math.max(1, Math.min(20, Math.round(expected / 40)));
  applyVisibility(); setView('oblique'); loadScene.viewed = true;
  draw();
}

function applyVisibility() {
  const every = +document.getElementById('every').value;
  const only = document.getElementById('only').checked && selected !== null;
  const op = +document.getElementById('secOp').value / 100;
  document.getElementById('everyN').textContent = every === 1 ? '' : every === 2 ? 'other' : every + 'th';
  for (const [id, s] of sections) {
    const isSel = id === selected;
    s.mesh.visible = only ? isSel : (isSel || s.order % every === 0);
    s.mesh.material.opacity = isSel ? 1 : op;
    s.mesh.material.alphaTest = op < 1 && !isSel ? 0.01 : 0.5;
    s.mesh.material.depthWrite = isSel || op >= 1;
    s.mesh.material.needsUpdate = true;
    s.edge.visible = isSel;
  }
  shellMaterial.uniforms.opacity.value = +document.getElementById('brainOp').value / 100;
  shell && (shell.visible = shellMaterial.uniforms.opacity.value > 0);
  draw();
}

function select(id, tell) {
  selected = id !== null && sections.has(id) ? id : null;
  document.getElementById('picked').textContent = selected === null ? '' : 'Section ' + sections.get(selected).label;
  applyVisibility();
  if (tell && selected !== null)
    fetch('select', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ id: selected }) });
}

function setView(kind) {
  const d = radius * 2.6;
  const dirs = { side: [-1, 0, 0], top: [0, -1, 0.0001], front: [0, 0, -1], oblique: [-0.75, -0.45, -0.55] };
  const v = new THREE.Vector3(...dirs[kind]).normalize().multiplyScalar(d);
  camera.position.copy(center).add(v);
  controls.target.copy(center);
  controls.update(); draw();
}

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

for (const id of ['brainOp', 'secOp', 'every', 'only']) document.getElementById(id).addEventListener('input', applyVisibility);
document.querySelectorAll('button[data-view]').forEach(b => b.addEventListener('click', () => setView(b.dataset.view)));

let pending = false;
function draw() { if (!pending) { pending = true; requestAnimationFrame(frame); } }
function frame() { pending = false; if (controls.update()) draw(); renderer.render(scene, camera); }
controls.addEventListener('change', draw);
function resize() { const w = host.clientWidth, h = host.clientHeight; renderer.setSize(w, h); camera.aspect = w / h;
                    camera.updateProjectionMatrix(); draw(); }
window.addEventListener('resize', resize); resize();

const events = new EventSource('events');
events.onmessage = e => {
  const msg = JSON.parse(e.data);
  if (msg.kind === 'reload') loadScene();
  else if (msg.kind === 'add') {
    for (const info of msg.sections) {
      const old = sections.get(info.id);
      if (old) { scene.remove(old.mesh); old.mesh.material.map?.dispose(); old.mesh.material.dispose(); sections.delete(info.id); }
      addSection(info, info.order);
    }
    document.getElementById('busy').style.display = 'none';
    if (!loadScene.viewed) firstView();
    applyVisibility();
  }
  else if (msg.kind === 'matrices') {
    for (const [id, m] of Object.entries(msg.m)) { const s = sections.get(id); if (s) setMatrix(s.mesh, m); }
    window.movesReceived = (window.movesReceived || 0) + 1;
    draw();
  } else if (msg.kind === 'select') select(msg.id, false);
};
events.onerror = () => { document.getElementById('status').textContent = 'Not connected to the Section Assembler (closed?).'; };
events.onopen = () => { document.getElementById('status').textContent =
  'Drag to turn, right-drag to pan, wheel to zoom. Click a section to select it.'; };
loadScene();
</script>
</body>
</html>
"""

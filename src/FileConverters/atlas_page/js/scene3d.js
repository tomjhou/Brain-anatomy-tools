// The 3D view: the see-through brain, every section as a textured square placed by its 4x4 matrix, the atlas borders on
// the selected one, picking by click, and which section is selected (select, step).
//
// Coordinates are atlas um as atlas_view3d sends them (x left-right, y dorsal-ventral pointing down, z anterior-
// posterior); the camera's up is -y, so dorsal is up on the screen without mirroring anything.
import * as THREE from 'three';
import { OrbitControls } from 'three/addons/controls/OrbitControls.js';
import { $, state } from './state.js';
import { gpu } from './gpucut.js';
import { refreshCut, drawCut, layout } from './view2d.js';
import { askState } from './edit.js';
import { onSectionSelected } from './detect.js';
import { setScaleBar } from './scalebar.js';

const host = $('view');
export const renderer = new THREE.WebGLRenderer({ antialias: true });
renderer.setPixelRatio(window.devicePixelRatio);
renderer.setClearColor(0x12141a);
host.appendChild(renderer.domElement);
export const scene = new THREE.Scene();
const camera = new THREE.PerspectiveCamera(35, 1, 10, 200000);
camera.up.set(0, -1, 0);                       // dorsal (-y in the atlas) is up
const controls = new OrbitControls(camera, renderer.domElement);
controls.enableDamping = true;

let shell = null, center = new THREE.Vector3(5700, 4000, 6600), radius = 9000;
export const sections = new Map();             // id -> {mesh, edge, label, order, aspect, image, box}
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

export function setMatrix(obj, m) { obj.matrix.set(...m); obj.matrixWorldNeedsUpdate = true; }

// the atlas cut on the selected section in 3D: its material is the GPU cut's (gpucut.js) once that is loaded, until then
// the server's picture of the cut (view2d.js refreshCut)
export const borders = new THREE.Mesh(quad, new THREE.MeshBasicMaterial({ transparent: true, depthWrite: false, side: THREE.DoubleSide,
  polygonOffset: true, polygonOffsetFactor: -2, polygonOffsetUnits: -2 }));
borders.matrixAutoUpdate = false; borders.visible = false; borders.renderOrder = 5;
scene.add(borders);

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

export function disposeSection(s) {
  scene.remove(s.mesh); s.mesh.material.map?.dispose(); s.mesh.material.dispose(); s.over.material.dispose();
  if (s.edge.geometry !== frameGeometry) s.edge.geometry.dispose();
}
function clearSections() { for (const s of sections.values()) disposeSection(s); sections.clear(); }

const SELECTED_SHOW = 0.5;           // how much the selected section shows through the sections in front of it (1: on top of them)
export function addSection(info, order) {
  const material = new THREE.MeshBasicMaterial({ side: THREE.DoubleSide, transparent: true, alphaTest: 0.5,
                                                 opacity: 1, depthWrite: true });
  const entry = { label: info.label, aspect: info.aspect || 1, image: null, box: [0, 0, 1, 1] };
  const o = info.outline || [];                  // (Fit frames the section's outline, not the whole canvas)
  if (o.length >= 6) {
    const xs = o.filter((_, i) => i % 2 === 0), ys = o.filter((_, i) => i % 2 === 1);
    entry.box = [Math.min(...xs), Math.min(...ys), Math.max(...xs), Math.max(...ys)];
  }
  // (a picture that fails to come is asked for again a few times: once missing, the section stayed a white square for good)
  let tries = 0;
  const loadTexture = () => loader.load('tex/' + info.id + '.png?' + Date.now(), t => { t.colorSpace = THREE.SRGBColorSpace;
    t.anisotropy = renderer.capabilities.getMaxAnisotropy(); material.map = t; material.needsUpdate = true;
    over.material.map = t; over.material.needsUpdate = true;
    entry.image = t.image; if (info.id === state.selected) drawCut(); draw(); }, undefined, () => {
    if (++tries <= 6 && sections.get(info.id) === entry) setTimeout(loadTexture, 300 * tries);
    else if (sections.get(info.id) === entry) console.warn('No picture came for section', info.label);
  });
  loadTexture();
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
  // the selected section once more, half see-through, after the others: what is in front of it veils it only half as much
  const over = new THREE.Mesh(quad, new THREE.MeshBasicMaterial({ side: THREE.DoubleSide, transparent: true, alphaTest: 0.5,
                                                                   opacity: SELECTED_SHOW, depthWrite: false }));
  over.renderOrder = 1; over.visible = false;
  mesh.add(over);
  scene.add(mesh);
  Object.assign(entry, { mesh, edge, over, order });
  sections.set(info.id, entry);
}

// sections sent (the server's "add") while loadScene waits for scene.json and the brain: newer than its list, so added
// again after it clears the sections (else one read just then, e.g. early on with the pictures cached, is lost for good)
let lateAdds = null, loadSeq = 0;
export function addSections(infos) {
  for (const info of infos) {
    if (lateAdds) lateAdds.set(info.id, info);
    const old = sections.get(info.id);
    if (old) { disposeSection(old); sections.delete(info.id); }
    addSection(info, info.order);
  }
  if (state.waiting !== null && infos.some(info => info.id === state.waiting)) select(state.waiting, true);   // (stepped to before it came)
}

// another atlas chosen in Settings: its brain (and the atlas-aligned view's window, which follows the brain); the sections stay
export async function reloadShell() {
  const data = await (await fetch('scene.json', { cache: 'no-store' })).json();
  await loadShell(data.shell);
  state.planeFrame = data.frame;
  applyVisibility(); draw();
}

export async function loadScene() {
  const seq = ++loadSeq, late = lateAdds = new Map();
  const data = await (await fetch('scene.json', { cache: 'no-store' })).json();
  await loadShell(data.shell);
  if (seq !== loadSeq) return;                   // (a newer reload started meanwhile: it does the rest)
  lateAdds = null;
  clearSections();
  data.sections.forEach((s, i) => addSection(s, i));
  for (const info of late.values()) {
    const old = sections.get(info.id);
    if (old) { disposeSection(old); sections.delete(info.id); }
    addSection(info, info.order);
  }
  $('busy').style.display = data.sections.length || data.shell ? 'none' : 'flex';
  expected = data.expected || data.sections.length;
  slots = (data.slots || []).slice().sort((a, b) => a.order - b.order);
  state.planeFrame = data.frame;
  if (state.selected !== null && !sections.has(state.selected)) state.selected = null;
  applyVisibility();
  if (data.sections.length || data.shell) firstViewOnce();
  updateSectionBar();
  if (state.selected !== null) refreshCut();
  if (state.waiting !== null && sections.has(state.waiting)) select(state.waiting, true);
}

let expected = 0, viewed = false;
let slots = [];                                  // every section to come, in stack order (when the server says): the slider's steps
export function firstViewOnce() {                // about 40 sections, evenly spread (all of them look solid)
  if (viewed) return;
  $('every').value = Math.max(1, Math.min(20, Math.round(expected / 40)));
  applyVisibility(); setView('oblique'); viewed = true;
  draw();
}

export function applyVisibility() {
  const every = +$('every').value;
  const only = $('only').checked && state.selected !== null;
  const op = (+$('secOp').value / 100) ** 2;          // (the slider is the square root: finer steps where it is faint)
  $('everyN').textContent = every === 1 ? '' : every === 2 ? 'other' : every + 'th';
  for (const [id, s] of sections) {
    const isSel = id === state.selected;
    // (at 0 only the selected section is drawn: the brain on its own)
    s.mesh.visible = only || op === 0 ? isSel : (isSel || s.order % every === 0);
    s.mesh.material.opacity = isSel ? 1 : op;
    s.mesh.material.alphaTest = op < 1 && !isSel ? 0.01 : 0.5;
    s.mesh.material.depthWrite = isSel || op >= 1;
    s.mesh.material.needsUpdate = true;
    s.over.visible = isSel;
    s.edge.visible = isSel;
  }
  shellMaterial.uniforms.opacity.value = +$('brainOp').value / 100;
  shell && (shell.visible = shellMaterial.uniforms.opacity.value > 0);
  borders.visible = $('borders3d').checked && state.selected !== null && $('level').value !== 'off' &&
                    (gpu.ready || !!borders.material.map);
  draw();
}

// the section bar under the 3D view: how many sections (while loading: how many of how many are in), and the slider
// that follows the selected section (dragging it selects as it goes)
function inOrder() { return [...sections.entries()].sort((a, b) => a[1].order - b[1].order).map(e => e[0]); }
// the slider's steps: every section to come when known (so its range and the knob stay put while pictures arrive), else
// the sections in so far
export function sliderSteps() { return slots.length ? slots.map(s => s.id) : inOrder(); }   // (level.js lines its chart up with them)
const shortLabel = label => String(label).split(':')[0];
let wasLoading = null;
export function updateSectionBar() {
  const n = sections.size, total = Math.max(expected, n);
  const loading = n === 0 || n < total;          // (level.js greys B out until every section is in)
  if (loading !== wasLoading) { wasLoading = loading; window.dispatchEvent(new CustomEvent('sectionsloading', { detail: loading })); }
  $('loadStatus').textContent = n < total ? `Loading: ${n} of ${total}` : `${n} section${n === 1 ? '' : 's'}`;
  $('loadStatus').title = n < total ? `${n} of the ${total} sections are in so far` : `${n} section${n === 1 ? '' : 's'} in this project`;
  const list = sliderSteps(), slider = $('secSlider');
  if (+slider.max !== Math.max(0, list.length - 1)) slider.max = Math.max(0, list.length - 1);
  slider.disabled = list.length < 2 || n === 0;
  const at = state.waiting ?? state.selected, i = at === null ? -1 : list.indexOf(at);
  if (i >= 0 && document.activeElement !== slider) slider.value = i;
  if (state.waiting !== null) $('secSliderLabel').textContent = `Section ${slotName(state.waiting)} (not in yet)`;
  else if (i >= 0) $('secSliderLabel').textContent = `Section ${shortLabel(sections.get(state.selected).label)}`;
  else if (state.selected === null) $('secSliderLabel').textContent = '';
}
$('secSlider').addEventListener('input', () => {
  const list = sliderSteps(), id = list[+$('secSlider').value];
  if (id === undefined || id === (state.waiting ?? state.selected)) return;
  goTo(id);
});

// a section stepped to (slider, arrows, buttons) whose picture is not in yet: the 2D view says so, empty, and shows it
// when it comes; stepping on goes from there (rather than jumping over it to the next one loaded)
function slotName(id) {
  const slot = slots.find(s => s.id === id);
  return shortLabel(slot ? slot.label : sections.has(id) ? sections.get(id).label : id);
}
function goTo(id) {
  if (sections.has(id)) { select(id, true); return; }
  select(null, false);
  state.waiting = id;
  $('twodTitle').textContent = `Section ${slotName(id)}`;
  $('cutMsg').textContent = `Section ${slotName(id)} isn't loaded yet: it is shown here when it comes.`;
  layout(); drawCut();                           // (the 2D panel stays open, empty)
  updateSectionBar();
}

export function select(id, tell) {
  if (state.waiting !== null) { state.waiting = null; $('cutMsg').textContent = ''; }
  state.selected = id !== null && sections.has(id) ? id : null;
  $('picked').textContent = state.selected === null ? '' : 'Section ' + sections.get(state.selected).label;
  // (stepping keeps the zoom; the previous cut stays until the new one arrives: when aligned, it is of the same window)
  layout();
  applyVisibility();
  if (state.selected !== null) refreshCut(); else drawCut();
  if (state.editOK) askState();
  onSectionSelected();
  updateSectionBar();
  if (tell && state.selected !== null)
    fetch('select', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ id: state.selected }) });
}

export function neighbour(id, delta) {           // the section `delta` steps from `id` in the stack, or null (also if not loaded)
  const list = sliderSteps(), i = list.indexOf(id), n = i < 0 ? null : list[i + delta] ?? null;
  return n !== null && sections.has(n) ? n : null;
}

export function step(delta) {                    // the previous / next section in the stack (loaded or not yet)
  const list = sliderSteps();
  if (!list.length) return;
  const at = state.waiting ?? state.selected, i = at === null ? -1 : list.indexOf(at);
  const j = i < 0 ? 0 : Math.max(0, Math.min(list.length - 1, i + delta));
  if (list[j] !== at) goTo(list[j]);
}

export function setView(kind) {
  const d = radius * 2.6;
  const dirs = { side: [-1, 0, 0], top: [0, -1, 0.0001], front: [0, 0, -1], oblique: [0.75, -0.45, -0.55] };
  const v = new THREE.Vector3(...dirs[kind]).normalize().multiplyScalar(d);
  camera.position.copy(center).add(v);
  controls.target.copy(center);
  controls.maxDistance = d;                      // (a zoom out stops at the starting distance)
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

// drawing: at most once per animation frame, only when something changed
let pending = false;
export function draw() { if (!pending) { pending = true; requestAnimationFrame(frame); } }
function frame() { pending = false; if (controls.update()) draw(); renderer.render(scene, camera); updateScale(); }
function updateScale() {                         // um per pixel where the camera looks (the orbit centre): a perspective view has no one scale
  const h = host.clientHeight, d = camera.position.distanceTo(controls.target);
  setScaleBar($('scale3d'), h > 0 ? 2 * d * Math.tan(THREE.MathUtils.degToRad(camera.fov / 2)) / h : 0);
}
controls.addEventListener('change', draw);
export function resize() {
  const w = host.clientWidth, h = host.clientHeight; renderer.setSize(w, h); camera.aspect = w / h;
  camera.updateProjectionMatrix(); draw();
  if (document.body.classList.contains('split')) drawCut();
}

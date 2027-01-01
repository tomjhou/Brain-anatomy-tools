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
import { noteSectionImage } from './tone.js';
import { sagittalLabel, moveCut, brainChanged } from './sagittal.js';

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

// the brain's extent (atlas um): the shell's, or the CCF's box while there is none
export function brainBox() {
  if (!shell) return { min: { x: 0, y: 0, z: 0 }, max: { x: 11400, y: 8000, z: 13200 } };
  if (!shell.geometry.boundingBox) shell.geometry.computeBoundingBox();
  return shell.geometry.boundingBox;
}

async function loadShell(info) {
  shellTops.clear();                             // (the arrows' heights: from this brain)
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
  brainChanged();
}

// a line drawn shifted on screen by whole device pixels (dx right, dy down), whatever the zoom
const lineViewport = new THREE.Vector4();
function shiftedLine(dx, dy) {
  const m = new THREE.ShaderMaterial({
    uniforms: { color: { value: new THREE.Color(0xffd166) }, shift: { value: new THREE.Vector2(dx, -dy) },
                size: { value: new THREE.Vector2(1, 1) } },
    vertexShader: `uniform vec2 shift; uniform vec2 size;
      void main() { vec4 p = projectionMatrix * modelViewMatrix * vec4(position, 1.0);
                    p.xy += 2.0 * shift / size * p.w; gl_Position = p; }`,
    fragmentShader: 'uniform vec3 color; void main() { gl_FragColor = vec4(color, 1.0); }' });
  return m;
}
function sizeShifted(l, r) { r.getCurrentViewport(lineViewport); l.material.uniforms.size.value.set(lineViewport.z, lineViewport.w); }

export function disposeSection(s) {
  scene.remove(s.mesh); s.mesh.material.map?.dispose(); s.mesh.material.dispose(); s.over.material.dispose();
  if (s.edge.geometry !== frameGeometry) s.edge.geometry.dispose();
  for (const l of s.edge.userData.thick || []) l.material.dispose();
}
function clearSections() { for (const s of sections.values()) disposeSection(s); sections.clear(); }

const SELECTED_SHOW = 0.5;           // how much the selected section shows through the sections in front of it (1: on top of them)
const texUrl = id => 'tex/' + id + '.png?' + Date.now();
// (tex: its picture already loaded, as addSections does for a section shown already; else it is loaded here)
export function addSection(info, order, tex = null) {
  const material = new THREE.MeshBasicMaterial({ side: THREE.DoubleSide, transparent: true, alphaTest: 0.5,
                                                 opacity: 1, depthWrite: true });
  const entry = { label: info.label, aspect: info.aspect || 1, image: null, box: [0, 0, 1, 1], outline: info.outline || [] };
  const o = info.outline || [];                  // (Fit frames the section's outline, not the whole canvas)
  if (o.length >= 6) {
    const xs = o.filter((_, i) => i % 2 === 0), ys = o.filter((_, i) => i % 2 === 1);
    entry.box = [Math.min(...xs), Math.min(...ys), Math.max(...xs), Math.max(...ys)];
  }
  // (a picture that fails to come is asked for again a few times: once missing, the section stayed a white square for good)
  let tries = 0;
  const useTexture = t => { t.colorSpace = THREE.SRGBColorSpace;
    t.anisotropy = renderer.capabilities.getMaxAnisotropy(); material.map = t; material.needsUpdate = true;
    over.material.map = t; over.material.needsUpdate = true;
    entry.image = t.image; entry.shown = shownEdge(t.image); if (anchorIds.has(info.id)) placeAnchorArrows();
    noteSectionImage(t.image); if (info.id === state.selected || state.sagittal) drawCut(); draw(); };
  const loadTexture = () => loader.load(texUrl(info.id), useTexture, undefined, () => {
    if (++tries <= 6 && sections.get(info.id) === entry) setTimeout(loadTexture, 300 * tries);
    else if (sections.get(info.id) === entry) console.warn('No picture came for section', info.label);
  });
  if (!tex) loadTexture();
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
  // (a selected anchor's outline twice as thick: WebGL draws lines 1 pixel wide whatever the width asked, so the same
  // outline again, shifted by one screen pixel right, down, and both)
  edge.userData.thick = [[1, 0], [0, 1], [1, 1]].map(([dx, dy]) => {
    const l = new THREE.LineLoop(edge.geometry, shiftedLine(dx, dy)); l.visible = false; l.onBeforeRender = r => sizeShifted(l, r); edge.add(l); return l;
  });
  // the selected section once more, half see-through, after the others: what is in front of it veils it only half as much
  const over = new THREE.Mesh(quad, new THREE.MeshBasicMaterial({ side: THREE.DoubleSide, transparent: true, alphaTest: 0.5,
                                                                   opacity: SELECTED_SHOW, depthWrite: false }));
  over.renderOrder = 1; over.visible = false;
  mesh.add(over);
  scene.add(mesh);
  Object.assign(entry, { mesh, edge, over, order });
  sections.set(info.id, entry);
  if (tex) useTexture(tex);
}

// ---- anchors: an orange arrow above each anchor section, on the atlas's midline in the section's own plane, pointing
// down (ventral) at the top of the atlas brain in that plane (the highest point of the brain's slice there), or of the
// tissue where that is higher (a section moved dorsally, which would hide it; lower, as with a tear or a missing edge, the
// tissue's is not used). Placed again whenever the anchors change (edit.js's 'editstate') or a section
// moves (main.js calls placeAnchorArrows after 'matrices' and 'add').
const MIDLINE_X = 5687.5;                        // (um: atlas_alignment.ATLAS_CENTRE_UM's ML)
const ARROW = { gap: 200, shaft: 330, head: 210, shaftR: 45, headR: 120, color: 0xff8c1a };
// (shaded, so that they look solid: lit by a light at the camera, a little from above, and an even fill; the rest of the
// scene's materials are unlit, so these lights touch only the arrows)
const arrowMaterial = new THREE.MeshLambertMaterial({ color: ARROW.color, emissive: 0x3a1800 });
const arrowHoverMaterial = new THREE.MeshLambertMaterial({ color: 0xffc27a, emissive: 0x8a4a10 });   // (under the pointer)
const shaftGeom = new THREE.CylinderGeometry(ARROW.shaftR, ARROW.shaftR, ARROW.shaft, 24);
const headGeom = new THREE.ConeGeometry(ARROW.headR, ARROW.head, 32);
scene.add(new THREE.AmbientLight(0xffffff, 0.55));
const arrowLight = new THREE.DirectionalLight(0xffffff, 1.6);
arrowLight.position.set(0.5, 1, 1);             // (in the camera's frame: from above the eye, a little to the right,
arrowLight.target.position.set(0, 0, -1);       //  shining into the view; both move with the camera)
camera.add(arrowLight, arrowLight.target);
scene.add(camera);
const arrows = new Map();                        // section id -> its arrow (a Group)
let hoverArrow = null;                           // (the arrow under the pointer, or its section's: brightened)
let anchorIds = new Set();
export const isAnchorId = id => id !== null && id !== undefined && anchorIds.has(String(id));   // (view2d.js: the mode badge)
// a click on an arrow selects its section: each has an unseen, fatter cylinder around it to click (the arrow itself is thin)
const ARROW_HIT_R = 2.2 * ARROW.headR;
const hitGeom = new THREE.CylinderGeometry(ARROW_HIT_R, ARROW_HIT_R, ARROW.shaft + ARROW.head, 12);
const hitMaterial = new THREE.MeshBasicMaterial({ visible: false });     // (not drawn; the raycaster still finds it)
function makeArrow() {                           // (pointing along +y, its tip at the origin; the group is turned to point down)
  const g = new THREE.Group();
  const shaft = new THREE.Mesh(shaftGeom, arrowMaterial), head = new THREE.Mesh(headGeom, arrowMaterial);
  head.position.y = -ARROW.head / 2;             // (a cone points along +y: its point at the origin, the tip)
  shaft.position.y = -ARROW.head - ARROW.shaft / 2;
  const hit = new THREE.Mesh(hitGeom, hitMaterial);
  hit.position.y = -(ARROW.shaft + ARROW.head) / 2;
  hit.userData.arrowHit = true;
  g.add(shaft, head, hit);
  g.renderOrder = 11;
  scene.add(g);
  return g;
}
// The most dorsal point (smallest y) where the plane through e's origin, spanned by its s and t axes, cuts the brain
// shell; Infinity: no shell, or no cut. Kept per plane (the arrows are placed again on every move of any section).
const shellTops = new Map();
function shellTop(e) {
  if (!shell) return Infinity;
  const n = new THREE.Vector3(e[0], e[1], e[2]).cross(new THREE.Vector3(e[4], e[5], e[6]));
  if (n.lengthSq() < 1e-18) return Infinity;
  n.normalize();
  const c = n.x * e[12] + n.y * e[13] + n.z * e[14];
  const key = [n.x, n.y, n.z].map(v => v.toFixed(5)).join(',') + '|' + c.toFixed(2);
  if (shellTops.has(key)) return shellTops.get(key);
  const v = shell.geometry.attributes.position.array, f = shell.geometry.index.array;
  const nv = v.length / 3, d = new Float32Array(nv);
  for (let i = 0; i < nv; i++) d[i] = n.x * v[3 * i] + n.y * v[3 * i + 1] + n.z * v[3 * i + 2] - c;
  let top = Infinity;
  const edge = (a, b) => {                       // (the y where the plane crosses edge a-b, if it does)
    const da = d[a], db = d[b];
    if ((da > 0) === (db > 0)) return;
    const y = v[3 * a + 1] + (v[3 * b + 1] - v[3 * a + 1]) * (da / (da - db));
    if (y < top) top = y;
  };
  for (let i = 0; i < f.length; i += 3) {
    const a = f[i], b = f[i + 1], k = f[i + 2];
    edge(a, b); edge(b, k); edge(k, a);
  }
  if (shellTops.size > 500) shellTops.clear();
  shellTops.set(key, top);
  return top;
}

// The upper and lower edges of what a section's picture shows (is not see-through), as [s, t, s, t, ...], or null: its outline
// if it has one, else what is not black (a JPX opened by itself has no outlines). Lone specks are left out.
function shownEdge(img) {
  if (!img || !img.width) return null;
  const n = 128, c = document.createElement('canvas'), out = [];
  c.width = c.height = n;
  const ctx = c.getContext('2d', { willReadFrequently: true });
  ctx.drawImage(img, 0, 0, n, n);
  const d = ctx.getImageData(0, 0, n, n).data;
  const on = (x, y) => x >= 0 && y >= 0 && x < n && y < n && d[4 * (y * n + x) + 3] > 127;
  const solid = (x, y) => {
    if (!on(x, y)) return false;
    let k = -1;                                  // (its neighbours, not itself)
    for (let j = -1; j < 2; j++) for (let i = -1; i < 2; i++) if (on(x + i, y + j)) k++;
    return k >= 4;
  };
  for (let x = 0; x < n; x++) {
    let a = 0, b = n - 1;
    while (a < n && !solid(x, a)) a++;
    if (a === n) continue;
    while (!solid(x, b)) b--;
    for (const u of [x / n, (x + 1) / n]) out.push(u, a / n, u, (b + 1) / n);
  }
  return out.length ? out : null;
}
export function placeAnchorArrows() {
  for (const [id, g] of arrows) if (!anchorIds.has(id) || !sections.has(id)) {
    if (hoverArrow === g) { hoverArrow = null; renderer.domElement.style.cursor = ''; }
    scene.remove(g); arrows.delete(id);
  }
  for (const id of anchorIds) {
    const s = sections.get(id);
    if (!s) continue;
    const e = s.mesh.matrix.elements;            // (texture (s, t) -> atlas: x = e0 s + e4 t + e12, and so on)
    if (Math.abs(e[0]) < 1e-9) continue;
    // the midline in the picture: s(t) such that x = MIDLINE_X; along it, the atlas point and its direction as t grows
    const sOf = t => (MIDLINE_X - e[12] - e[4] * t) / e[0];
    const at = t => { const u = sOf(t); return new THREE.Vector3(e[0] * u + e[4] * t + e[12], e[1] * u + e[5] * t + e[13], e[2] * u + e[6] * t + e[14]); };
    const p0 = at(0), dir = at(1).sub(p0).normalize();
    if (dir.y < 0) dir.negate();                 // (pointing ventral: +y)
    // the top of the atlas brain in the section's plane, or of the tissue if higher (what its picture shows; its outline until that is in): the smallest y
    let top = shellTop(e);
    const o = s.shown || s.outline;
    for (let i = 0; i + 1 < o.length; i += 2) top = Math.min(top, e[1] * o[i] + e[5] * o[i + 1] + e[13]);
    if (!isFinite(top)) top = Math.min(p0.y, at(1).y);
    const k = Math.abs(dir.y) > 1e-6 ? (top - ARROW.gap - p0.y) / dir.y : 0;   // (the tip: just above the tissue)
    const tip = p0.clone().addScaledVector(dir, k);
    const g = arrows.get(id) || makeArrow();
    arrows.set(id, g);
    g.position.copy(tip);
    g.quaternion.setFromUnitVectors(new THREE.Vector3(0, 1, 0), dir);
  }
  draw();
}
window.addEventListener('editstate', e => {
  const ids = new Set(((e.detail && e.detail.anchor_ids) || []).map(([, id]) => String(id)));
  if (ids.size === anchorIds.size && [...ids].every(i => anchorIds.has(i))) return;
  anchorIds = ids;
  placeAnchorArrows();
  drawSliderTicks();                             // (the section slider's orange ticks)
  updateSectionBar();                            // (its thumb: orange on an anchor)
  applyVisibility();                             // (the selected section's outline: amber and thicker on an anchor, else blue)
  drawCut();                                     // (the 2D bar's mode badge: an anchor carries its neighbours)
  if (state.selected !== null) refreshCut();     // (the brain's outline there, where the server draws it)
});

// sections sent (the server's "add") while loadScene waits for scene.json and the brain: newer than its list, so added
// again after it clears the sections (else one read just then, e.g. early on with the pictures cached, is lost for good)
let lateAdds = null, loadSeq = 0;
// A section already shown that comes again (new channel levels re-send every section, and other edits) keeps its old
// picture until the new one has loaded, then is swapped: replaced at once, it showed as a white square meanwhile (user,
// 2026-12-07). after(): called once such a late swap is done (main.js: what it does after an 'add').
const texLoads = new Map();                      // section id -> the number of the newest picture asked for it
function replaceSection(info, tex = null) {
  const old = sections.get(info.id);
  if (old) { disposeSection(old); sections.delete(info.id); }
  addSection(info, info.order, tex);
}
export function addSections(infos, after = null) {
  for (const info of infos) {
    if (lateAdds) lateAdds.set(info.id, info);
    const old = sections.get(info.id);
    if (!old || !old.mesh.material.map) { texLoads.delete(info.id); replaceSection(info); continue; }
    const n = (texLoads.get(info.id) || 0) + 1;
    texLoads.set(info.id, n);
    const done = tex => {
      if (texLoads.get(info.id) !== n) { tex?.dispose(); return; }        // (a newer one asked for since: it does it)
      texLoads.delete(info.id);
      replaceSection(info, tex);
      if (state.waiting === info.id) select(info.id, true);
      if (after) after();
    };
    loader.load(texUrl(info.id), done, undefined, () => done(null));     // (failed: replaced anyway, and retried as before)
  }
  if (state.waiting !== null && infos.some(info => info.id === state.waiting)) select(state.waiting, true);   // (stepped to before it came)
}

// another atlas chosen in Settings: its brain (and the atlas-aligned view's window, which follows the brain); the sections stay
export async function reloadShell() {
  const data = await (await fetch('scene.json', { cache: 'no-store' })).json();
  await loadShell(data.shell);
  state.planeFrame = data.frame;
  applyVisibility(); placeAnchorArrows(); draw();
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
  placeAnchorArrows();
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

// a section pointed at (under the pointer in 3D: what a click would select; or an anchor's row in B): drawn a little
// brighter, with a pale outline, well short of the selected section's full picture and yellow outline
let hoverId = null;
const HOVER_SHOW = 0.3;                          // (its veil-piercing copy: fainter than the selected section's)
export function setHoverSection(id) {
  if (id === hoverId) return;
  hoverId = id; applyVisibility();
}
// The selected section's highlight in 3D (full picture, outline, atlas borders) can be put away by a click outside the brain:
// it is then drawn as any other section. It stays selected, its 2D view open; selecting a section (this one too), or a
// click on it in the 2D view (view2d.js), brings it back.
let highlightOn = true;
export function showHighlight() { if (!highlightOn) { highlightOn = true; applyVisibility(); } }
export function applyVisibility() {
  const every = +$('every').value;
  const only = $('only').checked && state.selected !== null;
  const sag = state.sagittal;                         // (the sagittal view: the selected section only framed, not drawn over the plane)
  const op = (+$('secOp').value / 100) ** 2;          // (the slider is the square root: finer steps where it is faint)
  $('everyN').textContent = every;
  for (const [id, s] of sections) {
    const isSel = highlightOn && id === state.selected, isHov = !isSel && id === hoverId;
    // (at 0 only the selected section is drawn: the brain on its own)
    s.mesh.visible = isHov || (only ? id === state.selected : op === 0 ? isSel : (isSel || s.order % every === 0));
    s.mesh.material.opacity = isSel && !sag ? 1 : isHov ? Math.max(0.35, op + (1 - op) * 0.4) : op;
    s.mesh.material.alphaTest = op < 1 && !(isSel && !sag) ? 0.01 : 0.5;
    s.mesh.material.depthWrite = isSel && !sag || op >= 1;
    s.mesh.material.needsUpdate = true;
    s.over.visible = isSel && !sag || isHov;
    s.over.material.opacity = isSel ? SELECTED_SHOW : HOVER_SHOW;
    s.edge.visible = isSel || isHov;
    const anchor = anchorIds.has(String(id));         // (an anchor amber, any other section blue; hovered: dimmer)
    s.edge.material.color.setHex(anchor ? (isSel ? 0xffd166 : 0xb8964a) : isSel ? 0x5b9bff : 0x4a72b8);
    for (const l of s.edge.userData.thick) l.visible = isSel && anchor;   // (an anchor: twice as thick)
  }
  shellMaterial.uniforms.opacity.value = +$('brainOp').value / 100;
  shell && (shell.visible = shellMaterial.uniforms.opacity.value > 0);
  borders.visible = $('borders3d').checked && (sag || highlightOn && state.selected !== null) && $('level').value !== 'off' &&
                    (gpu.ready || !!borders.material.map && !sag);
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
  slider.classList.toggle('onAnchor', isAnchorId(at));      // (an orange thumb on an anchor)
  if (state.waiting !== null) $('secSliderLabel').textContent = `Section ${slotName(state.waiting)} (not in yet)`;
  else if (i >= 0) $('secSliderLabel').textContent = `Section ${shortLabel(sections.get(state.selected).label)}`;
  else if (state.selected === null) $('secSliderLabel').textContent = '';
  if (state.sagittal) sagittalLabel();
  drawSliderTicks();
}
// Ticks under the slider's track at each step's thumb centre (as level.js's chart lines up with them): blue for a section,
// orange for an anchor (drawn last, longer, so that one shows among dense blue ones, and past the thumb's edge); a section
// not in yet, dimmer. (The canvas reaches 3 px above and below the slider, for the anchors' ticks.)
const TICK_THUMB = 7;                            // (half the thumb: its centre's first and last places)
let ticksKey = '';
let staleIds = new Set();                        // (sections whose pieces Step 4 moved after their transforms were made: red ticks)
export function setStaleSections(ids) { staleIds = new Set(ids.map(String)); ticksKey = ''; drawSliderTicks(); }
export function drawSliderTicks() {
  const c = $('secTicks'), list = sliderSteps();
  const r = c.getBoundingClientRect(), dpr = window.devicePixelRatio || 1;
  const key = [r.width, r.height, dpr, list.length, [...anchorIds].join(','), sections.size, [...staleIds].join(',')].join('|');
  if (key === ticksKey) return;                  // (nothing changed: e.g. only the selection moved)
  ticksKey = key;
  c.width = Math.round(r.width * dpr); c.height = Math.round(r.height * dpr);
  const g = c.getContext('2d');
  g.setTransform(dpr, 0, 0, dpr, 0, 0);
  g.clearRect(0, 0, r.width, r.height);
  if (list.length < 2) return;
  const x0 = TICK_THUMB, x1 = r.width - TICK_THUMB, mid = r.height / 2;
  const x = i => Math.round((x0 + (x1 - x0) * i / (list.length - 1)) * dpr) / dpr + 0.5 / dpr;
  g.lineWidth = 1;
  g.strokeStyle = '#4f8cff';
  g.beginPath();
  list.forEach((id, i) => { if (sections.has(id) && !anchorIds.has(String(id))) { g.moveTo(x(i), mid + 3); g.lineTo(x(i), mid + 7); } });
  g.stroke();
  g.strokeStyle = 'rgba(79, 140, 255, 0.35)';    // (not in yet)
  g.beginPath();
  list.forEach((id, i) => { if (!sections.has(id)) { g.moveTo(x(i), mid + 3); g.lineTo(x(i), mid + 6); } });
  g.stroke();
  if (staleIds.size) {                           // (pieces moved in Step 4 since their transforms: red, below the track)
    g.strokeStyle = '#ff4d4d'; g.lineWidth = 3;
    g.beginPath();
    list.forEach((id, i) => { if (staleIds.has(String(id))) { g.moveTo(x(i), mid + 3); g.lineTo(x(i), mid + 9); } });
    g.stroke();
  }
  g.strokeStyle = '#ff9a2e'; g.lineWidth = 2;
  g.beginPath();
  list.forEach((id, i) => { if (anchorIds.has(String(id))) { g.moveTo(x(i), mid - 8); g.lineTo(x(i), mid + 8.5); } });
  g.stroke();
}
window.addEventListener('resize', drawSliderTicks);
// (the slider is for the mouse only, user 2026-12-07: out of the Tab order, focus handed back once a click or drag ends,
// and none of its own keys (they jumped several sections, Page Up the other way): keys go on to main.js's, as elsewhere)
$('secSlider').addEventListener('keydown', e => e.preventDefault());
for (const ev of ['pointerup', 'change']) $('secSlider').addEventListener(ev, () => $('secSlider').blur());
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
  $('twodName').textContent = `Section ${slotName(id)}`;
  $('cutMsg').textContent = `Section ${slotName(id)} isn't loaded yet: it is shown here when it comes.`;
  layout(); drawCut();                           // (the 2D panel stays open, empty)
  updateSectionBar();
}

export function select(id, tell) {
  if (state.waiting !== null) { state.waiting = null; $('cutMsg').textContent = ''; }
  state.selected = id !== null && sections.has(id) ? id : null;
  highlightOn = true;
  $('picked').textContent = state.selected === null ? '' : 'Section ' + sections.get(state.selected).label;
  // (stepping keeps the zoom; the previous cut stays until the new one arrives: when aligned, it is of the same window)
  layout();
  applyVisibility();
  if (state.selected !== null) refreshCut(); else drawCut();
  if (state.editOK) askState();
  onSectionSelected();
  updateSectionBar();
  window.dispatchEvent(new Event('sectionselected'));      // (edit.js: B's row of that anchor highlighted)
  if (tell && state.selected !== null) {
    told.push([state.selected, performance.now()]);
    fetch('select', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ id: state.selected }) });
  }
}
// The Section Assembler's aligner follows a section chosen here, and says which section it now shows ('select' events): for
// one chosen here a moment ago that is only the echo. While the slider is dragged fast, the echoes of the sections passed over
// come back after it has moved on, and followed they would pull the view back to them (it jumped back and forth). So an echo of a
// section told in the last ECHO_MS that is not the latest one told is ignored; a section chosen in the aligner itself is followed.
const ECHO_MS = 2000;
let told = [];                                   // [[id, time told]], the newest last
export function selectFromServer(id) {
  const now = performance.now();
  told = told.filter(([, t]) => now - t < ECHO_MS);
  if (id !== null && told.length && told.some(([i]) => i === id) && id !== told[told.length - 1][0]) return;   // (a stale echo)
  if (id === state.selected) return;             // (the echo of the latest: already shown)
  select(id, false);
}

export function neighbour(id, delta) {           // the section `delta` steps from `id` in the stack, or null (also if not loaded)
  const list = sliderSteps(), i = list.indexOf(id), n = i < 0 ? null : list[i + delta] ?? null;
  return n !== null && sections.has(n) ? n : null;
}

export function step(delta) {                    // the previous / next section in the stack (loaded or not yet)
  if (state.sagittal) { moveCut(delta); return; }                  // (the sagittal view: the cut's next place)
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
  // (a zoom out stops at twice the starting distance: room to bring the brain out from behind the panels and the chart)
  controls.maxDistance = 2 * d;
  controls.update(); draw();
}

// The view glides on after a drag (damping). A click while it glides stops it where it is, and does nothing else (the
// section under the pointer, passing by, is not selected); a click on a still view picks a section, as before.
// Gliding means moving visibly: OrbitControls goes on reporting changes for seconds after the view looks still (it stops
// only below 0.001 um a frame, and the camera is tens of thousands of um away), and a click then, taken for one stopping the
// glide, did nothing. So only motion of the picture over GLIDE_PX a frame counts, and below it the glide is ended there
// (setting: frame), which also spares those seconds of redrawing.
const GLIDE_PX = 0.02;
let lastMove = 0, dragging = false, stopClick = false, settle = false;
const lastPos = camera.position.clone();
controls.addEventListener('change', () => {
  // (how far the picture moved, in pixels at the orbit centre: the camera's own movement covers turning, panning and zoom)
  const d = camera.position.distanceTo(controls.target);
  const umPerPx = 2 * d * Math.tan(THREE.MathUtils.degToRad(camera.fov / 2)) / Math.max(1, host.clientHeight);
  const px = camera.position.distanceTo(lastPos) / Math.max(1e-9, umPerPx);
  lastPos.copy(camera.position);
  if (dragging || px > GLIDE_PX) lastMove = performance.now();
  else settle = true;
});
controls.addEventListener('start', () => { dragging = true; });
controls.addEventListener('end', () => { dragging = false; });
function stopGlide() {
  // (OrbitControls keeps the glide's remaining motion to itself: an update without damping uses it up and clears it, and
  // the camera is then put back where it was, so the view stops still instead of jumping ahead)
  const pos = camera.position.clone(), quat = camera.quaternion.clone(), target = controls.target.clone();
  controls.enableDamping = false; controls.update(); controls.enableDamping = true;
  camera.position.copy(pos); camera.quaternion.copy(quat); controls.target.copy(target);
  controls.update(); draw();
}
// (capture: before OrbitControls' own pointerdown, which starts a drag and would make it look still moving)
renderer.domElement.addEventListener('pointerdown', e => {
  stopClick = e.button === 0 && !dragging && performance.now() - lastMove < 120;
  if (stopClick) stopGlide();
}, { capture: true });

// clicks (not drags) pick a section; an anchor's arrow picks its section
const ray = new THREE.Raycaster(), pointer = new THREE.Vector2();
let downAt = null;
function aimRay(e) {
  const r = renderer.domElement.getBoundingClientRect();
  pointer.set(((e.clientX - r.left) / r.width) * 2 - 1, -((e.clientY - r.top) / r.height) * 2 + 1);
  ray.setFromCamera(pointer, camera);
}
function arrowUnder() {                          // the arrow (Group) under the aimed ray, or null
  const h = ray.intersectObjects([...arrows.values()], true).find(h => h.object.userData.arrowHit);
  return h ? h.object.parent : null;
}
// what a click here would select (the aimed ray): an anchor's arrow first (drawn over the sections), else the nearest
// shown section where it is not see-through; or null
function pickHere() {
  const g = arrowUnder();
  if (g) {
    const id = [...arrows].find(([, a]) => a === g)?.[0];
    if (id !== undefined && sections.has(id)) return id;
  }
  const hits = ray.intersectObjects([...sections.values()].filter(s => s.mesh.visible).map(s => s.mesh), false)
    .filter(h => { const map = h.object.material.map; return !map || alphaAt(map, h.uv) > 0.5; });
  return hits.length ? hits[0].object.userData.id : null;
}
// whether the aimed ray misses the brain altogether (its surface, shown or not; without one, its box). Both faces of the
// surface count: the eye may be inside it
const surfaceMaterial = new THREE.MeshBasicMaterial({ side: THREE.DoubleSide });
function outsideBrain() {
  if (shell) return !ray.intersectObject(new THREE.Mesh(shell.geometry, surfaceMaterial), false).length;
  const b = brainBox();
  return !ray.ray.intersectsBox(new THREE.Box3(new THREE.Vector3(b.min.x, b.min.y, b.min.z), new THREE.Vector3(b.max.x, b.max.y, b.max.z)));
}
// an arrow brightens
function setHoverArrow(g) {
  if (g === hoverArrow) return;
  for (const a of [hoverArrow, g]) if (a) for (const m of a.children) if (!m.userData.arrowHit)
    m.material = a === g ? arrowHoverMaterial : arrowMaterial;
  hoverArrow = g;
  draw();
}
// Hover: the section a click would select brightens (setHoverSection), and its arrow if it is an anchor; the pointer
// becomes a hand. Not while dragging; worked out at most once a frame (a section's see-through test reads its picture)
let hoverEvent = null;
function hoverAt(id) {
  setHoverSection(id);
  setHoverArrow(id !== null ? arrows.get(id) || null : null);
  renderer.domElement.style.cursor = id !== null ? 'pointer' : '';
}
renderer.domElement.addEventListener('pointermove', e => {
  if (e.buttons) { if (hoverId !== null || hoverArrow) hoverAt(null); return; }
  if (!hoverEvent) requestAnimationFrame(() => {
    const ev = hoverEvent; hoverEvent = null;
    if (!ev) return;
    aimRay(ev); hoverAt(pickHere());
  });
  hoverEvent = e;
});
renderer.domElement.addEventListener('pointerleave', () => { hoverEvent = null; hoverAt(null); });
renderer.domElement.addEventListener('pointerdown', e => { downAt = [e.clientX, e.clientY]; });
renderer.domElement.addEventListener('pointerup', e => {
  if (!downAt || Math.hypot(e.clientX - downAt[0], e.clientY - downAt[1]) > 4 || e.button !== 0) return;
  if (stopClick) { stopClick = false; return; }  // (that click stopped the glide)
  aimRay(e);
  const id = pickHere();
  // (a click beside every section never deselects: that closed the 2D view by accident; its ✕ closes it. Outside the brain
  // altogether it only puts the highlight away)
  if (id !== null) select(id, true);
  else if (highlightOn && state.selected !== null && !arrowUnder() && outsideBrain()) { highlightOn = false; applyVisibility(); }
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
function frame() {
  pending = false;
  if (controls.update()) {
    if (settle && !dragging) { settle = false; stopGlide(); return; }   // (the glide no longer shows: ended; stopGlide draws)
    draw();
  } else settle = false;
  renderer.render(scene, camera); updateScale();
}
function updateScale() {                         // um per pixel where the camera looks (the orbit centre): a perspective view has no one scale
  const h = host.clientHeight, d = camera.position.distanceTo(controls.target);
  setScaleBar($('scale3d'), h > 0 ? 2 * d * Math.tan(THREE.MathUtils.degToRad(camera.fov / 2)) / h : 0);
}
controls.addEventListener('change', draw);
export function resize() {
  const w = host.clientWidth, h = host.clientHeight; renderer.setSize(w, h); camera.aspect = w / h;
  shiftForPanel();
  if (document.body.classList.contains('split')) drawCut();
}
// while any of the panel's sections (A, B, C) is open, the picture is drawn shifted right by half the panel's width, so the
// brain sits in the middle of what the panel leaves uncovered (all folded: centred as usual); the orbit centre stays the
// brain's centre, so turning it still turns it in place
function shiftForPanel() {
  const w = host.clientWidth, h = host.clientHeight;
  const open = [...document.querySelectorAll('#panel .fold')].some(f => f.open);
  const p = $('panel').getBoundingClientRect(), left = host.getBoundingClientRect().left;
  const shift = open ? Math.max(0, Math.min(w / 4, (p.right - left) / 2)) : 0;
  if (w > 0 && h > 0) camera.setViewOffset(w, h, -shift, 0, w, h);
  camera.updateProjectionMatrix(); draw();
}
document.querySelectorAll('#panel .fold').forEach(f => f.addEventListener('toggle', shiftForPanel));

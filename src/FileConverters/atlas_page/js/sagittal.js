// The ribbon views (A: View > 2D view > Sagittal or Horizontal; state.ribbons says which): the 2D panel shows the brain from the
// side, cut at one left-right place, or from above, cut at one height, put together from the coronal sections. A section is only some 40 um thick, so strictly it would show there as a hair line
// with nothing between it and the next. Instead a ribbon of its picture is drawn at its place along the brain, as a slat of a
// venetian blind turned to face you: the strip of the section within half the ribbon's width to either side of the cut.
//
//   Sagittal: across the view: atlas z (anterior left, posterior right); down it: atlas y (dorsal up); um.
//   WITHIN a ribbon, across is left-right instead (atlas x, as the coronal view shows it), at the same scale; its middle line
//   is the cut itself, where the atlas's borders (cut along the sagittal plane) belong to it exactly.
//   Horizontal: across the view: atlas x (as the coronal view shows it); down it: atlas z (anterior up). WITHIN a ribbon, which
//   lies across the view, down is dorsal-ventral instead (atlas y, dorsal up).
//
// Both are drawn by the same code: a ribbon runs ALONG one atlas axis (y; x), and ACROSS it are z, from section to section, and,
// within it, the axis that is cut (x; y). KINDS has what differs.
//
// The shown markers' kept cells are drawn in the ribbons, each where it is on the section's picture (detect.js drawRibbonCells).
// D stays open here, to show and hide markers; cells are edited in the coronal view.
//
// The sections stay as the registration places them (nothing is edited here). The section bar's slider is the cut's place,
// smooth; the 3D view shows the plane, with the atlas's borders on it.
import * as THREE from 'three';
import { $, state, levelOpen } from './state.js';
import { scene, sections, sliderSteps, brainBox, applyVisibility, updateSectionBar, select, draw, isAnchorId } from './scene3d.js';
import { gpu, drawGpuPlane, regionAtlas, placeGpuBorders, hideGpuCut } from './gpucut.js';
import { drawCut, refreshCut, layout, showWhere } from './view2d.js';
import { setScaleBar } from './scalebar.js';
import { outlineDark } from './tone.js';
import { hasFrameTiles } from './tiles.js';
import { drawRibbonCells, stopAdding, forgetCellSelection } from './detect.js';
import { ribbonLevel, overviewLevel, drawRibbonTiles, wantRibbons, newDrawing } from './ribbons.js';

const MIDLINE = 5700;                            // (um: as detect_session.MIDLINE_UM; atlas x above it is the left hemisphere)
const STEP = 25, BIG_STEP = 250;                 // (um: the atlas's voxel; Shift with an arrow key)
const SHARPER_FROM = 1.8;                        // (zoomed in this much from the whole brain: every section in view is read whole from the JPX, so
                                                 // not for the view it opens with, which would read all of it)
const maxK = () => hasFrameTiles() ? 8 : 2;      // (screen pixels per um at the closest: without the JPX's frames the pictures have some 20 um a pixel)
const WIDTH_KEY = 'atlas3d.ribbonWidth';
const mm = um => (um / 1000).toFixed(3).replace(/0$/, '');
// cut, along: the atlas axes (0: x, 1: y); at: the cut's place, um (null: not chosen yet, the brain's middle); zero: the slider's 0;
// point: a place along and across the ribbons -> the view's [right, down]; plane: that view -> atlas um, for a cut at c
const KINDS = {
  sagittal: {
    name: 'Sagittal', button: 'viewSagittal', cut: 0, along: 1, at: MIDLINE, zero: MIDLINE,
    point: (along, across) => [across, along],
    plane: c => new THREE.Matrix4().set(0, 0, 0, c, 0, 1, 0, 0, 1, 0, 0, 0, 0, 0, 0, 1),
    text: c => Math.abs(c - MIDLINE) < 0.5 ? 'Midline' : `${mm(Math.abs(c - MIDLINE))} mm ${c > MIDLINE ? 'left' : 'right'}`,
    slider: 'Where the sagittal view cuts the brain, left-right. (Left and right are the brain\u2019s, as in the cells\u2019 lists; right on this slider is right in the coronal view)',
    width: 'Across a ribbon you see left-right, as in the coronal view; its middle line is the cut',
  },
  horizontal: {
    name: 'Horizontal', button: 'viewHorizontal', cut: 1, along: 0, at: null, zero: 0,
    point: (along, across) => [along, across],
    plane: c => new THREE.Matrix4().set(1, 0, 0, 0, 0, 0, 0, c, 0, 1, 0, 0, 0, 0, 0, 1),
    text: c => `DV ${mm(c)} mm`,
    slider: 'How far down the horizontal view cuts the brain (the atlas\u2019s DV, as shown where you point: dorsal is left on this slider, ventral right)',
    width: 'Down a ribbon you see dorsal-ventral, as in the coronal view; its middle line is the cut',
  },
};
for (const K of Object.values(KINDS)) K.view = { k: 1, ox: 0, oy: 0, fitted: false };
let K = KINDS.sagittal, view = K.view;           // the one showing, or that showed last
const canvas = $('sag'), ctx = canvas.getContext('2d');

// ---- on and off
export function setRibbonView(kind) {             // 'sagittal', 'horizontal', or null: the sections
  if (kind === state.ribbons) return;
  const on = !!kind;
  if (on && !state.ribbons) {                                      // (finding cells and leveling work on the coronal picture: closed)
    if (levelOpen()) $('lcClose').click();
    $('detectBox').open = false;
    stopAdding(); forgetCellSelection();         // (D stays open: which markers show)
  }
  state.ribbons = kind;
  if (on) {
    K = KINDS[kind]; view = K.view;
    $('sagSlider').title = K.slider;
    $('sagWidthGroup').title = `How wide each section\u2019s ribbon is drawn, as a share of the distance between sections (100%: no gaps). ${K.width}`;
  }
  document.body.classList.toggle('ribbons', on);
  $('viewCoronal').classList.toggle('on', !on);
  for (const [name, q] of Object.entries(KINDS)) $(q.button).classList.toggle('on', name === kind);
  canvas.hidden = $('sagSlider').hidden = $('sagWidthGroup').hidden = !on;
  $('secSlider').hidden = $('secTicks').hidden = on;
  plane.visible = on;
  $('where').innerHTML = '<span class="dim">Point at the ' + (on ? 'view' : 'section') + ' to name the region there.</span>';
  $('cutMsg').textContent = '';
  if (!on) wantRibbons(null, []);
  hideGpuCut();
  layout();
  setCut(K.at);
  updateSectionBar();
  applyVisibility();
  if (state.selected !== null) refreshCut(); else drawCut();
}
$('viewCoronal').addEventListener('click', () => {
  setRibbonView(null);
  if (state.selected !== null || state.waiting !== null) return;
  const ids = sliderSteps().filter(id => sections.has(id));     // (none selected: the middle one, so that there is one to show)
  if (ids.length) select(ids[ids.length >> 1], true);
});
for (const [name, q] of Object.entries(KINDS)) $(q.button).addEventListener('click', () => setRibbonView(name));
// (C or leveling opened: back to the sections, which they work on. D: its cells show in the ribbons too)
$('detectBox').addEventListener('toggle', () => { if (state.ribbons && $('detectBox').open) setRibbonView(null); });
$('levelBtn').addEventListener('click', () => setTimeout(() => { if (state.ribbons && levelOpen()) setRibbonView(null); }, 0));

// ---- the cut's place
function setCut(at) {
  const box = brainBox(), slider = $('sagSlider');
  const min = [box.min.x, box.min.y][K.cut], max = [box.max.x, box.max.y][K.cut];
  const lo = Math.floor((min - K.zero) / STEP) * STEP, hi = Math.ceil((max - K.zero) / STEP) * STEP;
  slider.min = lo; slider.max = hi;
  const to = K.zero + Math.max(lo, Math.min(hi, Math.round(((at ?? (min + max) / 2) - K.zero) / STEP) * STEP));
  if (+slider.value !== to - K.zero) slider.value = to - K.zero;
  if (state.ribbons) K.at = to;                  // (not before it is looked at: the brain may not be in yet)
  placePlane(box, to);
  if (!state.ribbons) return;
  cutLabel();
  if (gpu.ready) placeGpuBorders();
  drawCut(); draw();
}
export function cutLabel() { $('secSliderLabel').textContent = K.text(K.at); }
export function moveCut(delta, big) { setCut(K.at + delta * (big ? BIG_STEP : STEP)); }
$('sagSlider').addEventListener('input', () => setCut(K.zero + +$('sagSlider').value));
$('sagSlider').addEventListener('keydown', e => e.preventDefault());        // (as the section slider: for the mouse only)
for (const ev of ['pointerup', 'change']) $('sagSlider').addEventListener(ev, () => $('sagSlider').blur());

// ---- the plane in the 3D view
const plane = new THREE.Group();
{
  const g = new THREE.BufferGeometry();          // (s, t) in 0..1 (placePlane)
  g.setAttribute('position', new THREE.Float32BufferAttribute([0, 0, 0, 1, 0, 0, 1, 1, 0, 0, 1, 0], 3));
  g.setIndex([0, 1, 2, 0, 2, 3]);
  const sheet = new THREE.Mesh(g, new THREE.MeshBasicMaterial({ color: 0x4f8cff, transparent: true, opacity: 0.22, depthWrite: false, side: THREE.DoubleSide }));
  const rim = new THREE.LineLoop(g.clone().setIndex(null), new THREE.LineBasicMaterial({ color: 0x8fb6ff }));
  sheet.renderOrder = 4; rim.renderOrder = 4;    // (over the sections, under its borders and the brain)
  plane.add(sheet, rim);
  plane.matrixAutoUpdate = false; plane.visible = false;
}
export function planeMatrix() { return plane.matrix; }     // (the square (s, t) -> atlas um: the 3D borders lie on it too)
function placePlane(box, at) {
  if (!plane.parent) scene.add(plane);           // (not as this module loads: scene3d.js, which imports it, comes after)
  const m = 200, x0 = box.min.x - m, y0 = box.min.y - m, z0 = box.min.z - m, high = box.max.z + m - z0;
  if (K === KINDS.sagittal) plane.matrix.set(0, 0, 1, at,  0, box.max.y + m - y0, 0, y0,  high, 0, 0, z0,  0, 0, 0, 1);       // (s: z, t: y)
  else plane.matrix.set(box.max.x + m - x0, 0, 0, x0,  0, 0, 1, at,  0, high, 0, z0,  0, 0, 0, 1);                                // (s: x, t: z)
  plane.matrixWorldNeedsUpdate = true;
}

// ---- the ribbons
const share = () => +$('sagWidth').value / 100;
try { const w = parseFloat(localStorage.getItem(WIDTH_KEY)); if (w >= 10 && w <= 100) $('sagWidth').value = w; } catch (e) {}
$('sagWidth').addEventListener('input', () => {
  try { localStorage.setItem(WIDTH_KEY, $('sagWidth').value); } catch (e) {}
  drawCut();
});
// A section's plane as z = c + slopes[0] x + slopes[1] y (atlas um), or null (a section lying along the brain: none in practice)
function planeOf(s) {
  const e = s.mesh.matrix.elements, a = [e[0], e[1], e[2]], b = [e[4], e[5], e[6]], o = [e[12], e[13], e[14]];
  const n = [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]];
  if (Math.abs(n[2]) < 1e-6 * Math.hypot(...n) || !Math.hypot(...n)) return null;
  const p = -n[0] / n[2], q = -n[1] / n[2];
  return { c: o[2] - p * o[0] - q * o[1], slopes: [p, q], a, b, o };
}
// The ribbons to draw, front to back: {id, s, l0, slope: the cut's line, z = l0 + slope * along, half: half the width, um}. One for
// every section (A's "Interval between sections" thins out the 3D view only). All are as wide: a share of the usual distance between neighbours, so that
// a missing section leaves a gap of its own.
function ribbons() {
  const box = brainBox(), middle = K.along ? (box.min.y + box.max.y) / 2 : (box.min.x + box.max.x) / 2, out = [];
  for (const [id, s] of sections) {
    const P = planeOf(s);
    if (!P) continue;
    const l0 = P.c + P.slopes[K.cut] * K.at, slope = P.slopes[K.along];
    out.push({ id, s, P, l0, slope, order: s.order, mid: l0 + slope * middle });
  }
  out.sort((a, b) => a.mid - b.mid);
  const gaps = [];
  for (let i = 1; i < out.length; i++) {         // (per section number apart, so that missing ones don't count as wide spacing)
    const n = Math.abs(out[i].order - out[i - 1].order) || 1, d = (out[i].mid - out[i - 1].mid) / n;
    if (d > 0.5) gaps.push(d);
  }
  gaps.sort((a, b) => a - b);
  const half = share() * (gaps.length ? gaps[gaps.length >> 1] : 200) / 2;
  for (const r of out) r.half = half;
  return out;
}

function size() {
  const r = canvas.getBoundingClientRect(), dpr = window.devicePixelRatio || 1;
  const w = Math.round(r.width * dpr), h = Math.round(r.height * dpr);
  if (canvas.width !== w || canvas.height !== h) { canvas.width = w; canvas.height = h; }
  return [r.width, r.height, dpr];
}
function fitView() {
  const [w, h] = size(), b = brainBox(), m = 300;
  const [x0, y0] = K.point([b.min.x, b.min.y][K.along], b.min.z), [x1, y1] = K.point([b.max.x, b.max.y][K.along], b.max.z);
  const k = Math.min(w / (x1 - x0 + 2 * m), h / (y1 - y0 + 2 * m)) * 0.97;
  return { k, ox: w / 2 - k * (x0 + x1) / 2, oy: h / 2 - k * (y0 + y1) / 2 };
}
function corners(r, e0, e1) {                    // (of the ribbon from e0 to e1 along it)
  const z = e => r.l0 + r.slope * e;
  return [K.point(e0, z(e0) - r.half), K.point(e0, z(e0) + r.half), K.point(e1, z(e1) + r.half), K.point(e1, z(e1) - r.half)];
}
function trace(r, e0, e1) {
  const c = corners(r, e0, e1);
  ctx.beginPath(); ctx.moveTo(...c[0]); for (const p of c.slice(1)) ctx.lineTo(...p); ctx.closePath();
}

// The part of a section's picture, [s0, t0, s1, t1] within 0..1, that these points of the view lie on; null if none
function partOf([a, b, c, d, e, f], points) {
  const det = a * d - b * c;
  if (Math.abs(det) < 1e-9) return null;
  const at = points.map(([x, y]) => [(d * (x - e) - c * (y - f)) / det, (a * (y - f) - b * (x - e)) / det]), clamp = q => Math.max(0, Math.min(1, q));
  const s = at.map(p => p[0]), t = at.map(p => p[1]);
  const part = [clamp(Math.min(...s)), clamp(Math.min(...t)), clamp(Math.max(...s)), clamp(Math.max(...t))];
  return part[2] > part[0] && part[3] > part[1] ? part : null;
}

let asked = false;
export function drawRibbonView() {                 // (at most once a frame: sections may arrive or move many at a time)
  if (asked) return;
  asked = true;
  requestAnimationFrame(() => { asked = false; if (state.ribbons) paint(); });
}
function paint() {
  const [w, h, dpr] = size();
  if (w < 2 || h < 2) return;
  const fitted = fitView();
  if (!view.fitted || view.k < fitted.k * 0.9999) Object.assign(view, fitted, { fitted: true });
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.fillStyle = outlineDark() ? '#ffffff' : '#0d0f14'; ctx.fillRect(0, 0, w, h);
  ctx.setTransform(dpr * view.k, 0, 0, dpr * view.k, dpr * view.ox, dpr * view.oy);
  const box = brainBox(), I = K.cut, E = K.along, first0 = [box.min.x, box.min.y][E], last0 = [box.max.x, box.max.y][E], list = ribbons();
  const e0 = first0 - 3000, e1 = last0 + 3000;   // (along the ribbons: well past the brain)
  let chosen = null, level = null;
  const overview = view.k < fitted.k * SHARPER_FROM, inView = [], left = -view.ox / view.k, top = -view.oy / view.k, right = left + w / view.k, bottom = top + h / view.k;
  const [from, zFrom] = E ? [top, left] : [left, top], [to, zTo] = E ? [bottom, right] : [right, bottom];       // (what is in view along and across them)
  // (one level for them all, though their scales may differ a little: they are asked for together)
  const first = list.find(r => r.s.image);
  if (first) level = (overview ? overviewLevel : ribbonLevel)(first.s, 1 / (view.k * dpr), Math.hypot(...first.P.a));
  newDrawing();
  for (const r of list) {
    if (r.id === state.selected) chosen = r;
    if (!r.s.image) continue;
    // the picture's (s, t) -> atlas (X, Y, Z) -> here: along the ribbon as it is; across = the line's z there, plus how far from the cut it is
    const { a, b, o } = r.P, off = [a[I], b[I], o[I] - K.at], q = r.slope;
    const T = [...K.point(a[E], off[0] + q * a[E]), ...K.point(b[E], off[1] + q * b[E]), ...K.point(o[E], off[2] + r.l0 + q * o[E])];
    const vis = corners(r, Math.max(e0, from), Math.min(e1, to)), zs = vis.map(p => p[E ? 0 : 1]);
    if (Math.max(...zs) < zFrom || Math.min(...zs) > zTo) continue;
    ctx.save();
    trace(r, e0, e1); ctx.clip();
    ctx.transform(...T);
    ctx.drawImage(r.s.image, 0, 0, 1, 1);
    const part = level === null ? null : partOf(T, vis);
    if (part) {                                  // (zoomed in: the JPX's own frame, inside the section's outline as its picture is)
      const l = r.s.outline || [];
      if (l.length >= 6) {
        ctx.beginPath(); ctx.moveTo(l[0], l[1]);
        for (let i = 2; i + 1 < l.length; i += 2) ctx.lineTo(l[i], l[i + 1]);
        ctx.closePath(); ctx.clip();
      }
      inView.push({ id: r.id, part, far: Math.abs((Math.min(...zs) + Math.max(...zs) - zFrom - zTo) / 2),
                    missing: drawRibbonTiles(ctx, r.id, r.s, level, part, [0.5 / (view.k * dpr * Math.hypot(...a)), 0.5 / (view.k * dpr * Math.hypot(...b))]) });
    }
    ctx.restore();
    ctx.save();
    trace(r, e0, e1); ctx.clip();
    drawRibbonCells(ctx, r.id, r.s, T, off, r.half, [left, top, right, bottom], view.k);
    ctx.restore();
  }
  // (those with little or nothing sharp yet first, then those that lack an edge, after a pan along them; the middle of the view first)
  const bare = p => p.missing.share > 0.5 ? 0 : 1;
  inView.sort((p, q) => bare(p) - bare(q) || p.far - q.far);
  wantRibbons(inView.length ? level : null, inView, overview);
  if (chosen) {                                  // (the selected section's ribbon framed, as long as its picture)
    const { a, b, o } = chosen.P, es = [o[E], o[E] + a[E], o[E] + b[E], o[E] + a[E] + b[E]];
    trace(chosen, Math.max(first0 - 200, Math.min(...es)), Math.min(last0 + 200, Math.max(...es)));
    ctx.strokeStyle = isAnchorId(chosen.id) ? '#ff9a2e' : '#5b9bff'; ctx.lineWidth = 1.5 / view.k; ctx.stroke();
  }
  if (gpu.ready) {                               
    drawGpuPlane(K.plane(K.at),
                 [-view.ox / view.k, -view.oy / view.k, (w - view.ox) / view.k, (h - view.oy) / view.k], view, w, h, dpr);
    $('cutMsg').textContent = '';
  } else $('cutMsg').textContent = $('gpuWarn').hidden ? '' : `The atlas borders of the ${K.name.toLowerCase()} view need WebGL2 (see the ! above).`;
  const s = sections.get(state.selected);
  $('twodName').textContent = `${K.name}: ${K.text(K.at)}` + (s ? `   (section ${s.label} framed)` : '');
  setScaleBar($('scale2d'), 1 / view.k);
  const t = ($('cellsBox').open ? 'Cells are edited in the coronal view · ' : '') +
    'Click a ribbon to select its section · drag pans · wheel zooms · arrows move the cut 25 µm (Shift: 250)';
  if ($('status2d').textContent !== t) $('status2d').textContent = $('status2d').title = t;
}
export function unfitRibbonViews() { for (const q of Object.values(KINDS)) q.view.fitted = false; }

// ---- the mouse
const here = e => { const r = canvas.getBoundingClientRect(); return [(e.clientX - r.left - view.ox) / view.k, (e.clientY - r.top - view.oy) / view.k]; };
function ribbonAt(px, py) {                      // the ribbon drawn at a point of the view (the last drawn on top), or null
  const [z, e] = K.along ? [px, py] : [py, px];
  return ribbons().reverse().find(r => Math.abs(z - r.l0 - r.slope * e) <= r.half) || null;
}
let drag = null;
canvas.addEventListener('wheel', e => {
  e.preventDefault();
  const r = canvas.getBoundingClientRect(), px = e.clientX - r.left, py = e.clientY - r.top;
  const f = Math.min(Math.exp(-e.deltaY * 0.0015), Math.max(1, maxK() / view.k)), start = fitView();
  if (view.k * f <= start.k * 1.0001) Object.assign(view, start);
  else { view.ox = px - (px - view.ox) * f; view.oy = py - (py - view.oy) * f; view.k *= f; }
  drawCut();
}, { passive: false });
canvas.addEventListener('contextmenu', e => e.preventDefault());
canvas.addEventListener('pointerdown', e => {
  const f = document.activeElement;
  if (f && f !== document.body && f.blur) f.blur();
  canvas.setPointerCapture(e.pointerId);
  drag = [e.clientX, e.clientY, view.ox, view.oy, false];
});
canvas.addEventListener('pointermove', e => {
  if (drag) {
    if (Math.hypot(e.clientX - drag[0], e.clientY - drag[1]) >= 4) drag[4] = true;
    if (drag[4]) { canvas.style.cursor = 'grabbing'; view.ox = drag[2] + e.clientX - drag[0]; view.oy = drag[3] + e.clientY - drag[1]; drawCut(); }
    return;
  }
  const at = here(e), r = ribbonAt(...at);
  canvas.style.cursor = r ? 'pointer' : '';
  canvas.title = r ? `Section ${r.s.label}` : '';
  if (gpu.ready) showWhere(regionAtlas(...new THREE.Vector3(...at, 0).applyMatrix4(K.plane(K.at)).toArray()));
});
canvas.addEventListener('pointerup', e => {
  const was = drag; drag = null; canvas.style.cursor = '';
  if (!was || was[4] || e.button !== 0) return;
  const r = ribbonAt(...here(e));
  if (r) select(r.id, true);
});
canvas.addEventListener('pointercancel', () => { drag = null; });

// (the atlas or the sections changed: the slider's range, the plane)
export function brainChanged() { unfitRibbonViews(); setCut(K.at); }

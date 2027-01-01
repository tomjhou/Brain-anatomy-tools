// The 2D panel beside the 3D view: the selected section with the atlas cut along its plane, zoom and pan, region names
// under the pointer, and the panel's bar (previous / next, level, fill, opacity, Fit).
//
// Two ways to show the selected section in 2D:
//   aligned to the atlas (the default): the section seen straight on, in a frame of its own plane (sectionFrame: u
//     left-right, v dorsal-ventral, um; worked out afresh at every draw, so a cutting angle never foreshortens the picture:
//     the atlas cut turns and stretches instead), the picture placed into it by its 2D transform (rotated, shifted and
//     stretched as the registration places it); the cut covers the stack's fixed window (state.planeFrame.box).
//   as in the JPX: the picture as the frame holds it, the cut drawn into its square.
// Each keeps its own zoom and pan while stepping through the sections; Fit frames the brain (aligned) or every
// section's outline together (JPX).
//
// The mouse: wheel zooms; a drag pans, except in the aligned view where edit.js takes it (startEditDrag: a drag on the
// section moves it, a drag outside its outline turns it, Shift-drag turns it from anywhere; Ctrl- or right-drag still pans).
import * as THREE from 'three';
import { hardPixels, hasFrameTiles, finestPicture, screenPerPixel, MAX_PIXEL_ZOOM } from './tiles.js';
import { $, state, overlayOpacity, levelOpen, movesAlone, cellsMode } from './state.js';
import { sections, borders, setMatrix, applyVisibility, resize, step, draw, neighbour, isAnchorId, select, showHighlight } from './scene3d.js';
import { gpu, placeGpuBorders, drawGpuCut, clearGpuCut, hideGpuCut, regionHere, restyleBorders } from './gpucut.js';
import { startEditDrag, moveEditDrag, endEditDrag, editDragging, updateCutCursor } from './edit.js';
import { drawDetectLayer, smallPicture, gaugeWheel, gaugeMove, gaugeDown, cellDown, cellMove, cellUp, cellDragging, cellHover, clearCellHover, cellClickAway,
         valueText } from './detect.js';
import { setScaleBar } from './scalebar.js';
import { drawRibbonView, setRibbonView } from './sagittal.js';
import { previewTransform } from './level.js';
import { outlineDark } from './tone.js';

export const inFrame = () => !!(state.planeFrame && state.planeFrame.box);         // (the sections are placed in the atlas)
export const aligned = () => $('aligned').checked && inFrame();
const views = { atlas: { k: 1, ox: 0, oy: 0, fitted: false }, jpx: { k: 1, ox: 0, oy: 0, fitted: false } };
export const viewNow = () => views[aligned() ? 'atlas' : 'jpx'];
export function unfitViews() { views.atlas.fitted = views.jpx.fitted = false; }

function rowMajor(m4) { const e = m4.elements; return [0, 1, 2, 3].map(r => [0, 1, 2, 3].map(c => e[c * 4 + r])); }
// The aligned 2D view's frame for section s: its OWN plane, worked out afresh from its matrix whenever it is drawn, so the
// view always looks straight at it (a cutting angle turns the atlas cut, not the picture: no foreshortening). Row by row,
// atlas um -> (u, v, w): u the atlas's left-right in the plane, v = n x u (ventral), w = n, the normal pointing posterior.
// As atlas_slice.plane_frame of the one normal (atlas_edit.view_frame: the moves, pivot and Level are in the same frame).
// The window (state.planeFrame.box) stays the one worked out for the stack: for a few degrees it hardly moves.
export function sectionFrame(s) {
  const M = rowMajor(s.mesh.matrix);
  const a = [M[0][0], M[1][0], M[2][0]], b = [M[0][1], M[1][1], M[2][1]];
  let n = [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]];
  const nl = Math.hypot(n[0], n[1], n[2]) || 1, sg = n[2] < 0 ? -1 : 1;
  n = n.map(x => sg * x / nl);
  let u = [1 - n[0] * n[0], -n[0] * n[1], -n[0] * n[2]];
  const ul = Math.hypot(u[0], u[1], u[2]) || 1;
  u = u.map(x => x / ul);
  const v = [n[1] * u[2] - n[2] * u[1], n[2] * u[0] - n[0] * u[2], n[0] * u[1] - n[1] * u[0]];
  return [u[0], u[1], u[2], 0, v[0], v[1], v[2], 0, n[0], n[1], n[2], 0, 0, 0, 0, 1];
}
export function pictureTransform(s) {
  // [a, b, c, d, e, f]: texture (s, t) -> the 2D view's coordinates (x = a s + c t + e, y = b s + d t + f): frame um when
  // aligned (the section's own frame's rows times its matrix), or the section's square with its true shape in the JPX
  return aligned() ? frameTransform(s) : [1, 0, 0, s.aspect, 0, 0];
}
function frameTransform(s) {                      // (texture -> frame um, whichever view is shown)
  const M = rowMajor(s.mesh.matrix), P = sectionFrame(s);
  const A = (r, c) => P[r * 4] * M[0][c] + P[r * 4 + 1] * M[1][c] + P[r * 4 + 2] * M[2][c] + P[r * 4 + 3] * M[3][c];
  return [A(0, 0), A(1, 0), A(0, 1), A(1, 1), A(0, 3), A(1, 3)];
}

// Where the picture is DRAWN: pictureTransform, or with Level the sections' preview on, where Apply would put it (level.js).
// Only the picture (and what is drawn on it: detail tiles, cells) uses this; the atlas cut and the region under the pointer
// keep pictureTransform, the section as it really is.
export function displayTransform(s, id) {
  const T = pictureTransform(s), P = previewTransform(id);
  if (!P) return T;
  const [a, b, c, d, e, f] = T, [pa, pb, pc, pd, pe, pf] = P;
  return [pa * a + pc * b, pb * a + pd * b, pa * c + pc * d, pb * c + pd * d, pa * e + pc * f + pe, pb * e + pd * f + pf];
}

// the server's cut (without the GPU cut): a picture of the borders, asked for at most every 60 ms
let cutImage = null, cutMode = null, cutBusy = false, cutAgain = false, cutTimer = null, cutBoost = 0;
export function forgetServerCut() { cutImage = null; cutBoost = 0; $('cutMsg').textContent = ''; }
// how see-through the server's cut is drawn: above the Opacity slider's knee the server makes it more opaque itself (its
// picture is then drawn as it is), below it the picture's own colours are scaled (state.js overlayOpacity)
export function cutAlpha() { return cutBoost > 0 ? 1 : overlayOpacity().scale; }
export function refreshCut() {   // (at most every 60 ms, even while edits keep coming; one request at a time, a change meanwhile asks again)
  if (gpu.ready) { if (state.selected !== null || state.ribbons) placeGpuBorders(); applyVisibility(); drawCut(); return; }
  if (state.ribbons) { applyVisibility(); drawCut(); return; }      // (the server cuts along sections only)
  if (cutTimer) return;
  cutTimer = setTimeout(() => {
    cutTimer = null;
    if (state.selected === null) return;
    if (cutBusy) { cutAgain = true; return; }
    if ($('level').value === 'off') { forgetServerCut(); applyVisibility(); drawCut(); return; }   // (no overlay to ask for)
    cutBusy = true;
    const id = state.selected, mode = aligned() ? 'atlas' : 'jpx', op = overlayOpacity();
    const url = `cut/${id}.png?level=${$('level').value}&fill=${$('fill').checked ? 1 : 0}` + (outlineDark() ? '&tone=dark' : '') + (isAnchorId(id) ? '&anchor=1' : '') +
                (mode === 'atlas' ? '&frame=atlas' : '') +
                (op.boost > 0 ? `&scale=${op.scale.toFixed(3)}&boost=${op.boost.toFixed(3)}` : '') + `&_=${Date.now()}`;
    let placed = null;
    fetch(url).then(async r => {
      if (!r.ok) throw new Error(await r.text());
      placed = (r.headers.get('X-Cut-Matrix') || '').split(',').map(Number);
      const img = new Image();                    // (an <img>, not an ImageBitmap: WebGL ignores flipY for those)
      const blobUrl = URL.createObjectURL(await r.blob());
      img.src = blobUrl; await img.decode(); URL.revokeObjectURL(blobUrl);
      return img;
    }).then(img => {
      if (id !== state.selected || mode !== (aligned() ? 'atlas' : 'jpx')) return;
      cutImage = img; cutMode = mode; cutBoost = op.boost; $('cutMsg').textContent = '';
      const tex = new THREE.Texture(img); tex.colorSpace = THREE.SRGBColorSpace; tex.needsUpdate = true;
      borders.material.map?.dispose(); borders.material.map = tex; borders.material.needsUpdate = true;
      borders.material.opacity = cutAlpha();
      if (placed && placed.length === 16) setMatrix(borders, placed);     // (where the server made this cut)
      applyVisibility(); drawCut();
    }).catch(e => { $('cutMsg').textContent = 'No atlas cut: ' + e.message; drawCut(); })
      .finally(() => { cutBusy = false; if (cutAgain) { cutAgain = false; refreshCut(); } });
  }, 60);
}

export const cut = $('cut');
const ctx = cut.getContext('2d');
export function layout() {
  const split = state.selected !== null || state.waiting != null || state.ribbons;   // (waiting: scene3d's goTo)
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
// the starting (fitted) view for the panel's present size: the farthest a zoom out goes
export function fitView() {
  const [w, h] = sizeCut();
  let box;
  if (aligned()) box = frameBox(sections.get(state.selected));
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
  const k = Math.min(w / Math.max(box[2] - box[0], 1e-9), h / Math.max(box[3] - box[1], 1e-9)) * 0.94;
  return { k, ox: w / 2 - k * (box[0] + box[2]) / 2, oy: h / 2 - k * (box[1] + box[3]) / 2 };
}
function fit() { Object.assign(viewNow(), fitView(), { fitted: true }); }
// The stack's window (state.planeFrame.box, in the stack's frame) moved into section s's own frame: both frames turn about the
// atlas's origin, so with a cutting angle of its own the section sits elsewhere in its frame (some 140 um per degree). The box is
// shifted by as much as the section's middle is (its middle in its own frame less in the stack's), so a zoom all the way out
// frames the brain around it, not where it would be at the stack's angle (user, 2026-12-08).
function frameBox(s) {
  const box = state.planeFrame.box, F = state.planeFrame.m;
  if (!s || !F || F.length !== 16) return box;
  const M = rowMajor(s.mesh.matrix), P = sectionFrame(s), [x0, y0, x1, y1] = s.box, cs = (x0 + x1) / 2, ct = (y0 + y1) / 2;
  const c = [0, 1, 2].map(r => M[r][0] * cs + M[r][1] * ct + M[r][3]);
  const proj = (G, r) => G[r * 4] * c[0] + G[r * 4 + 1] * c[1] + G[r * 4 + 2] * c[2] + G[r * 4 + 3];
  const du = proj(P, 0) - proj(F, 0), dv = proj(P, 1) - proj(F, 1);
  return [box[0] + du, box[1] + dv, box[2] + du, box[3] + dv];
}
export function drawCut() {
  if (state.ribbons) { drawRibbonView(); return; }
  paintCut(); updateScale2d();
}
function updateScale2d() {                       // um per CSS pixel: the view is in um when aligned, else in the section's own width
  const s = sections.get(state.selected), el = $('scale2d');
  if (!s || !document.body.classList.contains('split')) { el.hidden = true; return; }
  const m = s.mesh.matrix.elements, perUnit = aligned() ? 1 : Math.hypot(m[0], m[1], m[2]);
  setScaleBar(el, perUnit / viewNow().k);       // (k: CSS pixels per view unit)
}
// The aligned view's frame (sectionFrame) turns with the section's plane, about the atlas's origin: a change of cutting angle
// would carry a section far from it up or down (some 140 um per degree, 8 mm back along AP). So when the selected section's
// frame turns, the view is panned by as much as its middle moved in the frame from the turn alone (its middle, in atlas um,
// seen in the old frame and in the new): the section stays where it was on screen and the atlas cut turns about it (user,
// 2026-12-08). A move of the section itself (a drag, Shift, Reset) leaves the frame as it was, so it shows as usual; another
// section selected, or the JPX view, starts afresh.
let heldFrame = { id: null, P: null };
function holdSectionInView(s, v, refit) {
  if (!aligned()) { heldFrame = { id: null, P: null }; return; }
  const P = sectionFrame(s), id = state.selected, last = heldFrame;
  heldFrame = { id, P };
  if (refit || last.id !== id || !last.P || P.every((x, i) => Math.abs(x - last.P[i]) < 1e-12)) return;
  const M = rowMajor(s.mesh.matrix), [x0, y0, x1, y1] = s.box, cs = (x0 + x1) / 2, ct = (y0 + y1) / 2;
  const c = [0, 1, 2].map(r => M[r][0] * cs + M[r][1] * ct + M[r][3]);           // (the section's middle, atlas um)
  const proj = (F, r) => F[r * 4] * c[0] + F[r * 4 + 1] * c[1] + F[r * 4 + 2] * c[2];
  v.ox += v.k * (proj(last.P, 0) - proj(P, 0));
  v.oy += v.k * (proj(last.P, 1) - proj(P, 1));
}
function paintCut() {
  if (!document.body.classList.contains('split')) return;
  clearGpuCut();
  const [w, h, dpr] = sizeCut();
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.fillStyle = outlineDark() ? '#ffffff' : '#0d0f14'; ctx.fillRect(0, 0, w, h);     // (Display: Light, for brightfield; tone.js)
  const s = sections.get(state.selected); if (!s) { showMode(); return; }
  const v = viewNow();
  const refit = !v.fitted || v.k < fitView().k * 0.9999;     // (never farther out than the start: e.g. after the panel was widened)
  if (refit) fit();
  holdSectionInView(s, v, refit);
  $('twodName').textContent = 'Section ' + s.label + (previewTransform(state.selected) ? '   (preview: as Level would place it)' : '');
  showMode();
  ctx.setTransform(dpr * v.k, 0, 0, dpr * v.k, dpr * v.ox, dpr * v.oy);       // (view coordinates -> screen)
  ctx.imageSmoothingEnabled = true;
  const own = smallPicture(s, state.selected), pic = own === undefined ? s.image : own;   // (finding cells: the channel searched)
  if (pic) {
    const T = displayTransform(s, state.selected);
    // (zoomed far in, with no frame tiles to come: its pixels as hard squares; with them, they take over by then)
    ctx.save(); ctx.transform(...T);
    ctx.imageSmoothingEnabled = hasFrameTiles() || !hardPixels(v, T, pic.width, pic.height);
    ctx.drawImage(pic, 0, 0, 1, 1); ctx.restore();
    ctx.imageSmoothingEnabled = true;
  }
  drawDetectLayer(ctx, s, v);                     // (cell detection: the channel in detail, the cells, the measuring cursor)
  const prevId = $('showPrev').checked ? neighbour(state.selected, -1) : null, prev = prevId !== null ? sections.get(prevId) : null;
  if (prev && prev.image) {                       // (the previous section half see-through on top, in grey to tell it apart,
    ctx.save(); ctx.globalAlpha = 0.5; ctx.filter = 'grayscale(1)';   //  placed by its own transform)
    ctx.transform(...displayTransform(prev, prevId));
    ctx.drawImage(prev.image, 0, 0, 1, 1); ctx.restore();
  }
  // leveling open: the cross hair; the atlas too once anchors are chosen (it helps with up-down), else none at all (the GPU's cut
  // is on its own canvas over this one: cleared, not left as it was)
  const cross = levelling();
  if (cross && !anchorsChosen) { hideGpuCut(); drawCrosshair(s, v, w, h, dpr); return; }
  if (gpu.ready) { drawGpuCut(s, v, w, h, dpr); if (cross) drawCrosshair(s, v, w, h, dpr); return; }
  if (cutImage && cutMode === (aligned() ? 'atlas' : 'jpx') && $('level').value !== 'off') {
    ctx.globalAlpha = cutAlpha();
    if (aligned()) {
      const [u0, v0, u1, v1] = state.planeFrame.box;
      ctx.imageSmoothingEnabled = v.k * (u1 - u0) > cutImage.width;      // (sharp borders when zoomed in)
      ctx.drawImage(cutImage, u0, v0, u1 - u0, v1 - v0);
    } else {
      ctx.imageSmoothingEnabled = v.k > cutImage.width;
      ctx.drawImage(cutImage, 0, 0, 1, s.aspect);
    }
    ctx.globalAlpha = 1;
  }
  if (cross) drawCrosshair(s, v, w, h, dpr);
}
let anchorsChosen = false;                       // (from edit.js's newest state: leveling shows the atlas once there are anchors)
window.addEventListener('editstate', e => {
  const any = !!(e.detail && e.detail.anchors && e.detail.anchors.length);
  if (any !== anchorsChosen) { anchorsChosen = any; drawCut(); refreshCut(); }
});
// The 2D bar's badge: what a drag in the view moves. With leveling open (the top bar's Level sections…), only this section,
// whatever it is (green); an anchor with Adjust alone on, only it (green); otherwise an anchor carries the sections between it
// and the next anchors (orange). Any other section moves on its own, as always, and has no badge.
function showMode() {
  hint2d();
  const b = $('modeBadge');
  const editing = state.editOK !== false && inFrame() && state.selected !== null && !cellsMode();
  if (editing && levelOpen()) {
    b.textContent = 'Level: this section only'; b.className = 'alone'; b.hidden = false;
    b.title = 'Leveling is open: a drag turns or moves only this section, anchors too (nothing is carried along).';
  } else if (editing && isAnchorId(state.selected) && movesAlone()) {
    b.textContent = 'Anchor: adjusted alone'; b.className = 'alone'; b.hidden = false;
    b.title = 'Adjust alone is on: a drag turns or moves only this anchor; the sections around it stay where they are. ' +
              'It goes off when another section is selected.';
  } else if (editing && isAnchorId(state.selected)) {
    b.textContent = 'Anchor: carries neighbours'; b.className = 'carries'; b.hidden = false;
    b.title = 'This section is an anchor: moving or turning it carries the sections between it and the next anchors along. ' +
              'To fix just this anchor, turn on Adjust alone (beside ★ Anchor).';
  } else {
    b.hidden = true;
  }
}
// The help strip's 2D half: what the mouse does in the 2D view now (C or D open: the cells; atlas-aligned and editable: the
// section; otherwise just the view), and the keys (main.js). The 3D half's text is set in main.js (events.onopen).
function hint2d() {
  const el = $('status2d');
  let t;
  if (state.selected === null) t = '';
  else if (cellsMode())
    t = 'Click/drag cell(s) to select and move (alt-click to prevent drag when selecting) ' +
        ' · Delete removes · right-drag pans · wheel zooms';
  else if (inFrame() && state.editOK !== false)
    t = (!aligned() ? 'Drag on the section to move the atlas over it' : levelling() ? 'Drag section to move only it' : 'Drag the section to move it') +
        ' · drag outside it (or Shift-drag) to rotate · right-drag or Ctrl-drag pans · wheel zooms · arrows nudge · PgUp/PgDn: section';
  else t = 'Drag to pan · wheel zooms · PgUp/PgDn: section';
  if (el.textContent !== t) { el.textContent = t; el.title = t; }
}

// Leveling open: a cross hair (and, before anchors are chosen, no atlas: leveling only straightens each
// section's turn and centres it left-right): up-down, the atlas's midline (the line Level centres sections on) at this
// section's depth; across, the middle of the view's frame (the middle of the 2D view as fitted). It moves with zoom and pan.
const ATLAS_CENTRE = [5687.5, 3987.5];           // (um: as atlas_alignment.ATLAS_CENTRE_UM, ML and DV)
const levelling = () => levelOpen() && aligned();
function drawCrosshair(s, v, w, h, dpr) {
  const M = rowMajor(s.mesh.matrix), P = sectionFrame(s), box = frameBox(s);
  const z = M[2][0] * 0.5 + M[2][1] * 0.5 + M[2][3];          // (the atlas depth of the picture's middle)
  const p = [ATLAS_CENTRE[0], ATLAS_CENTRE[1], z];
  const u = P[0] * p[0] + P[1] * p[1] + P[2] * p[2] + P[3], vv = (box[1] + box[3]) / 2;
  const x = v.ox + v.k * u, y = v.oy + v.k * vv;               // (screen, CSS pixels)
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.strokeStyle = outlineDark() ? 'rgba(190, 90, 0, 0.9)' : 'rgba(255, 209, 102, 0.85)'; ctx.lineWidth = 1;
  ctx.beginPath();
  ctx.moveTo(Math.round(x) + 0.5, 0); ctx.lineTo(Math.round(x) + 0.5, h);
  ctx.moveTo(0, Math.round(y) + 0.5); ctx.lineTo(w, Math.round(y) + 0.5);
  ctx.stroke();
}
// Whether the pointer is over the selected section's tissue as drawn (its outline, through displayTransform: with Level's
// preview, where the preview shows it). edit.js: a drag there moves the section, a drag outside it turns it.
export function overSection(e) {
  const id = state.selected, s = sections.get(id);
  if (!s) return false;
  const [a, b, c, d, ex, f] = displayTransform(s, id), det = a * d - b * c;
  if (Math.abs(det) < 1e-12) return false;
  const [x, y] = viewPoint(e), X = x - ex, Y = y - f;
  const u = (d * X - c * Y) / det, t = (a * Y - b * X) / det;          // (texture (s, t) under the pointer)
  const o = s.outline || [];
  if (o.length < 6) return u >= 0 && u <= 1 && t >= 0 && t <= 1;       // (no outline: the picture's square)
  let inside = false;                                                   // (even-odd rule over the outline's edges)
  for (let i = 0, j = o.length - 2; i < o.length; j = i, i += 2) {
    const xi = o[i], yi = o[i + 1], xj = o[j], yj = o[j + 1];
    if ((yi > t) !== (yj > t) && u < (xj - xi) * (t - yi) / (yj - yi) + xi) inside = !inside;
  }
  return inside;
}
// A move of the pointer in the 2D view, from p to q (view coordinates), as [from, to] in the section's frame (um) for the section
// to make. Images aligned to atlas: the same. Atlas aligned to images: the picture is still and the atlas follows the pointer, so
// the section goes the opposite way in the atlas.
export function sectionMotion(p, q) {
  const s = sections.get(state.selected);
  if (aligned() || !s) return [p, q];
  const [a, b, c, d, e, f] = frameTransform(s), at = ([x, y]) => [a * x + c * y / s.aspect + e, b * x + d * y / s.aspect + f];
  return [at(q), at(p)];
}
function viewToTexture(s, x, y) {                 // view coordinates -> texture (s, t), through the picture's transform
  const [a, b, c, d, e, f] = pictureTransform(s), det = a * d - b * c;
  const X = x - e, Y = y - f;
  return [(d * X - c * Y) / det, (a * Y - b * X) / det];
}
export function viewPoint(e) {                    // a pointer event's position in the 2D view's coordinates
  const v = viewNow(), r = cut.getBoundingClientRect();
  return [(e.clientX - r.left - v.ox) / v.k, (e.clientY - r.top - v.oy) / v.k];
}

// the mouse
cut.addEventListener('wheel', e => {
  if (gaugeWheel(e)) return;
  e.preventDefault();
  const v = viewNow(), r = cut.getBoundingClientRect(), x = e.clientX - r.left, y = e.clientY - r.top;
  let f = Math.exp(-e.deltaY * 0.0015);
  // (zoom in stops at MAX_PIXEL_ZOOM screen pixels per pixel of the finest picture shown)
  const s = sections.get(state.selected), wh = s && finestPicture(s);
  if (wh && f > 1) {
    const now = screenPerPixel(v, displayTransform(s, state.selected), ...wh);
    f = Math.max(1, Math.min(f, MAX_PIXEL_ZOOM / now));
    if (f === 1) return;
  }
  if (v.k * f <= fitView().k * 1.0001) fit();      // (a zoom out stops at the starting view, centred again)
  else { v.ox = x - (x - v.ox) * f; v.oy = y - (y - v.oy) * f; v.k *= f; }
  drawCut();
}, { passive: false });
let drag = null;
cut.addEventListener('contextmenu', e => e.preventDefault());
cut.addEventListener('pointerdown', e => {
  // (a click here doesn't take the focus by itself: the section slider kept it, with its outline, and took the keys,
  // so Delete didn't reach the selected cells)
  const f = document.activeElement;
  if (f && f !== document.body && f.blur) f.blur();
  cut.setPointerCapture(e.pointerId);
  if (e.button === 0 && overSection(e)) showHighlight();        // (its highlight in 3D, if a click outside the brain put it away)
  if (gaugeDown(e)) return;
  if (cellDown(e)) { updateCutCursor(e); if (cellHover(e)) cut.style.cursor = 'move'; return; }   // (C or D open: a cell, or a rectangle)
  if (startEditDrag(e)) { updateCutCursor(e); return; }
  const v = viewNow(); drag = [e.clientX, e.clientY, v.ox, v.oy];
  updateCutCursor(e, true);                       // (panning: the grabbing hand, whichever button)
});
cut.addEventListener('pointerup', e => {
  if (cellDragging()) { cellUp(e); return; }
  // (a click on no cell, not a pan: the cells selected are unselected)
  if (drag && e.button === 0 && Math.hypot(e.clientX - drag[0], e.clientY - drag[1]) < 4) cellClickAway();
  drag = null; endEditDrag(); updateCutCursor(e);
});
let whereBusy = false, whereNext = null;
cut.addEventListener('pointermove', e => {
  const v = viewNow();
  if (gaugeMove(e)) return;
  if (cellDragging()) { cellMove(e); return; }
  updateCutCursor(e, !!drag);
  if (editDragging()) { moveEditDrag(e); return; }
  if (drag) { v.ox = drag[2] + e.clientX - drag[0]; v.oy = drag[3] + e.clientY - drag[1]; drawCut(); return; }
  if (cellHover(e)) cut.style.cursor = 'move';     // (C or D open: the cell under the pointer brightens)
  const s = sections.get(state.selected); if (!s) return;
  const [u, t] = viewToTexture(s, ...viewPoint(e));
  if (!aligned() && (u < 0 || u > 1 || t < 0 || t > 1)) { $('where').innerHTML = '<span class="dim">Outside the section.</span>'; return; }
  if (gpu.ready) { showWhere(regionHere(s, u, t)); return; }
  whereNext = [state.selected, u, t];
  if (!whereBusy) askWhere();
});
function askWhere() {                            // (the newest pointer position only, one request at a time)
  if (!whereNext) return;
  const [id, u, v] = whereNext; whereNext = null; whereBusy = true;
  fetch(`region?id=${id}&s=${u}&t=${v}`).then(r => r.json()).then(showWhere)
    .catch(() => {}).finally(() => { whereBusy = false; if (whereNext) askWhere(); });
}
export function showWhere(info) {
  if (info.error) { $('where').textContent = info.error; return; }
  const lv = info.levels || {}, a = info.atlas || [0, 0, 0];
  const at = `<span class="dim">ML ${a[0]}, DV ${a[1]}, AP ${a[2]} µm</span><span id="whereVal">${valueText()}</span>`;
  const esc = t => String(t).replace(/[&<>]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;' }[c]));
  $('where').innerHTML = lv.substructure
    ? `<span class="acr">${esc(lv.substructure[0])}</span> ${esc(lv.substructure[1])}<br>` +
      `<span class="dim">${esc(lv.structure[1])} · ${esc(lv.division[1])}</span> · ${at}`
    : `<span class="dim">Outside the brain</span> · ${at}`;
}
cut.addEventListener('pointerleave', () => { whereNext = null; clearCellHover(); });

// the bar
$('prev').addEventListener('click', () => step(-1));
$('next').addEventListener('click', () => step(1));
$('close2d').addEventListener('click', () => { setRibbonView(null); select(null, false); });   // (the panel shows whenever a section is selected)
$('level').addEventListener('change', () => { restyleBorders(); refreshCut(); draw(); });
$('fill').addEventListener('change', () => { restyleBorders(); refreshCut(); draw(); });
window.addEventListener('outlinetone', () => { restyleBorders(); refreshCut(); draw(); });   // (the Atlas window's Outlines: tone.js)
$('showPrev').addEventListener('change', drawCut);
// (two radio buttons: Images aligned to atlas (#aligned) / Atlas aligned to images (#alignAtlas))
for (const id of ['aligned', 'alignAtlas']) $(id).addEventListener('change', () => { cutImage = null; drawCut(); refreshCut(); });
$('cutOp').addEventListener('input', () => {   // (the server's cut: asked for again above the knee, where it makes the opacity itself)
  if (!gpu.ready && (overlayOpacity().boost > 0 || cutBoost > 0)) refreshCut();
  restyleBorders(); drawCut(); draw();
});

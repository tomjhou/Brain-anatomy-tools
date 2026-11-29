// Cell detection (detect_session.py through POST /detect; the finding is cell_detect.py's): the left panel's "Cell
// detection", the found cells drawn on the selected section in 2D (with the channel itself in full detail over the
// picture) and as dots in 3D, the round cursor that measures cell sizes, and NeuroInfo-style _points.csv files loaded
// into the 3D view (any: NeuroInfo's own, or one exported here; this part works without a detection session too).
//
// One channel per run. The preview is a toggle: while on, the selected section's cells are shown with the current settings,
// and every change of section or setting shows at once (a section is read in full once; a setting change then re-finds
// its cells, a few seconds at full size; the Section Assembler always works on the newest request). "Find cells in all sections" runs
// in the Section Assembler; its cells arrive section by section ('detect_cells' events) and can then be exported.
import * as THREE from 'three';
import { $, state } from './state.js';
import { scene, sections, draw } from './scene3d.js';
import { pictureTransform, drawCut, cut } from './view2d.js';

const SETTINGS_KEY = 'atlas3d.detect';
const DEFAULTS = { channel: 1, skip: 0, threshold: 5000, min_um: 6, max_um: 30, background_um: 40, smooth_um: 1 };
let params = Object.assign({}, DEFAULTS);
try { Object.assign(params, JSON.parse(localStorage.getItem(SETTINGS_KEY) || '{}')); } catch (e) {}
let dstate = null;                    // the session's state (null: none here)
const pvCells = new Map();            // section id -> its preview cells {st, atlas}
const runCells = new Map();           // section id -> its cells from the run
let pvActive = false;                 // the Preview toggle: on, every change of section or setting is previewed

// ---- requests ------------------------------------------------------------------------------------------------------
async function post(body) {
  const r = await fetch('detect', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
  if (r.status === 404) return null;
  return r.json();
}
function saveParams() { try { localStorage.setItem(SETTINGS_KEY, JSON.stringify(params)); } catch (e) {} }
function preview() {
  if (!pvActive || state.selected === null || !dstate) return;
  post({ op: 'preview', id: state.selected, params }).then(st => st && (st.error ? showError(st.error) : show(st)));
}
function showError(text) { $('dPvStatus').textContent = text; $('dPvStatus').className = 'astatus bad'; }

// ---- the panel ---------------------------------------------------------------------------------------------------
const fmtDur = s => s < 90 ? `${Math.max(1, Math.round(s))} s` : s < 3600 ? `${Math.round(s / 60)} min` :
  `${Math.floor(s / 3600)} h ${Math.round((s % 3600) / 60)} min`;
const fmtN = n => n.toLocaleString();

function fillControls() {
  $('dThr').value = params.threshold; $('dThrN').value = params.threshold;
  $('dMin').value = params.min_um; $('dMax').value = params.max_um;
  $('dBg').value = params.background_um; $('dSm').value = params.smooth_um;
}
function setParam(key, value) {
  if (!Number.isFinite(value)) return;
  if (key === 'threshold') value = Math.max(minThreshold(), value);    // (lower would count nearly all tissue as cells)
  params[key] = value; saveParams(); fillControls();
  if (pvActive) preview();
}
let thrTimer = null;                  // (dragging the threshold: at most ten previews a second; the newest wins)
$('dThr').addEventListener('input', () => {
  $('dThrN').value = $('dThr').value;
  if (!thrTimer) thrTimer = setTimeout(() => { thrTimer = null; setParam('threshold', +$('dThr').value); }, 100);
});
$('dThr').addEventListener('change', () => { clearTimeout(thrTimer); thrTimer = null; setParam('threshold', +$('dThr').value); });
$('dThrN').addEventListener('change', () => setParam('threshold', +$('dThrN').value));
$('dMin').addEventListener('change', () => setParam('min_um', +$('dMin').value));
$('dMax').addEventListener('change', () => setParam('max_um', +$('dMax').value));
$('dBg').addEventListener('change', () => setParam('background_um', +$('dBg').value));
$('dSm').addEventListener('change', () => setParam('smooth_um', +$('dSm').value));
$('dChannel').addEventListener('change', () => { setParam('channel', +$('dChannel').value); drawCut(); });
function setPreview(on) {
  pvActive = on;
  $('dPreview').classList.toggle('on', on);
  $('dPreview').textContent = on ? 'Preview: on' : 'Preview: off';
  if (on) preview();
  else { pvCells.clear(); rebuildPoints(); drawCut(); }
  if (dstate) show(dstate);
}
$('dPreview').addEventListener('click', () => setPreview(!pvActive));
$('dDetail').addEventListener('change', drawCut);
$('dRun').addEventListener('click', () => {
  if (!dstate) return;
  const size = dstate.sizes.find(z => z.skip === params.skip);
  if (!confirm(`Find cells in all ${dstate.sections} sections at ${size.label.toLowerCase()}, in ${dstate.channels[params.channel].name}?\n\n` +
               `This takes about ${fmtDur(size.estimate_s)}. Keep the Step 6 window open while it runs.`)) return;
  post({ op: 'run', params }).then(st => st && show(st));
});
$('dCancel').addEventListener('click', () => post({ op: 'cancel' }));
$('dSave').addEventListener('click', async () => {
  const body = { op: 'export', file: $('dFile').value, marker: $('dMarker').value };
  let st = await post(body);
  if (st && st.exists && confirm(`${st.exists}\n\nThis file exists already. Replace it?`)) st = await post(Object.assign(body, { overwrite: true }));
  if (!st) return;
  if (st.error) { $('dSaveStatus').textContent = st.error; $('dSaveStatus').className = 'astatus bad'; }
  show(st);
});

const minThreshold = () => (dstate && dstate.min_threshold) || 1000;
let busyTimer = null;
function show(st) {
  dstate = st;
  $('detectOn').hidden = false; $('detectOff').hidden = true;
  const sel = $('dChannel');
  if (sel.options.length !== st.channels.length) {
    sel.innerHTML = st.channels.map((c, i) => `<option value="${i}">${c.name}</option>`).join('');
    if (params.channel >= st.channels.length) params.channel = 0;
  }
  sel.value = params.channel;
  // the sizes, with how long all sections would take
  $('dSizes').innerHTML = st.sizes.map(z => `<label><input type="radio" name="dSize" value="${z.skip}"${z.skip === params.skip ? ' checked' : ''}>` +
    `${z.label} (${z.pixel_um.toFixed(2)} µm/px) <span class="dim">≈ ${fmtDur(z.estimate_s)} for ${st.sections} sections${z.measured ? '' : ', estimated'}</span></label>`).join('');
  for (const r of document.querySelectorAll('input[name=dSize]')) r.addEventListener('change', () => setParam('skip', +r.value));
  // the preview
  const pv = st.preview, pvs = $('dPvStatus');
  pvs.className = 'astatus';
  clearTimeout(busyTimer);
  if (!pvActive) pvs.textContent = 'Turn the preview on to see what these settings find in the selected section.';
  else if (state.selected === null) pvs.textContent = 'Select a section to preview it.';
  else if (pv.busy) {
    const text = pv.id === state.selected && pv.dims ? 'Finding the cells in this section…' : 'Reading the section…';
    // (most changes are answered in milliseconds: the count stays until an answer is clearly slow, rather than flicker)
    if (pv.cells === null || pv.id !== state.selected) pvs.textContent = text;
    else busyTimer = setTimeout(() => { if (dstate && dstate.preview.busy) $('dPvStatus').textContent = text; }, 300);
  }
  else if (pv.error) { pvs.textContent = pv.error; pvs.className = 'astatus bad'; }
  else if (pv.cells !== null) {
    const label = sections.get(pv.id)?.label || pv.id;
    pvs.textContent = `Section ${label.split(':')[0]}: ${fmtN(pv.cells)} cells`;
  }
  if (+$('dThr').min !== st.min_threshold) { $('dThr').min = st.min_threshold; $('dThrN').min = st.min_threshold; }
  if (params.threshold < st.min_threshold) { params.threshold = st.min_threshold; fillControls(); }
  if (pv.levels && pv.levels.signal_max) {
    const top = Math.max(1000, Math.ceil(pv.levels.signal_max / 500) * 500);
    if (+$('dThr').max !== top) { $('dThr').max = top; $('dThr').value = params.threshold; }
  }
  // the run
  const run = st.run, rs = $('dRunStatus');
  $('dRun').disabled = run.running; $('dCancel').hidden = !run.running;
  $('dProg').hidden = !run.running; $('dProg').max = Math.max(1, run.total); $('dProg').value = run.done;
  rs.className = run.error ? 'astatus bad' : 'astatus';
  if (run.running) rs.textContent = `Section ${run.done} of ${run.total} · ${fmtN(run.cells)} cells` +
                                    (run.eta != null ? ` · about ${fmtDur(run.eta)} left` : '');
  else if (run.total) rs.textContent = (run.finished ? `${fmtN(run.cells)} cells in ${run.total} sections.` :
                                        `Stopped after ${run.done} of ${run.total} sections: ${fmtN(run.cells)} cells.`);
  else rs.textContent = '';
  if (run.error) rs.textContent += ' ' + run.error;
  $('dExport').hidden = !st.results.sections;
  if (!$('dFile').value) $('dFile').value = st.default_file;
  if (st.saved_to) { $('dSaveStatus').textContent = 'Saved: ' + st.saved_to.split(/[\\/]/).pop(); $('dSaveStatus').title = st.saved_to;
                     $('dSaveStatus').className = 'astatus'; }
}

// a new section selected (scene3d.select): its preview, when the preview is on
export function onSectionSelected() {
  if (pvActive) preview();
  if (dstate) show(dstate);
}

// ---- the server's news (main.js passes 'detect*' events here) ------------------------------------------------------
export function onDetectEvent(msg) {
  if (msg.kind === 'detect') { show(msg.state); drawCut(); }       // (e.g. a newly read section: its tiles)
  else if (msg.kind === 'detect_cells') {
    if (msg.preview && !pvActive) return;     // (an answer that arrived after the preview was turned off)
    const q = msg.params;                     // (an answer for settings the slider has already left: not drawn)
    if (msg.preview && q && (q.threshold !== params.threshold || q.channel !== params.channel ||
                             q.min_um !== params.min_um || q.max_um !== params.max_um)) return;
    (msg.preview ? pvCells : runCells).set(String(msg.id), msg.cells);
    if (msg.preview) for (const k of [...pvCells.keys()]) if (k !== String(msg.id)) pvCells.delete(k);
    redrawSoon(String(msg.id) === state.selected);
  } else if (msg.kind === 'detect_clear') { runCells.clear(); redrawSoon(true); }
}

// cells arriving in a burst are drawn once, at the next frame (many thousands each at a low threshold)
let redrawPending = false, redraw2d = false;
function redrawSoon(twod) {
  redraw2d = redraw2d || twod;
  if (redrawPending) return;
  redrawPending = true;
  requestAnimationFrame(() => {
    redrawPending = false;
    rebuildPoints();
    if (redraw2d) { redraw2d = false; drawCut(); }
  });
}

export async function startDetect() {
  scene.add(runPoints, pvPoints);
  fillControls();
  let st = null;
  try { st = await post({ op: 'state' }); } catch (e) {}
  if (!st || !st.available) { $('detectOff').hidden = false; $('detectOn').hidden = true; return; }
  show(st);
  if (st.results.sections) {             // (a page opened or reloaded after a run: its cells)
    const r = await (await fetch('detect/results.json')).json();
    for (const [id, cells] of Object.entries(r.sections)) runCells.set(id, cells);
    rebuildPoints(); drawCut();
  }
}

// ---- 2D: the channel in detail, the cells, the measuring cursor (view2d.js drawCut calls this after the picture) ----
function sectionUm(s) {               // texture units -> um along s and t (the frame's full size)
  const f = dstate ? dstate.frame : null;
  return f ? [f.w * f.pixel_um, f.h * f.pixel_um] : [1, s.aspect];
}
// The channel in full detail comes as tiles (detect_session.tile_png): TILE-pixel squares of the decoded frame at levels
// L = 0 (full detail) .. Lmax (the whole frame in one tile), each shrunk 2**L times. The view asks for the level whose
// pixels are about the screen's, only for the tiles it does not have; fetched tiles are kept (TILE_KEEP, least recently
// used dropped first), so zooming back or panning over a seen place shows it at once. Until a tile is in, the coarser
// tiles in hand are shown in its place ("Loading sharper image…"); with none, "Loading…". The whole frame (level Lmax)
// is always asked for first, so after the first moment there is always something to show.
const TILE_KEEP = 300, MAX_IN_FLIGHT = 4;
const tiles = new Map();              // key -> {state: 'loading' | 'ready' | 'failed', img}; least recently used first
let inFlight = 0, wanted = [];
const showLoading = text => { const m = $('detailMsg'); m.hidden = !text; if (text) m.textContent = text; };
const tileKey = (pv, L, x, y) => `${pv.id}|${pv.gen}|${params.channel}|${L}|${x}|${y}`;
function tileAt(key) {                // (and marks it recently used)
  const t = tiles.get(key);
  if (t) { tiles.delete(key); tiles.set(key, t); }
  return t;
}
function trimTiles() {
  for (const [k, t] of tiles) { if (tiles.size <= TILE_KEEP) break; if (t.state !== 'loading') tiles.delete(k); }
}
function pumpTiles(pv) {
  while (inFlight < MAX_IN_FLIGHT && wanted.length) {
    const [key, L, x, y] = wanted.shift();
    if (tiles.has(key)) continue;
    const t = { state: 'loading', img: null };
    tiles.set(key, t); inFlight++;
    fetch(`detect/tile?id=${pv.id}&gen=${pv.gen}&channel=${params.channel}&level=${L}&x=${x}&y=${y}`).then(async r => {
      if (!r.ok) throw new Error(String(r.status));
      const img = new Image(), url = URL.createObjectURL(await r.blob());
      // (the load event, not img.decode(): a page in a hidden window may put decoding off indefinitely)
      await new Promise((ok, bad) => { img.onload = ok; img.onerror = bad; img.src = url; });
      URL.revokeObjectURL(url);
      t.img = img; t.state = 'ready';
    }).catch(() => { t.state = 'failed'; })
      .finally(() => { inFlight--; trimTiles(); drawCut(); });
  }
}
function drawTiles(ctx, s, v, T, pv) {
  const [W, H] = pv.dims, TS = pv.tile || 512, dpr = window.devicePixelRatio || 1;
  const Lmax = Math.max(0, Math.ceil(Math.log2(Math.max(W, H) / TS)));
  // the part of the section on screen, in texture units
  const r = cut.getBoundingClientRect(), [a, b, c, d, e, f] = T, det = a * d - b * c;
  const toTex = (x, y) => { const X = (x - v.ox) / v.k - e, Y = (y - v.oy) / v.k - f; return [(d * X - c * Y) / det, (a * Y - b * X) / det]; };
  const corners = [toTex(0, 0), toTex(r.width, 0), toTex(0, r.height), toTex(r.width, r.height)];
  const clamp = q => Math.max(0, Math.min(1, q));
  const s0 = clamp(Math.min(...corners.map(p => p[0]))), s1 = clamp(Math.max(...corners.map(p => p[0])));
  const t0 = clamp(Math.min(...corners.map(p => p[1]))), t1 = clamp(Math.max(...corners.map(p => p[1])));
  if (s1 <= s0 || t1 <= t0) { showLoading(''); return; }
  // the level whose pixels are about the screen's (the sharper one when between two)
  const perDevS = W / (Math.hypot(a, b) * v.k * dpr), perDevT = H / (Math.hypot(c, d) * v.k * dpr);
  const L = Math.max(0, Math.min(Lmax, Math.floor(Math.log2(Math.max(1e-9, Math.min(perDevS, perDevT))))));
  const span = lev => TS * 2 ** lev;                                 // frame pixels per tile side at a level
  const range = lev => [Math.floor(s0 * W / span(lev)), Math.floor((s1 * W - 1e-6) / span(lev)),
                        Math.floor(t0 * H / span(lev)), Math.floor((t1 * H - 1e-6) / span(lev))];
  const pad = 0.6 / (Math.sqrt(Math.abs(det)) * v.k);                // (a hair of overlap: no seams between tiles)
  ctx.save(); ctx.transform(...T); ctx.imageSmoothingEnabled = true;
  // coarse to fine: each level's tiles in hand are painted over the coarser ones
  for (let lev = Lmax; lev >= L; lev--) {
    const [x0, x1, y0, y1] = range(lev);
    for (let y = y0; y <= y1; y++) for (let x = x0; x <= x1; x++) {
      const t = tileAt(tileKey(pv, lev, x, y));
      if (!t || t.state !== 'ready') continue;
      const u0 = x * span(lev) / W, v0 = y * span(lev) / H;
      const u1 = Math.min(1, (x + 1) * span(lev) / W), v1 = Math.min(1, (y + 1) * span(lev) / H);
      ctx.drawImage(t.img, u0 - pad, v0 - pad, u1 - u0 + 2 * pad, v1 - v0 + 2 * pad);
    }
  }
  ctx.restore();
  // what to ask for: the whole frame first, then this level's tiles, nearest the middle of the screen first
  const need = [], [x0, x1, y0, y1] = range(L), cx = (x0 + x1) / 2, cy = (y0 + y1) / 2;
  for (let y = y0; y <= y1; y++) for (let x = x0; x <= x1; x++) need.push([tileKey(pv, L, x, y), L, x, y]);
  need.sort((p, q) => Math.hypot(p[2] - cx, p[3] - cy) - Math.hypot(q[2] - cx, q[3] - cy));
  const [tx0, tx1, ty0, ty1] = range(Lmax);
  const top = [];
  for (let y = ty0; y <= ty1; y++) for (let x = tx0; x <= tx1; x++) top.push([tileKey(pv, Lmax, x, y), Lmax, x, y]);
  wanted = [...top, ...need].filter(([k]) => !tiles.has(k));
  pumpTiles(pv);
  // the message: what is still missing at this level, and whether something coarser stands in for it
  let missing = 0, bare = 0;
  for (const [k, lev, x, y] of need) {
    const t = tiles.get(k);
    if (t && t.state !== 'loading') continue;                       // (ready, or failed: nothing to wait for)
    missing++;
    let covered = false;
    for (let up = lev + 1; up <= Lmax && !covered; up++) {
      const k2 = 2 ** (up - lev), t2 = tiles.get(tileKey(pv, up, Math.floor(x / k2), Math.floor(y / k2)));
      covered = !!t2 && t2.state === 'ready';
    }
    if (!covered) bare++;
  }
  showLoading(!missing ? '' : bare ? 'Loading…' : 'Loading sharper image…');
}

export function drawDetectLayer(ctx, s, v) {
  const id = state.selected, T = pictureTransform(s), pv = dstate && dstate.preview;
  if (pvActive && pv && $('dDetail').checked && pv.id === id && pv.dims && pv.gen) drawTiles(ctx, s, v, T, pv);
  else if (pvActive && pv && $('dDetail').checked && id !== null && !pv.error) {
    // (the preview is on but this section's channel is still being read: its picture will look different, one channel)
    const ch = dstate.channels[params.channel];
    showLoading(`Loading ${ch ? ch.name : 'the channel'}…`);
  } else showLoading('');
  const cells = pvCells.get(id) || runCells.get(id);
  if (cells && cells.st.length) {
    const [us, ut] = sectionUm(s), det = Math.abs(T[0] * T[3] - T[1] * T[2]);
    ctx.save(); ctx.transform(...T);
    ctx.lineWidth = 1.5 / (v.k * Math.sqrt(det));
    ctx.strokeStyle = pvCells.has(id) ? '#ffe066' : '#7cf29c';
    ctx.beginPath();
    for (const [cs, ct, d] of cells.st) {
      const rs = Math.max(d / 2 / us, 0), rt = Math.max(d / 2 / ut, 0);
      ctx.moveTo(cs + rs, ct); ctx.ellipse(cs, ct, rs, rt, 0, 0, 2 * Math.PI);
    }
    ctx.stroke(); ctx.restore();
  }
  if (gauge && gauge.at) drawGauge(ctx, s, v, T);
}

// ---- the round cursor that measures a cell: the wheel sizes it, a click sets the smallest / largest size ----------
let gauge = null;                     // {which: 'min_um' | 'max_um', d: um, at: [x, y] css px in the panel}
function setGauge(g) {
  gauge = g;
  $('dMinG').classList.toggle('on', !!gauge && gauge.which === 'min_um');
  $('dMaxG').classList.toggle('on', !!gauge && gauge.which === 'max_um');
  if (gauge) $('where').innerHTML = `<span class="dim">Size the circle to a ${gauge.which === 'min_um' ? 'smallest' : 'largest'} cell with ` +
                                     'the mouse wheel, then click to use it. Esc cancels.</span>';
  else $('where').innerHTML = '<span class="dim">Point at the section to name the region there. Wheel zooms, drag pans.</span>';
  cut.style.cursor = gauge ? 'none' : '';
  drawCut();
}
function startGauge(which) {
  if (state.selected === null) return;
  setGauge(gauge && gauge.which === which ? null : { which, d: params[which], at: null });
}
$('dMinG').addEventListener('click', () => startGauge('min_um'));
$('dMaxG').addEventListener('click', () => startGauge('max_um'));
export function cancelGauge() { if (gauge) setGauge(null); }
function umPerScreenPx(s, v, T) {
  const [us, ut] = sectionUm(s);
  const ks = Math.hypot(T[0], T[1]) * v.k / us, kt = Math.hypot(T[2], T[3]) * v.k / ut;   // screen px per um along s, t
  return 2 / (ks + kt);
}
function drawGauge(ctx, s, v, T) {
  const dpr = window.devicePixelRatio || 1, r = gauge.d / 2 / umPerScreenPx(s, v, T), [x, y] = gauge.at;
  ctx.save(); ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.strokeStyle = '#ffd166'; ctx.lineWidth = 1.5;
  ctx.beginPath(); ctx.arc(x, y, Math.max(1, r), 0, 2 * Math.PI); ctx.stroke();
  ctx.beginPath(); ctx.moveTo(x - 3, y); ctx.lineTo(x + 3, y); ctx.moveTo(x, y - 3); ctx.lineTo(x, y + 3); ctx.stroke();
  ctx.font = '12px Segoe UI, sans-serif'; ctx.fillStyle = '#ffd166';
  ctx.fillText(`⌀ ${gauge.d.toFixed(1)} µm`, x + r + 6, y + 4);
  ctx.restore();
}
// (view2d.js asks these first; true: the event was the cursor's)
export function gaugeWheel(e) {
  if (!gauge) return false;
  e.preventDefault();
  gauge.d = Math.max(0.5, Math.min(500, gauge.d * Math.exp(-e.deltaY * 0.0015)));
  drawCut(); return true;
}
export function gaugeMove(e) {
  if (!gauge) return false;
  const r = cut.getBoundingClientRect(); gauge.at = [e.clientX - r.left, e.clientY - r.top]; drawCut(); return true;
}
export function gaugeDown(e) {
  if (!gauge) return false;
  if (e.button === 0) {
    const which = gauge.which, d = Math.round(gauge.d * 2) / 2;
    setGauge(null);
    if (which === 'min_um' && d >= params.max_um) params.max_um = d + 1;
    if (which === 'max_um' && d <= params.min_um) params.min_um = Math.max(0.5, d - 1);
    setParam(which, d);
  }
  return true;
}

// ---- 3D: the cells as dots; loaded .csv files ---------------------------------------------------------------------
// (cells are drawn last and over everything, like an overlay: behind dozens of see-through sections they would fade away)
const dotMaterial = color => new THREE.PointsMaterial({ size: 3, sizeAttenuation: false, color, transparent: true, depthTest: false, depthWrite: false });
function dots(color) { const p = new THREE.Points(new THREE.BufferGeometry(), dotMaterial(color)); p.frustumCulled = false; p.renderOrder = 20; return p; }
const runPoints = dots(0x7cf29c), pvPoints = dots(0xffe066);   // (added to the scene by startDetect)
function setPositions(points, lists) {
  let n = 0; for (const l of lists) n += l.length;
  const a = new Float32Array(n * 3); let i = 0;
  for (const l of lists) for (const p of l) { a[i++] = p[0]; a[i++] = p[1]; a[i++] = p[2]; }
  points.geometry.dispose(); points.geometry = new THREE.BufferGeometry();
  points.geometry.setAttribute('position', new THREE.BufferAttribute(a, 3));
}
function rebuildPoints() {
  setPositions(runPoints, [...runCells.values()].map(c => c.atlas));
  setPositions(pvPoints, [...pvCells.values()].map(c => c.atlas));
  showPoints();
}
const loaded = [];                    // {name, marker, points, swatch}
const PALETTE = [0xff6b6b, 0x4dabf7, 0xffa94d, 0xda77f2, 0x69db7c, 0xf783ac, 0x66d9e8, 0xffd43b];
function showPoints() {
  const on = $('d3d').checked;
  runPoints.visible = pvPoints.visible = on;
  for (const s of loaded) s.points.visible = on && s.show;
  draw();
}
$('d3d').addEventListener('change', showPoints);
$('dLoad').addEventListener('click', () => $('dLoadFile').click());
$('dLoadFile').addEventListener('change', async () => {
  for (const file of $('dLoadFile').files) {
    try { addCsv(file.name, await file.text()); }
    catch (e) { alert(`${file.name}: ${e.message}`); }
  }
  $('dLoadFile').value = '';
});
function addCsv(name, text) {
  // NeuroInfo's _points.csv: two header rows; 'Atlas' in the first names the atlas x, y, z columns; the marker is column 0
  // (the numbers come before the region names, so splitting at commas is safe up to them)
  const lines = text.split(/\r?\n/);
  const head = lines[0].split(','), ax = head.indexOf('Atlas');
  if (ax < 0) throw new Error('not a NeuroInfo points file (no "Atlas" columns)');
  const groups = new Map();
  for (let i = 2; i < lines.length; i++) {
    const f = lines[i].split(',');
    if (f.length <= ax + 2) continue;
    const p = [+f[ax], +f[ax + 1], +f[ax + 2]];
    if (!p.every(Number.isFinite)) continue;
    if (!groups.has(f[0])) groups.set(f[0], []);
    groups.get(f[0]).push(p);
  }
  if (!groups.size) throw new Error('no cells in it');
  for (const [marker, pts] of groups) {
    const color = PALETTE[loaded.length % PALETTE.length];
    const points = dots(color);
    setPositions(points, [pts]); scene.add(points);
    loaded.push({ name, marker, points, show: true, color, count: pts.length });
  }
  listLoaded(); showPoints();
}
function listLoaded() {
  const box = $('dLoaded'); box.innerHTML = '';
  loaded.forEach((s, i) => {
    const row = document.createElement('div'); row.className = 'set';
    row.innerHTML = `<input type="checkbox"${s.show ? ' checked' : ''}><span class="swatch" style="background:#${s.color.toString(16).padStart(6, '0')}"></span>` +
      `<span class="name" title="${s.name}: ${s.marker}">${s.marker || '(no marker)'} · ${fmtN(s.count)} <span class="dim">${s.name}</span></span><button title="Remove">✕</button>`;
    row.querySelector('input').addEventListener('change', e => { s.show = e.target.checked; showPoints(); });
    row.querySelector('button').addEventListener('click', () => {
      scene.remove(s.points); s.points.geometry.dispose(); s.points.material.dispose(); loaded.splice(i, 1); listLoaded(); draw();
    });
    box.appendChild(row);
  });
}

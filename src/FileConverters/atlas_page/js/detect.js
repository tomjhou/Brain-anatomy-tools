// Cell detection (detect_session.py through POST /detect; the finding is cell_detect.py's): the left panel's "Cell
// detection", the found cells drawn on the selected section in 2D (with the channel itself in full detail over the
// picture) and as dots in 3D, the round cursor that measures cell sizes, and NeuroInfo-style _points.csv files loaded
// into the 3D view (any: NeuroInfo's own, or one exported here; this part works without a detection session too).
//
// One channel per run. The preview shows the selected section's cells with the current settings (the section is read in
// full once; changing a setting then re-finds its cells, a few seconds at full size). "Find cells in all sections" runs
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
let pvActive = false;                 // a preview was asked for: settings changes and (if following) section changes redo it

// ---- requests ------------------------------------------------------------------------------------------------------
async function post(body) {
  const r = await fetch('detect', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
  if (r.status === 404) return null;
  return r.json();
}
function saveParams() { try { localStorage.setItem(SETTINGS_KEY, JSON.stringify(params)); } catch (e) {} }
function preview() {
  if (state.selected === null || !dstate) return;
  pvActive = true;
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
  params[key] = value; saveParams(); fillControls();
  if (pvActive) preview();
}
$('dThr').addEventListener('input', () => { $('dThrN').value = $('dThr').value; });
$('dThr').addEventListener('change', () => setParam('threshold', +$('dThr').value));     // (on release: each preview takes seconds)
$('dThrN').addEventListener('change', () => setParam('threshold', +$('dThrN').value));
$('dMin').addEventListener('change', () => setParam('min_um', +$('dMin').value));
$('dMax').addEventListener('change', () => setParam('max_um', +$('dMax').value));
$('dBg').addEventListener('change', () => setParam('background_um', +$('dBg').value));
$('dSm').addEventListener('change', () => setParam('smooth_um', +$('dSm').value));
$('dChannel').addEventListener('change', () => { setParam('channel', +$('dChannel').value); drawCut(); });
$('dPreview').addEventListener('click', preview);
$('dDetail').addEventListener('change', () => { detail.img = null; drawCut(); });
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
  if (pv.busy) pvs.textContent = pv.id === state.selected || pv.id === null ? 'Finding the cells in this section…' : 'Reading the section…';
  else if (pv.error) { pvs.textContent = pv.error; pvs.className = 'astatus bad'; }
  else if (pv.cells !== null) {
    const label = sections.get(pv.id)?.label || pv.id;
    pvs.textContent = `Section ${label.split(':')[0]}: ${fmtN(pv.cells)} cells`;
  } else pvs.textContent = 'Select a section and preview it to see what these settings find.';
  if (pv.levels && pv.levels.signal_max) {
    const top = Math.max(1000, Math.ceil(pv.levels.signal_max / 500) * 500);
    if (+$('dThr').max !== top) { $('dThr').max = top; $('dThr').value = params.threshold; }
  }
  $('dPreview').disabled = state.selected === null;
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

// a new section selected (scene3d.select): its preview, when following
export function onSectionSelected() {
  if (dstate) $('dPreview').disabled = state.selected === null;
  detail.img = null;
  if (pvActive && $('dFollow').checked && state.selected !== null) preview();
}

// ---- the server's news (main.js passes 'detect*' events here) ------------------------------------------------------
export function onDetectEvent(msg) {
  if (msg.kind === 'detect') show(msg.state);
  else if (msg.kind === 'detect_cells') {
    (msg.preview ? pvCells : runCells).set(String(msg.id), msg.cells);
    if (msg.preview) { for (const k of [...pvCells.keys()]) if (k !== String(msg.id)) pvCells.delete(k); detail.img = null; }
    rebuildPoints();
    if (String(msg.id) === state.selected) drawCut();
  } else if (msg.kind === 'detect_clear') { runCells.clear(); rebuildPoints(); drawCut(); }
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
const detail = { img: null, rect: null, key: '', busy: false, again: false, timer: null };
const showLoading = on => { $('detailMsg').hidden = !on; };   // (centred in the 2D panel while the sharper picture is on its way)
function sectionUm(s) {               // texture units -> um along s and t (the frame's full size)
  const f = dstate ? dstate.frame : null;
  return f ? [f.w * f.pixel_um, f.h * f.pixel_um] : [1, s.aspect];
}
export function drawDetectLayer(ctx, s, v) {
  const id = state.selected, T = pictureTransform(s);
  if (dstate && $('dDetail').checked && dstate.preview.id === id && !dstate.preview.busy) {
    if (detail.img && detail.rect) {
      const [s0, t0, s1, t1] = detail.rect;
      ctx.save(); ctx.transform(...T); ctx.imageSmoothingEnabled = false;
      ctx.drawImage(detail.img, s0, t0, s1 - s0, t1 - t0); ctx.restore();
    }
    askDetail(s, v, T);
  } else showLoading(false);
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

function askDetail(s, v, T) {         // (the part of the section on screen, at the screen's resolution; one request at a time)
  const r = cut.getBoundingClientRect(), [a, b, c, d, e, f] = T, det = a * d - b * c;
  const toTex = (x, y) => { const X = (x - v.ox) / v.k - e, Y = (y - v.oy) / v.k - f; return [(d * X - c * Y) / det, (a * Y - b * X) / det]; };
  const pts = [toTex(0, 0), toTex(r.width, 0), toTex(0, r.height), toTex(r.width, r.height)];
  const clamp = x => Math.max(0, Math.min(1, x));
  const s0 = clamp(Math.min(...pts.map(p => p[0]))), s1 = clamp(Math.max(...pts.map(p => p[0])));
  const t0 = clamp(Math.min(...pts.map(p => p[1]))), t1 = clamp(Math.max(...pts.map(p => p[1])));
  if (s1 <= s0 || t1 <= t0) return;
  const scr = v.k * Math.sqrt(Math.abs(det));                        // screen px per texture unit (about)
  const w = Math.min(2048, Math.ceil((s1 - s0) * scr * devicePixelRatio)), h = Math.min(2048, Math.ceil((t1 - t0) * scr * devicePixelRatio));
  const key = [state.selected, params.channel, s0, t0, s1, t1, w, h].map(x => typeof x === 'number' ? x.toFixed(4) : x).join(',');
  if (key === detail.key) return;
  showLoading(true);
  clearTimeout(detail.timer);
  detail.timer = setTimeout(async () => {                            // (after the view settles: 150 ms)
    if (detail.busy) { detail.again = true; return; }                // (asked again when the one under way is in)
    detail.busy = true; detail.key = key;
    try {
      const q = `id=${state.selected}&channel=${params.channel}&s0=${s0}&t0=${t0}&s1=${s1}&t1=${t1}&w=${w}&h=${h}`;
      const resp = await fetch('detect/view.png?' + q);
      if (resp.ok) {
        const rect = (resp.headers.get('X-Rect') || '').split(',').map(Number);
        const img = new Image(), url = URL.createObjectURL(await resp.blob());
        img.src = url; await img.decode(); URL.revokeObjectURL(url);
        if (key === detail.key) { detail.img = img; detail.rect = rect.length === 4 ? rect : [s0, t0, s1, t1]; drawCut(); }
      }
    } catch (e) {}
    detail.busy = false;
    if (detail.again) { detail.again = false; drawCut(); }       // (the view moved meanwhile: its picture next)
    else showLoading(false);
  }, 150);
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

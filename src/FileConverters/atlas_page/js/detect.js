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
import { displayTransform, drawCut, cut } from './view2d.js';
import { drawTileLayer, drawFrameTiles, showLoading } from './tiles.js';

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
  if (key === 'threshold' && hist && hist.kind === 'signal') drawHist();     // (its line on the histogram)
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
$('dSignal').addEventListener('change', () => { showSignalKey(); drawCut(); });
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
// the preview's slow steps (reading, decoding, preparing: the server says which), with their seconds counting up
let stageStart = 0, stageTick = null;
function stageLine() {
  const pv = dstate && dstate.preview;
  if (!pvActive || !pv || !pv.busy || !pv.stage) return null;
  return `${pv.stage}… ${Math.max(0, Math.round((performance.now() - stageStart) / 1000))} s`;
}
function tickStage() {
  const text = stageLine();
  if (text) $('dPvStatus').textContent = text;
  else { clearInterval(stageTick); stageTick = null; }
}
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
  else if (pv.busy && pv.stage) {
    stageStart = performance.now() - (pv.stage_s || 0) * 1000;
    pvs.textContent = stageLine();
    if (!stageTick) stageTick = setInterval(tickStage, 1000);
  }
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
  showSignalKey();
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
  if (st.results.sections) await reloadRunCells();     // (a page opened or reloaded after a run: its cells)
}
// the run's cells as the Section Assembler has them (also after other transforms were loaded: their atlas places changed)
export async function reloadRunCells() {
  if (!dstate || !dstate.available) return;
  const r = await (await fetch('detect/results.json')).json();
  runCells.clear();
  for (const [id, cells] of Object.entries(r.sections)) runCells.set(id, cells);
  rebuildPoints(); drawCut();
}

// ---- 2D: the channel in detail, the cells, the measuring cursor (view2d.js drawCut calls this after the picture) ----
function sectionUm(s) {               // texture units -> um along s and t (the frame's full size)
  const f = dstate ? dstate.frame : null;
  return f ? [f.w * f.pixel_um, f.h * f.pixel_um] : [1, s.aspect];
}
// The channel in full detail comes as tiles (detect_session.tile_png; tiles.js draws them): the whole frame is always
// asked for first, so after the first moment there is always something to show ("Loading sharper image…" over it).
// "Show brightness above surroundings": the preview's signal instead (tiles of the same frame, show=signal), once it is
// measured for this channel; until then the picture, with a note.
const signalReady = pv => !!pv && !!pv.sig_gen && pv.sig_channel === params.channel;
let lastDone = null;                  // the last layer whose tiles were all in: shown under a new one (new levels) while it comes
function drawTiles(ctx, s, v, T, pv) {
  const [W, H] = pv.dims, sig = $('dSignal').checked && signalReady(pv);
  const own = ownLevels(sig ? 'signal' : 'picture');
  const lv = own ? `&lo=${own[0]}&hi=${own[1]}` : '';
  const base = sig ? `det|sig|${pv.id}|${pv.gen}|${pv.sig_gen}|${params.channel}|` : `det|${pv.id}|${pv.gen}|${params.channel}|`;
  const layer = {
    prefix: base + (own ? `${own[0]}|${own[1]}|` : ''), base,
    W, H, tile: pv.tile || 512, top: true,
    url: (L, x, y) => `detect/tile?id=${pv.id}&gen=${pv.gen}&channel=${params.channel}&level=${L}&x=${x}&y=${y}` +
                      (sig ? `&show=signal&sg=${pv.sig_gen}` : '') + lv };
  if (lastDone && lastDone.base === base && lastDone.prefix !== layer.prefix)
    drawTileLayer(ctx, s, v, T, Object.assign({}, lastDone, { ask: false }));
  const got = drawTileLayer(ctx, s, v, T, layer);
  if (!got.missing) lastDone = layer;
  if ($('dSignal').checked && !sig) showLoading('Measuring the brightness above the surroundings…');
  else showLoading(!got.missing ? '' : got.bare ? 'Loading…' : 'Loading sharper image…');
  showLevels(pv, sig);
}

// ---- the 2D picture's black and white levels: the tissue's histogram with a slider for each ------------------------
// Without the page's own levels each section has its own (detect_session: 1st..99.9th percentile of its tissue; above
// surroundings: 0..its 99.5th percentile). Moved, they are kept per channel (and per picture / above surroundings), for
// every section, in this browser, until Auto.
const LEVELS_KEY = 'atlas3d.detectLevels';
let levels = { picture: {}, signal: {} };
try { Object.assign(levels, JSON.parse(localStorage.getItem(LEVELS_KEY) || '{}')); } catch (e) {}
const saveLevels = () => { try { localStorage.setItem(LEVELS_KEY, JSON.stringify(levels)); } catch (e) {} };
const ownLevels = kind => levels[kind][params.channel] || null;
let hist = null, histKey = '', histAsked = '';      // the histogram shown, what it is of, and the one asked for
function showLevels(pv, sig) {
  const kind = sig ? 'signal' : 'picture';
  const key = `${pv.id}|${pv.gen}|${params.channel}|${kind}|${sig ? pv.sig_gen : ''}`;
  if ($('dLevels').hidden) { $('dLevels').hidden = false; if (histKey === key) fillLevels(); }   // (drawn while hidden: no size)
  if (key !== histKey && key !== histAsked) {
    histAsked = key;
    post({ op: 'histogram', id: pv.id, gen: pv.gen, channel: params.channel, show: kind }).then(h => {
      if (histAsked !== key) return;
      histAsked = '';
      if (!h || h.error) return;
      hist = Object.assign(h, { kind }); histKey = key; fillLevels();
    });
  }
}
function hideLevels() { $('dLevels').hidden = true; }
function levelsNow() { return hist ? ownLevels(hist.kind) || hist.auto : null; }
const toSlider = x => Math.round(1000 * (x - hist.range[0]) / (hist.range[1] - hist.range[0]));
const fromSlider = k => hist.range[0] + (hist.range[1] - hist.range[0]) * k / 1000;
function fillLevels() {
  if (!hist) return;
  const [lo, hi] = levelsNow();
  for (const [id, x] of [['dBlack', lo], ['dWhite', hi]]) {
    if (document.activeElement !== $(id)) $(id).value = toSlider(x);
    if (document.activeElement !== $(id + 'N')) $(id + 'N').value = Math.round(x);
  }
  $('dAuto').disabled = !ownLevels(hist.kind);
  $('dLevelsNote').textContent = ownLevels(hist.kind) ? 'your levels, every section' : "this section's own";
  drawHist();
}
function drawHist() {
  const c = $('dHist'), dpr = window.devicePixelRatio || 1, w = c.clientWidth, h = c.clientHeight;
  if (!hist || !w) return;
  c.width = Math.round(w * dpr); c.height = Math.round(h * dpr);
  const g = c.getContext('2d'); g.setTransform(dpr, 0, 0, dpr, 0, 0); g.clearRect(0, 0, w, h);
  const n = hist.counts.length, top = Math.max(1, ...hist.counts.map(Math.log1p));
  const X = x => w * (x - hist.range[0]) / (hist.range[1] - hist.range[0]);
  const [lo, hi] = levelsNow();
  // the ramp from black to white under the bars, then the bars (log of the count)
  const ramp = g.createLinearGradient(X(lo), 0, X(hi), 0);
  ramp.addColorStop(0, 'rgba(255,255,255,0)'); ramp.addColorStop(1, 'rgba(255,255,255,0.16)');
  g.fillStyle = ramp; g.fillRect(Math.max(0, X(lo)), 0, w - Math.max(0, X(lo)), h);
  for (let i = 0; i < n; i++) {                  // (bars outside black..white dimmed: they show all black or all white)
    const bh = (h - 2) * Math.log1p(hist.counts[i]) / top, x0 = hist.range[0] + (hist.range[1] - hist.range[0]) * (i + 0.5) / n;
    g.fillStyle = x0 < lo || x0 > hi ? '#4b566b' : '#8fa3c7';
    g.fillRect(i * w / n, h - bh, Math.max(1, w / n - 0.5), bh);
  }
  const line = (x, color, dash, width) => {
    const at = Math.round(X(x)) + 0.5;
    g.setLineDash(dash || []);
    if (!dash) { g.strokeStyle = 'rgba(0,0,0,0.8)'; g.lineWidth = (width || 1) + 2; g.beginPath(); g.moveTo(at, 0); g.lineTo(at, h); g.stroke(); }
    g.strokeStyle = color; g.lineWidth = width || 1; g.beginPath(); g.moveTo(at, 0); g.lineTo(at, h); g.stroke();
  };
  if (ownLevels(hist.kind)) { line(hist.auto[0], 'rgba(255,255,255,0.4)', [2, 3]); line(hist.auto[1], 'rgba(255,255,255,0.4)', [2, 3]); }
  if (hist.kind === 'signal') line(params.threshold, '#ffe066', [4, 3]);      // (the threshold: what counts as a cell)
  line(lo, '#ffffff', null, 2); line(hi, '#ffffff', null, 2);
  g.setLineDash([]); g.lineWidth = 1;
}
let levelsTimer = null;
function setLevels(lo, hi, which, final) {
  if (!hist) return;
  if (!(hi > lo)) { if (which === 'black') lo = hi - 1; else hi = lo + 1; }
  levels[hist.kind][params.channel] = [Math.round(lo), Math.round(hi)];
  fillLevels();
  if (final) { clearTimeout(levelsTimer); levelsTimer = null; saveLevels(); drawCut(); }
  else if (!levelsTimer) levelsTimer = setTimeout(() => { levelsTimer = null; drawCut(); }, 120);   // (dragging: a few a second)
}
for (const [which, id] of [['black', 'dBlack'], ['white', 'dWhite']]) {
  const set = final => {
    const [lo, hi] = levelsNow(), x = fromSlider(+$(id).value);
    setLevels(which === 'black' ? x : lo, which === 'white' ? x : hi, which, final);
  };
  $(id).addEventListener('input', () => set(false));
  $(id).addEventListener('change', () => set(true));
  $(id + 'N').addEventListener('change', () => {
    const x = +$(id + 'N').value, [lo, hi] = levelsNow() || [0, 0];
    if (Number.isFinite(x)) setLevels(which === 'black' ? x : lo, which === 'white' ? x : hi, which, true);
  });
}
$('dAuto').addEventListener('click', () => {
  if (!hist) return;
  delete levels[hist.kind][params.channel]; saveLevels(); fillLevels(); drawCut();
});
function showSignalKey() {
  const pv = dstate && dstate.preview, key = $('dSignalKey');
  key.hidden = !$('dSignal').checked;
  if (key.hidden) return;
  const white = pv && pv.levels && pv.levels.signal_white;
  key.textContent = !pvActive ? 'Turn the preview on to see it.' : !white || !signalReady(pv) ? 'Not measured yet.' :
    `Black: no brighter than the surroundings. White: ${fmtN(Math.round(white))} or more above them. ` +
    `Your threshold: ${fmtN(params.threshold)}.`;
}

export function drawDetectLayer(ctx, s, v) {
  const id = state.selected, T = displayTransform(s, id), pv = dstate && dstate.preview;      // (where the picture is drawn)
  const detail = $('dDetail').checked || $('dSignal').checked;
  const tiled = pvActive && pv && detail && pv.id === id && pv.dims && pv.gen;
  if (!tiled) hideLevels();                      // (the levels are the detail tiles': shown only with them)
  if (tiled) drawTiles(ctx, s, v, T, pv);
  else if (pvActive && pv && detail && id !== null && !pv.error) {
    // (the preview is on but this section's channel is still being read: its picture will look different, one channel)
    const ch = dstate.channels[params.channel];
    showLoading(`Loading ${ch ? ch.name : 'the channel'}…`);
  } else if (id !== null) drawFrameTiles(ctx, s, v, T, id);          // (the normal view: sharper as it zooms in)
  else showLoading('');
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

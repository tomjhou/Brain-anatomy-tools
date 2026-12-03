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
// the kept cells (Keep, or a run), by marker: marker id -> Map(section id -> {st, atlas}); markers hidden in D (2D, 3D)
const keptCells = new Map();
const keptOf = mid => { if (!keptCells.has(mid)) keptCells.set(mid, new Map()); return keptCells.get(mid); };
const hiddenMarkers = new Set();
const markerList = () => (dstate && dstate.markers) || [];
let shownActive = null;               // the marker whose settings C shows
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

// the threshold slider is square-root: its position (0..SQ) is the square root of the threshold's place between thrLo and
// thrHi, so the low thresholds, where most cells are decided, take most of its length (the box beside it is exact)
const SQ = 1000;
let thrLo = 1000, thrHi = 20000, thrStep = 50;
const thrToSlider = v => Math.round(SQ * Math.sqrt(Math.min(1, Math.max(0, (v - thrLo) / (thrHi - thrLo)))));
const thrFromSlider = k => Math.min(thrHi, thrLo + Math.round((thrHi - thrLo) * (k / SQ) ** 2 / thrStep) * thrStep);
function fillControls() {
  $('dThr').value = thrToSlider(params.threshold); $('dThrN').value = params.threshold;
  $('dMin').value = params.min_um; $('dMax').value = params.max_um;
  $('dBg').value = params.background_um; $('dSm').value = params.smooth_um;
}
function setParam(key, value) {
  if (!Number.isFinite(value)) return;
  if (key === 'threshold' && dstate?.min_known !== false) value = Math.max(minThreshold(), value);   // (lower would count nearly all tissue as cells)
  params[key] = value; saveParams(); fillControls();
  if (key === 'threshold' && hist && hist.kind === 'signal') drawHist();     // (its line on the histogram)
  if (pvActive) preview();
}
let thrTimer = null;                  // (dragging the threshold: at most ten previews a second; the newest wins)
$('dThr').addEventListener('input', () => {
  $('dThrN').value = thrFromSlider(+$('dThr').value);
  if (!thrTimer) thrTimer = setTimeout(() => { thrTimer = null; setParam('threshold', thrFromSlider(+$('dThr').value)); }, 100);
});
$('dThr').addEventListener('change', () => { clearTimeout(thrTimer); thrTimer = null; setParam('threshold', thrFromSlider(+$('dThr').value)); });
$('dThrN').addEventListener('change', () => setParam('threshold', +$('dThrN').value));
$('dMin').addEventListener('change', () => setParam('min_um', +$('dMin').value));
$('dMax').addEventListener('change', () => setParam('max_um', +$('dMax').value));
$('dBg').addEventListener('change', () => setParam('background_um', +$('dBg').value));
$('dSm').addEventListener('change', () => setParam('smooth_um', +$('dSm').value));
$('dChannel').addEventListener('change', () => { setParam('channel', +$('dChannel').value); drawCut(); });
// the channel picker shown in its place: each channel's display colour as a square before its name; it sets the hidden
// select (#dChannel), whose change does the rest
const swatch = c => `<span class="sw" style="background: rgb(${c.color.join(',')})"></span>`;
const escHtml = x => String(x).replace(/[&<>"]/g, ch => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' })[ch]);
function fillChannelPicker(channels) {
  const i = +$('dChannel').value || 0, c = channels[i];
  if (!c) return;
  $('dChanBtn').querySelector('.sw').style.background = `rgb(${c.color.join(',')})`;
  $('dChanBtn').querySelector('.nm').textContent = c.name;
  $('dChanList').innerHTML = channels.map((ch, k) =>
    `<div role="option" data-i="${k}"${k === i ? ' class="sel" aria-selected="true"' : ''}>${swatch(ch)}${escHtml(ch.name)}</div>`).join('');
}
$('dChanBtn').addEventListener('click', e => { e.stopPropagation(); $('dChanList').hidden = !$('dChanList').hidden; });
$('dChanList').addEventListener('click', e => {
  const item = e.target.closest('[data-i]');
  if (!item) return;
  $('dChanList').hidden = true;
  if ($('dChannel').value === item.dataset.i) return;
  $('dChannel').value = item.dataset.i;
  $('dChannel').dispatchEvent(new Event('change'));
  if (dstate) fillChannelPicker(dstate.channels);
});
document.addEventListener('click', e => { if (!e.target.closest('#dChanPick')) $('dChanList').hidden = true; });
document.addEventListener('keydown', e => { if (e.key === 'Escape') $('dChanList').hidden = true; });
function setPreview(on) {
  pvActive = on;
  $('dPreview').classList.toggle('on', on);
  $('dPreview').textContent = on ? 'Preview: on' : 'Preview: off';
  if (on) preview();
  else { pvCells.clear(); rebuildPoints(); drawCut(); }
  if (dstate) show(dstate);
}
$('dPreview').addEventListener('click', () => setPreview(!pvActive));
// opening C turns the preview on; folding C turns it off again
$('detectBox').addEventListener('toggle', () => { if ($('detectBox').open !== pvActive) setPreview($('detectBox').open); });
// the 2D picture (More settings): this channel at full resolution (the decoded tiles), or all channels as elsewhere
const channelOnly = () => document.querySelector('input[name=d2d]:checked')?.value !== 'all';
for (const r of document.querySelectorAll('input[name=d2d]')) r.addEventListener('change', () => {
  $('d2dNote').hidden = channelOnly(); drawCut();
});
$('dSignal').addEventListener('change', () => { showSignalKey(); drawCut(); });
// settings the server would treat as the same (its threshold no lower than the floor)
const PKEYS = ['channel', 'skip', 'threshold', 'min_um', 'max_um', 'background_um', 'smooth_um'];
function sameParams(a, b) {
  const thr = x => Math.max(minThreshold(), +x.threshold);
  return PKEYS.every(k => k === 'threshold' ? thr(a) === thr(b) : +a[k] === +b[k]);
}
// ---- markers: C's picker (each marker's own settings), D's rows (name, colour, symbol, shown, delete) ----------------
async function markerOp(body) {
  const st = await post(body);
  if (!st) return null;
  $('dMarkStatus').textContent = st.error || '';
  if (st.error) markerRowsKey = '';                    // (refused: D's rows show the markers as they are again)
  show(st);
  return st;
}
$('dMarkSel').addEventListener('change', () => markerOp({ op: 'marker_select', id: $('dMarkSel').value }));
$('dMarkAdd').addEventListener('click', () => markerOp({ op: 'marker_add', params }));
// a marker newly selected (here, or a page opened again): C shows its settings, and previews them
function adoptMarker(st) {
  if (st.active === shownActive) return;
  shownActive = st.active;
  const m = st.markers.find(x => x.id === st.active);
  if (m && m.params) {
    params = Object.assign({}, DEFAULTS, m.params); saveParams(); fillControls();
    $('dChannel').value = params.channel; fillChannelPicker(st.channels);
    if (hist && hist.kind === 'signal') drawHist();
    drawCut();
  }
  pvCells.clear(); rebuildPoints();
  if (pvActive) preview();
}
const hex = c => parseInt(c.slice(1), 16);
let markerRowsKey = '';
function showMarkers(st) {
  const ms = st.markers;
  const sel = $('dMarkSel'), opts = ms.map(m => `${m.id}|${m.name}|${m.cells}`).join(',');
  if (sel.dataset.key !== opts) {
    sel.dataset.key = opts;
    sel.innerHTML = ms.map(m => `<option value="${m.id}">${escHtml(m.name)}${m.cells ? ` (${fmtN(m.cells)} cells kept)` : ''}</option>`).join('');
  }
  sel.value = st.active;
  // D's rows: built again only when a marker comes, goes or changes (not while one of its boxes is being typed in)
  const key = ms.map(m => [m.id, m.name, m.color, m.symbol].join('|')).join(',') + '#' + st.active;
  const rows = $('dMarkers');
  if (key !== markerRowsKey && !rows.contains(document.activeElement)) {
    markerRowsKey = key;
    rows.innerHTML = '';
    for (const m of ms) {
      const r = document.createElement('div');
      r.className = 'mrow' + (m.id === st.active ? ' active' : ''); r.dataset.id = m.id;
      r.innerHTML = `<input type="checkbox" title="Show this marker's cells (2D and 3D)"${hiddenMarkers.has(m.id) ? '' : ' checked'}>` +
        `<input type="color" value="${m.color.toLowerCase()}" title="Its colour: the circles in 2D, the dots in 3D, and in NeuroInfo">` +
        `<select title="Its symbol in NeuroInfo">${st.symbols.map(s => `<option${s === m.symbol ? ' selected' : ''}>${s}</option>`).join('')}</select>` +
        `<input class="mname" type="text" value="${escHtml(m.name)}" title="Its name: NeuroInfo's marker name, and the .csv's first column">` +
        `<span class="mcount dim"></span><button title="Delete this marker and its kept cells">✕</button>`;
      const [chk, col, sym, name] = r.querySelectorAll('input, select');
      chk.addEventListener('change', () => { if (chk.checked) hiddenMarkers.delete(m.id); else hiddenMarkers.add(m.id); rebuildPoints(); drawCut(); });
      col.addEventListener('change', () => markerOp({ op: 'marker_edit', id: m.id, color: col.value }));
      sym.addEventListener('change', () => markerOp({ op: 'marker_edit', id: m.id, symbol: sym.value }));
      name.addEventListener('change', () => markerOp({ op: 'marker_edit', id: m.id, name: name.value }));
      name.addEventListener('keydown', e => { if (e.key === 'Enter') name.blur(); });
      r.querySelector('button').addEventListener('click', () => {
        if (m.cells && !confirm(`Delete ${m.name} and its ${fmtN(m.cells)} kept cells?`)) return;
        markerOp({ op: 'marker_delete', id: m.id });
      });
      rows.appendChild(r);
    }
  }
  for (const m of ms) {
    const r = rows.querySelector(`.mrow[data-id="${m.id}"]`);
    if (!r) continue;
    const el = r.querySelector('.mcount');
    el.textContent = m.cells ? fmtN(m.cells) : 'none';
    el.title = m.cells ? `${fmtN(m.cells)} cells kept in ${m.sections} of ${st.sections} sections` : 'No cells kept yet';
  }
  // the 3D dots: one cloud per marker, in its colour (a deleted marker's goes)
  for (const [mid, p] of markerPoints) if (!ms.some(m => m.id === mid)) {
    scene.remove(p); p.geometry.dispose(); p.material.dispose(); markerPoints.delete(mid); keptCells.delete(mid);
  }
  for (const m of ms) {
    const p = pointsOf(m.id);
    if (p.material.color.getHex() !== hex(m.color)) { p.material.color.setHex(hex(m.color)); draw(); }
  }
}
$('dKeep').addEventListener('click', async () => {
  const st = await post({ op: 'keep' });
  if (!st) return;
  if (st.error) { $('dPvStatus').textContent = st.error; $('dPvStatus').className = 'astatus bad'; }
  show(st);
});
$('dRun').addEventListener('click', () => {
  if (!dstate) return;
  const size = dstate.sizes.find(z => z.skip === params.skip);
  const same = (dstate.results.by_params || []).filter(g => sameParams(g.params, params)).reduce((n, g) => n + g.sections, 0);
  const other = dstate.results.sections - same;
  const todo = dstate.sections - same;
  const est = Math.round(size.estimate_s * todo / Math.max(1, dstate.sections));
  if (!todo) { alert('Every section\u2019s cells are kept already with these settings: there is nothing to find.'); return; }
  const mname = (markerList().find(m => m.id === dstate.active) || {}).name || 'this marker';
  if (!confirm(`Find ${mname}’s cells in ${same ? `the other ${todo} of ` : 'all '}${dstate.sections} sections at ${size.label.toLowerCase()}, in ${dstate.channels[params.channel].name}?` +
               (same ? `\n\n${same} section(s) already kept with these settings are used as they are.` : '') +
               (other ? `\n\n${other} section(s) kept with other settings are found again with these.` : '') +
               '\n\nThe other markers\u2019 cells stay as they are.' +
               `\n\nThis takes about ${fmtDur(est)}. Keep the Step 6 window open while it runs.`)) return;
  post({ op: 'run', params }).then(st => st && show(st));
});
$('dCancel').addEventListener('click', () => post({ op: 'cancel' }));
async function exportCells(op) {
  const body = { op, file: $('dFile').value };
  let st = await post(body);
  if (st && st.exists) {
    // (the NeuroInfo export writes three things; the server lists just those there already, one per line)
    const there = st.exists.split('\n'), names = there.map(p => p.split(/[\\/]/).pop());
    const folder = there[0].slice(0, there[0].length - names[0].length);
    const ask = op === 'export_xml'
      ? `Already in ${folder}:\n\n${names.map(n => '   ' + n).join('\n')}\n\n` +
        `Exporting for NeuroInfo writes the .xml, its _transforms folder and its _points.csv. Replace ${there.length > 1 ? 'these' : 'it'}?`
      : `${st.exists}\n\nThis file exists already. Replace it?`;
    if (confirm(ask)) st = await post(Object.assign(body, { overwrite: true }));
  }
  if (!st) return;
  if (st.error) { $('dSaveStatus').textContent = st.error; $('dSaveStatus').className = 'astatus bad'; }
  show(st);
}
$('dSave').addEventListener('click', () => exportCells('export'));
$('dSaveXml').addEventListener('click', () => exportCells('export_xml'));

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
// ---- the 2D view's banner while the preview works: "Calculating detections…", the step, and a bar. The server says only
// which step it is on (read, decode, measure, find spots, prepare), not how far through it, so the bar moves through each
// step at the pace that step took the last time (rough defaults until then), never quite finishing a step early
const STAGES = ['Reading', 'Decoding', 'Measuring', 'Finding', 'Preparing'];
const STAGE_NAMES = ['reading the section from the JPX', 'decoding the picture', 'measuring brightness against surroundings',
                     'finding bright spots', 'preparing the cells'];
const STAGE_DEFAULT_S = [10, 6, 2, 2, 5];        // (seconds, until this computer's own are measured)
const STAGE_TIMES_KEY = 'atlas3d.detectStageTimes';
let stageTimes = {};                              // size (skip) -> [seconds per step], the last measured
try { stageTimes = JSON.parse(localStorage.getItem(STAGE_TIMES_KEY)) || {}; } catch (e) {}
let banner = null, bannerTick = null;             // {skip, first, cur, start}: the steps of the work under way
const stageIndex = text => STAGES.findIndex(w => text.startsWith(w));
const expectedS = (skip, i) => (stageTimes[skip] && stageTimes[skip][i]) || STAGE_DEFAULT_S[i];
function stageDone() {                            // (the step under way has ended: its time kept for next time)
  if (!banner || banner.cur < 0) return;
  const t = stageTimes[banner.skip] || (stageTimes[banner.skip] = STAGE_DEFAULT_S.slice());
  t[banner.cur] = Math.max(0.2, (performance.now() - banner.start) / 1000);
  try { localStorage.setItem(STAGE_TIMES_KEY, JSON.stringify(stageTimes)); } catch (e) {}
}
function drawBanner() {
  if (!banner) return;
  const { skip, first, cur } = banner, el = (performance.now() - banner.start) / 1000;
  let total = 0, done = 0;
  for (let i = first; i < STAGES.length; i++) {
    const e = expectedS(skip, i);
    total += e;
    if (i < cur) done += e;
    else if (i === cur) done += Math.min(el, 0.95 * e);
  }
  $('dmBar').style.width = `${Math.round(100 * done / total)}%`;
  $('dmStep').textContent = `Step ${cur - first + 1} of ${STAGES.length - first}: ${STAGE_NAMES[cur]}… ${Math.round(el)} s`;
}
function updateBanner(st) {
  const pv = st.preview, sel = state.selected, skip = params.skip;
  const named = pv && pv.busy && pv.stage ? stageIndex(pv.stage) : -1;       // (the step the server says it is on)
  // (busy on a section not read yet, before its first step is told: the reading, about to start. A busy without a step
  // otherwise, e.g. the reply to the page's own request, or a quick change on a section already read: says nothing new)
  const fresh = pv && pv.busy && !pv.stage && (pv.id !== sel || !pv.dims);
  const busyHere = pvActive && pv && pv.busy && sel !== null && (pv.id === sel || fresh);
  if (!busyHere) {
    if (banner && !(pv && pv.busy)) stageDone();               // (finished, not cut short by a newer request)
    banner = null; $('detectMsg').hidden = true;
    clearInterval(bannerTick); bannerTick = null;
    return;
  }
  // One banner per section and size, from the first step seen to the end: it only moves on the steps the server names
  // (back too, when the work starts again from an earlier step: a channel changed mid-way); a stepless busy leaves it be
  const now = performance.now(), start = now - (pv.stage_s || 0) * 1000;
  if (!banner || banner.id !== sel || banner.skip !== skip) {
    const i = named >= 0 ? named : fresh ? 0 : -1;
    if (i < 0) return;                                          // (a quick change: no banner for milliseconds)
    banner = { id: sel, skip, first: i, cur: i, start: named >= 0 ? start : now };
  } else if (named >= 0 && named !== banner.cur) {
    if (named > banner.cur) stageDone();
    Object.assign(banner, { cur: named, first: Math.min(banner.first, named), start });
  }
  $('detectMsg').hidden = false;
  drawBanner();
  if (!bannerTick) bannerTick = setInterval(drawBanner, 250);
}

let lastSeq = 0, lastBoot = null;                  // (the newest state shown: an older one arriving late is dropped)
function show(st) {
  if (st.seq !== undefined) {
    if (st.boot === lastBoot && st.seq < lastSeq) return;
    lastSeq = st.seq; lastBoot = st.boot;
  }
  dstate = st;
  adoptMarker(st);
  showMarkers(st);
  updateBanner(st);
  $('detectOn').hidden = false; $('detectOff').hidden = true; $('cellsOn').hidden = false;
  const sel = $('dChannel');
  if (sel.options.length !== st.channels.length) {
    sel.innerHTML = st.channels.map((c, i) => `<option value="${i}">${c.name}</option>`).join('');
    if (params.channel >= st.channels.length) params.channel = 0;
  }
  sel.value = params.channel;
  fillChannelPicker(st.channels);
  // the sizes, with how long all sections would take
  $('dSizes').innerHTML = st.sizes.map(z => `<label><input type="radio" name="dSize" value="${z.skip}"${z.skip === params.skip ? ' checked' : ''}>` +
    `${z.label} (${z.pixel_um.toFixed(2)} µm/px) <span class="dim">≈ ${fmtDur(z.estimate_s)} for ${st.sections} sections${z.measured ? '' : ', estimated'}</span></label>`).join('');
  for (const r of document.querySelectorAll('input[name=dSize]')) r.addEventListener('change', () => setParam('skip', +r.value));
  $('dHalfNote').hidden = params.skip !== 1;          // (the size is folded away under More settings: said when it is not full)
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
  if (thrLo !== st.min_threshold) {                    // (lower once a frame shows 12-bit values: steps finer to match)
    thrLo = st.min_threshold; thrStep = Math.max(1, Math.round(50 * st.min_threshold / 1000));
    $('dThrN').min = thrLo; $('dThrN').step = thrStep; $('dThr').value = thrToSlider(params.threshold);
  }
  // (raised to the floor only once the floor is known: before a frame is decoded it is the 16-bit one, and a 12-bit stack's
  // saved lower threshold would be lost to it)
  // (the preview, asked with the lower one, answered for the floor and was set aside as outdated: asked again)
  if (st.min_known !== false && params.threshold < st.min_threshold) {
    params.threshold = st.min_threshold; fillControls();
    if (pvActive) preview();
  }
  if (pv.levels && pv.levels.signal_max) {
    const top = Math.max(1000, Math.ceil(pv.levels.signal_max / 500) * 500);
    if (thrHi !== top) { thrHi = top; $('dThr').value = thrToSlider(params.threshold); }
    // a stack of fewer bits (Leica: 12-bit values in 16) with a threshold beyond its slider (the default 5000, or one
    // brought from a 16-bit stack): scaled down as the floor was (5000 -> 312), within the slider; then previewed again
    if (st.min_threshold < 1000 && params.threshold > top) {
      const lo = st.min_threshold, step = thrStep;            // (on one of the slider's steps: box and slider agree)
      const v = Math.min(top, Math.max(lo, params.threshold * lo / 1000));
      params.threshold = Math.min(top, lo + Math.round((v - lo) / step) * step);
      saveParams(); fillControls();
      if (pvActive) preview();
    }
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
  if (run.total && run.reused) rs.textContent += ` (${run.reused} kept from before)`;
  if (run.error) rs.textContent += ' ' + run.error;
  const none = !st.markers.some(m => m.sections);    // (greyed until a section's cells are kept: by Keep or a run)
  $('dSave').disabled = $('dSaveXml').disabled = none;
  $('dSaveRow').title = none ? 'Nothing to export yet: keep at least one section\u2019s cells ("Keep this section\u2019s cells", ' +
    'or "Find cells in all sections"). The export has the sections kept so far.' : '';
  // D: the kept cells, all markers' and the selected section's (the page's own copy: keptCells)
  const total = st.markers.reduce((n, m) => n + m.cells, 0), withCells = st.markers.filter(m => m.sections).length;
  $('dKeptStatus').textContent = withCells ?
    `${fmtN(total)} cells kept${st.markers.length > 1 ? ` in ${withCells} of ${st.markers.length} markers` : ''}.` :
    'No cells kept yet: find them in C (Keep this section\u2019s cells, or Find cells in all sections).';
  showSectionKept();
  const mixed = st.markers.filter(m => (m.by_params || []).length > 1);
  $('dMixed').hidden = !mixed.length;
  $('dMixed').textContent = mixed.map(m =>
    `Note: ${m.name}\u2019s ${m.sections} kept sections were found with ${m.by_params.length} different settings.`).join(' ');
  // Keep: the preview's cells, once they are there, for the section shown (greyed while a run goes, or kept already)
  const pvReady = pvActive && st.preview.cells !== null && !st.preview.busy && st.preview.id === state.selected;
  $('dKeep').disabled = !pvReady || st.run.running || st.kept;
  $('dKeep').textContent = pvReady && st.kept ? 'Cells kept' : 'Keep this section\u2019s cells';
  if (!$('dFile').value) $('dFile').value = st.default_file;
  if (st.saved_to) { $('dSaveStatus').textContent = 'Saved: ' + st.saved_to.split(/[\\/]/).pop(); $('dSaveStatus').title = st.saved_to;
                     $('dSaveStatus').className = 'astatus'; }
}

// D: how many cells the selected section has kept
function showSectionKept() {
  const id = state.selected, el = $('dSecKept');
  if (id === null || !sections.has(id)) { el.textContent = ''; return; }
  const label = (sections.get(id).label || id).split(':')[0], ms = markerList();
  const parts = ms.map(m => { const c = keptOf(m.id).get(String(id)); return [m.name, c ? c.st.length : 0]; });
  el.textContent = ms.length < 2 ? `Section ${label}: ${parts[0] && parts[0][1] ? `${fmtN(parts[0][1])} cells kept.` : 'none kept.'}` :
    `Section ${label}: ` + parts.map(([n, k]) => `${n} ${k ? fmtN(k) : 'none'}`).join(' · ');
}

// a new section selected (scene3d.select): its preview, when the preview is on
export function onSectionSelected() {
  showSectionKept();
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
    (msg.preview ? pvCells : keptOf(msg.marker || 'm1')).set(String(msg.id), msg.cells);
    if (!msg.preview) showSectionKept();
    if (msg.preview) for (const k of [...pvCells.keys()]) if (k !== String(msg.id)) pvCells.delete(k);
    redrawSoon(String(msg.id) === state.selected);
  } else if (msg.kind === 'detect_clear') {            // (a run starts: the sections it reuses keep their cells)
    const keep = new Set((msg.keep || []).map(String)), kc = keptOf(msg.marker || 'm1');
    for (const k of [...kc.keys()]) if (!keep.has(k)) kc.delete(k);
    redrawSoon(true);
  }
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
  scene.add(pvPoints);
  fillControls();
  let st = null;
  try { st = await post({ op: 'state' }); } catch (e) {}
  if (!st || !st.available) { $('detectOff').hidden = false; $('detectOn').hidden = true; return; }
  show(st);
  if (st.markers.some(m => m.sections)) await reloadRunCells();     // (a page opened or reloaded after a run: its cells)
}
// the run's cells as the Section Assembler has them (also after other transforms were loaded: their atlas places changed)
export async function reloadRunCells() {
  if (!dstate || !dstate.available) return;
  const r = await (await fetch('detect/results.json')).json();
  keptCells.clear();
  for (const [mid, secs] of Object.entries(r.markers || {}))
    for (const [id, cells] of Object.entries(secs)) keptOf(mid).set(id, cells);
  rebuildPoints(); drawCut(); showSectionKept();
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
function fillLevels() {
  if (!hist) return;
  const [lo, hi] = levelsNow();
  for (const [id, x] of [['dBlackN', lo], ['dWhiteN', hi]]) if (document.activeElement !== $(id)) $(id).value = Math.round(x);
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
  placeLevelValues(X(lo), X(hi), w);
}
// the black and white boxes under their lines, within the histogram's width and not over each other
function placeLevelValues(xLo, xHi, w) {
  const bw = $('dBlackN').offsetWidth || 56, gap = 2;
  let a = Math.min(w - bw, Math.max(0, xLo - bw / 2)), b = Math.min(w - bw, Math.max(0, xHi - bw / 2));
  if (b < a + bw + gap) {                          // (too close: parted about their middle, then kept inside)
    const mid = (a + b + bw) / 2;
    a = mid - bw - gap / 2; b = mid + gap / 2;
    if (a < 0) { b -= a; a = 0; }
    if (b > w - bw) { a -= b - (w - bw); b = w - bw; }
  }
  $('dBlackN').style.left = `${Math.round(a)}px`; $('dWhiteN').style.left = `${Math.round(b)}px`;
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
  $(id + 'N').addEventListener('change', () => {
    const x = +$(id + 'N').value, [lo, hi] = levelsNow() || [0, 0];
    if (Number.isFinite(x)) setLevels(which === 'black' ? x : lo, which === 'white' ? x : hi, which, true);
  });
}
// the histogram's black and white lines are dragged to set the levels (the nearest one within GRAB_PX of the pointer);
// so can the threshold's (dashed yellow, shown over the brightness above surroundings), as its slider
const GRAB_PX = 7;
let histDrag = null;                                // 'black' | 'white' | 'threshold' while a line is dragged
function histValueAt(e) {                           // (brightness under the pointer, within the histogram's range)
  const r = $('dHist').getBoundingClientRect(), f = Math.min(1, Math.max(0, (e.clientX - r.left) / r.width));
  return hist.range[0] + (hist.range[1] - hist.range[0]) * f;
}
function histLineNear(e) {
  if (!hist || !levelsNow()) return null;
  const r = $('dHist').getBoundingClientRect(), px = x => r.width * (x - hist.range[0]) / (hist.range[1] - hist.range[0]);
  const [lo, hi] = levelsNow(), at = e.clientX - r.left, dLo = Math.abs(at - px(lo)), dHi = Math.abs(at - px(hi));
  const dThr = hist.kind === 'signal' ? Math.abs(at - px(params.threshold)) : Infinity;
  if (Math.min(dLo, dHi, dThr) > GRAB_PX) return null;
  if (dThr <= Math.min(dLo, dHi)) return 'threshold';                      // (on a level line too: the threshold first)
  return dLo < dHi || (dLo === dHi && at < px(lo)) ? 'black' : 'white';   // (lines together: the side pointed at)
}
function dragHistLine(e, final) {
  const x = histValueAt(e);
  if (histDrag === 'threshold') {                   // (as the threshold slider: shown at once, previewed ten times a second)
    const v = Math.max(minThreshold(), Math.round(x));
    $('dThrN').value = v; $('dThr').value = thrToSlider(v);
    params.threshold = v; drawHist();               // (the line follows the pointer; the preview catches up)
    if (final) { clearTimeout(thrTimer); thrTimer = null; setParam('threshold', v); }
    else if (!thrTimer) thrTimer = setTimeout(() => { thrTimer = null; setParam('threshold', params.threshold); }, 100);   // (the newest)
    return;
  }
  const [lo, hi] = levelsNow();
  setLevels(histDrag === 'black' ? x : lo, histDrag === 'white' ? x : hi, histDrag, final);
}
$('dHist').addEventListener('pointerdown', e => {
  histDrag = histLineNear(e);
  if (!histDrag) return;
  e.preventDefault(); $('dHist').setPointerCapture(e.pointerId);
});
$('dHist').addEventListener('pointermove', e => {
  if (histDrag) dragHistLine(e, false);
  else $('dHist').style.cursor = histLineNear(e) ? 'ew-resize' : '';
});
const endHistDrag = e => { if (histDrag) { dragHistLine(e, true); histDrag = null; } };
$('dHist').addEventListener('pointerup', endHistDrag);
$('dHist').addEventListener('pointercancel', () => {          // (no usable place: the last one dragged to stays)
  if (!histDrag) return;
  if (histDrag === 'threshold') { clearTimeout(thrTimer); thrTimer = null; setParam('threshold', +$('dThrN').value); }
  else { saveLevels(); drawCut(); }
  histDrag = null;
});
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

// the 2D cell circles' smallest radius on screen (CSS px): follows D's Dot size (1-5 px -> 2-6; the default 2 -> 3)
const cellMinPx = () => dotStyle.size + 1;
export function drawDetectLayer(ctx, s, v) {
  const id = state.selected, T = displayTransform(s, id), pv = dstate && dstate.preview;      // (where the picture is drawn)
  const detail = channelOnly() || $('dSignal').checked;
  const tiled = pvActive && pv && detail && pv.id === id && pv.dims && pv.gen;
  if (!tiled) hideLevels();                      // (the levels are the detail tiles': shown only with them)
  if (tiled) drawTiles(ctx, s, v, T, pv);
  else if (pvActive && pv && detail && id !== null && !pv.error) {
    // (the preview is on but this section's channel is still being read: its picture will look different, one channel)
    const ch = dstate.channels[params.channel];
    showLoading(`Loading ${ch ? ch.name : 'the channel'}…`);
  } else if (id !== null) drawFrameTiles(ctx, s, v, T, id);          // (the normal view: sharper as it zooms in)
  else showLoading('');
  // the cells: loaded .csv sets (in their colours, when shown), then the preview's or the kept ones on top
  const sets = [];
  if (id !== null) for (const l of loaded) if (l.show && l.bySection && l.bySection[id]) sets.push([l.bySection[id], l.css]);
  // each shown marker's kept cells in its colour; the preview's (yellow) instead of the selected marker's
  const pvc = id !== null && pvCells.get(id);
  for (const m of markerList()) {
    if (hiddenMarkers.has(m.id) || (pvc && m.id === dstate.active)) continue;
    const c = keptOf(m.id).get(id);
    if (c && c.st.length) sets.push([c.st, m.color]);
  }
  if (pvc && pvc.st.length) sets.push([pvc.st, '#ffe066']);
  if (sets.length) {
    const [us, ut] = sectionUm(s), det = Math.abs(T[0] * T[3] - T[1] * T[2]);
    ctx.save(); ctx.transform(...T);
    ctx.lineWidth = 1.5 / (v.k * Math.sqrt(det));
    // (true size, but never under cellMinPx() on screen: zoomed out, a 10 um cell would be less than a pixel and vanish)
    const minPx = cellMinPx(), minS = minPx / (v.k * Math.hypot(T[0], T[1])), minT = minPx / (v.k * Math.hypot(T[2], T[3]));
    for (const [st, color] of sets) {
      ctx.strokeStyle = color;
      ctx.beginPath();
      for (const [cs, ct, d] of st) {
        const rs = Math.max(d / 2 / us, minS), rt = Math.max(d / 2 / ut, minT);
        ctx.moveTo(cs + rs, ct); ctx.ellipse(cs, ct, rs, rt, 0, 0, 2 * Math.PI);
      }
      ctx.stroke();
    }
    ctx.restore();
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
// Many cells (a run: hundreds of thousands) are drawn as a density cloud: small, faint dots that add up where they crowd, so
// dense regions glow and sparse ones stay dim, instead of one solid block. Their size and brightness are the user's
// (Size / Brightness under "Cells in the 3D view", kept in localStorage); the preview's few (one section) stay solid.
const DOTS_KEY = 'atlas3d.detectDots';
const dotStyle = { size: 2, bright: 60 };            // bright: 0..100, on a log scale of opacity (dotOpacity)
try { Object.assign(dotStyle, JSON.parse(localStorage.getItem(DOTS_KEY) || '{}')); } catch (e) {}
const dotOpacity = k => 0.004 * 250 ** (k / 100);    // (0 -> 0.004, 60 -> 0.11, 100 -> 1)
const dotMaterial = (color, cloud) => new THREE.PointsMaterial({
  size: cloud ? dotStyle.size : 3, sizeAttenuation: false, color, transparent: true, depthTest: false, depthWrite: false,
  opacity: cloud ? dotOpacity(dotStyle.bright) : 1, blending: cloud ? THREE.AdditiveBlending : THREE.NormalBlending });
function dots(color, cloud = true) {
  const p = new THREE.Points(new THREE.BufferGeometry(), dotMaterial(color, cloud)); p.frustumCulled = false; p.renderOrder = 20; return p;
}
const pvPoints = dots(0xffe066, false);              // (added to the scene by startDetect)
const markerPoints = new Map();                       // marker id -> its kept cells' cloud, in its colour
function pointsOf(mid) {
  if (!markerPoints.has(mid)) {
    const m = markerList().find(x => x.id === mid), p = dots(m ? hex(m.color) : 0x7cf29c);
    scene.add(p); markerPoints.set(mid, p);
  }
  return markerPoints.get(mid);
}
function applyDotStyle() {                            // (the kept cells' and the loaded files')
  for (const p of [...markerPoints.values(), ...loaded.map(s => s.points)]) {
    p.material.size = dotStyle.size; p.material.opacity = dotOpacity(dotStyle.bright);
  }
  $('dDotSizeN').textContent = `${dotStyle.size} px`;
  draw(); drawCut();                                  // (the size is also the 2D circles' smallest: cellMinPx)
}
for (const [id, key] of [['dDotSize', 'size'], ['dDotBright', 'bright']]) {
  $(id).value = dotStyle[key];
  $(id).addEventListener('input', () => {
    dotStyle[key] = +$(id).value; applyDotStyle();
    try { localStorage.setItem(DOTS_KEY, JSON.stringify(dotStyle)); } catch (e) {}
  });
}
$('dDotSizeN').textContent = `${dotStyle.size} px`;   // (not applyDotStyle here: `loaded` is declared below)
function setPositions(points, lists) {
  let n = 0; for (const l of lists) n += l.length;
  const a = new Float32Array(n * 3); let i = 0;
  for (const l of lists) for (const p of l) { a[i++] = p[0]; a[i++] = p[1]; a[i++] = p[2]; }
  points.geometry.dispose(); points.geometry = new THREE.BufferGeometry();
  points.geometry.setAttribute('position', new THREE.BufferAttribute(a, 3));
}
function rebuildPoints() {                            // (and showPoints: each marker shown or hidden)
  for (const m of markerList()) setPositions(pointsOf(m.id), [...keptOf(m.id).values()].map(c => c.atlas));
  setPositions(pvPoints, [...pvCells.values()].map(c => c.atlas));
  showPoints();
}
const loaded = [];                    // {name, marker, points, swatch}
const PALETTE = [0xff6b6b, 0x4dabf7, 0xffa94d, 0xda77f2, 0x69db7c, 0xf783ac, 0x66d9e8, 0xffd43b];
function showPoints() {
  const on = $('d3d').checked;
  pvPoints.visible = on;
  for (const [mid, p] of markerPoints) p.visible = on && !hiddenMarkers.has(mid);
  for (const s of loaded) s.points.visible = on && s.show;
  draw();
}
$('d3d').addEventListener('change', showPoints);
$('dLoad').addEventListener('click', () => $('dLoadFile').click());
$('dLoadFile').addEventListener('change', async () => {
  for (const file of $('dLoadFile').files) {
    try { await addCsv(file.name, await file.text()); }
    catch (e) { alert(`${file.name}: ${e.message}`); }
  }
  $('dLoadFile').value = '';
});
function addCsv(name, text) {
  // NeuroInfo's _points.csv: two header rows; 'Atlas' in the first names the atlas x, y, z columns, the second row's first
  // 'x' is the Experiment (image) x, y, z; the marker is column 0 (the numbers come before the region names, so splitting
  // at commas is safe up to them)
  const lines = text.split(/\r?\n/);
  const head = lines[0].split(','), ax = head.indexOf('Atlas'), ex = (lines[1] || '').split(',').indexOf('x');
  if (ax < 0) throw new Error('not a NeuroInfo points file (no "Atlas" columns)');
  const groups = new Map();                          // marker -> {atlas: [[x, y, z]], img: [[x, y, z]]}
  for (let i = 2; i < lines.length; i++) {
    const f = lines[i].split(',');
    if (f.length <= ax + 2) continue;
    const p = [+f[ax], +f[ax + 1], +f[ax + 2]];
    if (!p.every(Number.isFinite)) continue;
    if (!groups.has(f[0])) groups.set(f[0], { atlas: [], img: [] });
    const g = groups.get(f[0]);
    g.atlas.push(p);
    if (ex >= 0) g.img.push([+f[ex], +f[ex + 1], +f[ex + 2]]);
  }
  if (!groups.size) throw new Error('no cells in it');
  const added = [];
  for (const [marker, g] of groups) {
    const color = PALETTE[loaded.length % PALETTE.length];
    const points = dots(color);
    setPositions(points, [g.atlas]); scene.add(points);
    const set = { name, marker, points, show: true, color, css: '#' + color.toString(16).padStart(6, '0'),
                  count: g.atlas.length, bySection: null, img: g.img };
    loaded.push(set); added.push(set);
  }
  listLoaded(); showPoints();
  // the 2D view's circles: after the 3D dots are drawn (the placement waits a frame, so they show first)
  if (ex >= 0) setTimeout(() => placeOnSections(name, added), 50);
}
// Each loaded cell on the section whose z is nearest its Experiment z (within half the sections' smallest spacing; else
// it is on none: another JPX's, shown in 3D only), at s = x / (px W), t = -y / (px H) (as points_csv writes them)
function placeOnSections(name, sets) {
  const zmap = dstate && dstate.section_z, f = dstate && dstate.frame;
  if (!zmap || !f) return;
  const zs = Object.entries(zmap).map(([id, z]) => [z, id]).sort((a, b) => a[0] - b[0]);
  if (!zs.length) return;
  let tol = Infinity;
  for (let i = 1; i < zs.length; i++) { const g = zs[i][0] - zs[i - 1][0]; if (g > 0) tol = Math.min(tol, g / 2); }
  if (!Number.isFinite(tol)) tol = 1;
  const sx = 1 / (f.pixel_um * f.w), sy = 1 / (f.pixel_um * f.h);
  let placed = 0, none = 0;
  for (const set of sets) {
    const by = {};
    for (const [x, y, z] of set.img) {
      let lo = 0, hi = zs.length - 1;                 // (the nearest z: binary search)
      while (hi - lo > 1) { const m = (lo + hi) >> 1; if (zs[m][0] <= z) lo = m; else hi = m; }
      const j = Math.abs(zs[lo][0] - z) <= Math.abs(zs[hi][0] - z) ? lo : hi;
      if (!(Math.abs(zs[j][0] - z) <= tol)) { none++; continue; }
      (by[zs[j][1]] ||= []).push([x * sx, -y * sy, 0]);
      placed++;
    }
    set.bySection = by; set.img = null;
  }
  drawCut();
  if (none) alert(`${name}: ${fmtN(none)} of ${fmtN(placed + none)} cells are on no section of this JPX ` +
                  '(their z matches none): they show in 3D only.');
}
function listLoaded() {
  const box = $('dLoaded'); box.innerHTML = '';
  loaded.forEach((s, i) => {
    const row = document.createElement('div'); row.className = 'set';
    row.innerHTML = `<input type="checkbox"${s.show ? ' checked' : ''}><span class="swatch" style="background:#${s.color.toString(16).padStart(6, '0')}"></span>` +
      `<span class="name" title="${s.name}: ${s.marker}">${s.marker || '(no marker)'} · ${fmtN(s.count)} <span class="dim">${s.name}</span></span><button title="Remove">✕</button>`;
    row.querySelector('input').addEventListener('change', e => { s.show = e.target.checked; showPoints(); drawCut(); });
    row.querySelector('button').addEventListener('click', () => {
      scene.remove(s.points); s.points.geometry.dispose(); s.points.material.dispose(); loaded.splice(i, 1); listLoaded(); draw(); drawCut();
    });
    box.appendChild(row);
  });
}

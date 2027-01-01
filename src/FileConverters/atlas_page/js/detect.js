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
import { $, state, cellsMode } from './state.js';
import { scene, sections, draw, neighbour } from './scene3d.js';
import { displayTransform, drawCut, cut, viewPoint, viewNow } from './view2d.js';
import { say, unsay } from './progress.js';
import { drawTileLayer, drawFrameTiles, showLoading, drawPixelGrid, finestPicture, viewedPart } from './tiles.js';
import { soleShownChannel } from './channels.js';

const SETTINGS_KEY = 'atlas3d.detect';
const DEFAULTS = { channel: 1, skip: 0, threshold: 5000, min_um: 7, max_um: 20, background_um: 40, smooth_um: 1, fill_um: 0, min_peak: 0, mode: 'nuclear' };
// Detection modes (cell_detect Params.mode): nuclear and both need a cell's pixels connected above the threshold (two blobs
// with a dark gap between are two cells); cytoplasmic does not (a cell body labelled around an unlabelled nucleus comes in
// pieces). Choosing one sets its cell diameters, which can then be changed.
const MODES = { nuclear: { min_um: 7, max_um: 20 }, cytoplasmic: { min_um: 9, max_um: 30 }, both: { min_um: 15, max_um: 30 } };
const modeOf = q => (q && MODES[q.mode]) ? q.mode : 'nuclear';
let params = Object.assign({}, DEFAULTS);
try { Object.assign(params, JSON.parse(localStorage.getItem(SETTINGS_KEY) || '{}')); } catch (e) {}
let dstate = null;                    // the session's state (null: none here)
// (the tab closed or reloaded while cells are being found: the browser asks first. The run goes on in the Section Assembler
// either way, but its progress is out of sight)
window.addEventListener('beforeunload', e => {
  if (dstate && dstate.run && dstate.run.running && !state.closingOnPurpose) { e.preventDefault(); e.returnValue = ''; }
});
const pvCells = new Map();            // section id -> its preview cells {st, atlas}
// the kept cells (Keep, or a run), by marker: marker id -> Map(section id -> {st, atlas}); markers hidden in D (2D, 3D)
const keptCells = new Map();
const keptOf = mid => { if (!keptCells.has(mid)) keptCells.set(mid, new Map()); return keptCells.get(mid); };
const hiddenMarkers = new Set();
// While C is open, the markers other than its own are hidden too, unless its "Show other markers" is ticked (those hidden in D
// stay hidden). hiddenMarkers is what the user hid: only those are left out of an export of the shown markers (Save keeps all)
const hiddenByC = mid => $('detectBox').open && !$('dOthers').checked && !!dstate && mid !== dstate.active && !hiddenMarkers.has(mid);
const isHidden = mid => hiddenMarkers.has(mid) || hiddenByC(mid);
// D's Add: the marker that a click on the section in 2D adds a point to (a missed cell, an injection site...), or null.
// Placed points are kept cells like the others (move, delete, undo, export); the server keeps them through a run or Keep.
let addingTo = null;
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
function preview(byHand = {}) {
  if (!pvActive || state.selected === null || !dstate) return;
  post({ op: 'preview', id: state.selected, params, ...byHand }).then(st => st && (st.error ? showError(st.error) : show(st)));
}
// C's settings changed by the user (before: what they were): previewed, or (no preview now) told all the same, so that the marker
// has them the next time. by_hand: closing Step 6 then asks, if no cells were found with them (detect_session.tuned_unused)
let settingsSent = Promise.resolve();                // (one after the other: a dragged slider's last must be the last in)
function settingsChanged(before) {
  if (pvActive && state.selected !== null) preview({ by_hand: true, before });
  else if (dstate && dstate.available) {
    const body = { op: 'settings', marker: dstate.active, params: Object.assign({}, params), by_hand: true, before };
    settingsSent = settingsSent.then(() => post(body)).catch(() => {});
  }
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
// the minimum peak's slider: the same, from 0 (off)
const pkToSlider = v => Math.round(SQ * Math.sqrt(Math.min(1, Math.max(0, v / thrHi))));
const pkFromSlider = k => Math.min(thrHi, Math.round(thrHi * (k / SQ) ** 2 / thrStep) * thrStep);
function fillControls() {
  $('dPk').value = pkToSlider(params.min_peak); $('dPkN').value = params.min_peak;
  $('dThr').value = thrToSlider(params.threshold); $('dThrN').value = params.threshold;
  $('dMode').value = modeOf(params);
  $('dMin').value = params.min_um; $('dMax').value = params.max_um;
  $('dBg').value = params.background_um; $('dSm').value = params.smooth_um; $('dFill').value = params.fill_um;
}
// The threshold's lowest: the one FLOOR_TISSUE_PCT (10) % of the selected section's tissue pixels pass (no real signal is that
// common, and the preview has every threshold down to it prepared: moving the threshold never prepares again), unless More
// settings allows lower (then down to what LOW_TISSUE_PCT (25) % pass, or min_threshold if that is lower: each step below it prepares the section again). Only what is typed,
// dragged or slid is held to it: a threshold already lower (saved, or from a section whose level is lower) stays as it is.
const LOW_KEY = 'atlas3d.detectAllowLow';
const ordinal = n => { n = Math.round(n); const t = n % 100, u = n % 10;
  return n + (t >= 11 && t <= 13 ? 'th' : u === 1 ? 'st' : u === 2 ? 'nd' : u === 3 ? 'rd' : 'th'); };
$('dAllowLow').checked = localStorage.getItem(LOW_KEY) === '1';
function lowestThreshold() {
  const pv = dstate && dstate.preview, lv = pv && pv.id === state.selected && pv.levels, usual = (dstate && dstate.min_threshold) || 1000;
  if (!lv || !Number.isFinite(lv.prepare_floor)) return usual;       // (not measured yet)
  const f = Math.max(minThreshold(), Math.ceil(lv.prepare_floor));
  return $('dAllowLow').checked ? Math.max(minThreshold(), Math.min(f, usual, Math.ceil(lv.low_floor))) : f;
}
$('dAllowLow').addEventListener('change', () => {
  try { localStorage.setItem(LOW_KEY, $('dAllowLow').checked ? '1' : '0'); } catch (e) {}
  if (dstate) show(dstate);
});
function setParam(key, value) {
  if (!Number.isFinite(value)) return;
  if (key === 'threshold' && dstate?.min_known !== false) value = Math.max(lowestThreshold(), value);   // (see lowestThreshold)
  const before = Object.assign({}, params);
  params[key] = value; saveParams(); fillControls();
  if (key === 'threshold' && hist && hist.kind === 'signal') drawHist();     // (its line on the histogram)
  settingsChanged(before);
}
let thrTimer = null;                  // (dragging the threshold: at most ten previews a second; the newest wins)
$('dThr').addEventListener('input', () => {
  $('dThrN').value = thrFromSlider(+$('dThr').value);
  if (!thrTimer) thrTimer = setTimeout(() => { thrTimer = null; setParam('threshold', thrFromSlider(+$('dThr').value)); }, 100);
});
$('dThr').addEventListener('change', () => { clearTimeout(thrTimer); thrTimer = null; setParam('threshold', thrFromSlider(+$('dThr').value)); });
$('dThrN').addEventListener('change', () => setParam('threshold', +$('dThrN').value));
let pkTimer = null;
$('dPk').addEventListener('input', () => {
  $('dPkN').value = pkFromSlider(+$('dPk').value);
  if (!pkTimer) pkTimer = setTimeout(() => { pkTimer = null; setParam('min_peak', pkFromSlider(+$('dPk').value)); }, 100);
});
$('dPk').addEventListener('change', () => { clearTimeout(pkTimer); pkTimer = null; setParam('min_peak', pkFromSlider(+$('dPk').value)); });
$('dPkN').addEventListener('change', () => setParam('min_peak', Math.max(0, +$('dPkN').value)));
$('dMode').addEventListener('change', () => {
  const mode = modeOf({ mode: $('dMode').value }), before = Object.assign({}, params);
  Object.assign(params, { mode }, MODES[mode]);
  saveParams(); fillControls();
  settingsChanged(before);
});
$('dMin').addEventListener('change', () => setParam('min_um', +$('dMin').value));
$('dMax').addEventListener('change', () => setParam('max_um', +$('dMax').value));
$('dBg').addEventListener('change', () => setParam('background_um', +$('dBg').value));
$('dSm').addEventListener('change', () => setParam('smooth_um', +$('dSm').value));
$('dFill').addEventListener('change', () => setParam('fill_um', Math.max(0, +$('dFill').value)));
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
function othersChanged() { if (dstate) { showMarkers(dstate); showPoints(); drawCut(); } }
$('dOthers').addEventListener('change', othersChanged);
function setPreview(on) {
  pvActive = on; pictureChanged();
  $('dPreview').classList.toggle('on', on);
  $('dPreview').textContent = on ? 'Preview: on' : 'Preview: off';
  if (on) preview();
  else { pvCells.clear(); rebuildPoints(); drawCut(); }
  if (dstate) show(dstate);
}
$('dPreview').addEventListener('click', () => setPreview(!pvActive));
export function stopPreview() { if (pvActive) setPreview(false); }   // (the page paused: tabs.js)
// opening C turns the preview on; folding C turns it off again
// (opened with every channel but one turned off in the Channels window: that channel is the one searched, user 2026-12-07)
$('detectBox').addEventListener('toggle', () => {
  if ($('detectBox').open) {
    const c = soleShownChannel();
    if (c !== null && c !== params.channel && dstate && c < dstate.channels.length) {
      setParam('channel', c);
      $('dChannel').value = c; fillChannelPicker(dstate.channels);
    }
  }
  othersChanged();                                // (the other markers hidden, or back: isHidden)
  if ($('detectBox').open !== pvActive) setPreview($('detectBox').open);
});
// what the 2D view shows (More settings): this channel as searched (the decoded tiles: half size when that is chosen), or all
// channels as elsewhere (full size). Display only
const channelOnly = () => document.querySelector('input[name=d2d]:checked')?.value !== 'all';
// whether the 2D view shows C's picture of one channel, with C's own black and white levels (else the Channels window's: channels.js)
export const showsOwnPicture = () => pvActive && (channelOnly() || $('dSignal').checked);
function pictureChanged() { window.dispatchEvent(new Event('detectpicture')); }
for (const r of document.querySelectorAll('input[name=d2d]')) r.addEventListener('change', () => {
  $('d2dNote').hidden = channelOnly(); pictureChanged(); drawCut();
});
$('dShowFill').addEventListener('change', () => drawCut());
$('dSignal').addEventListener('change', () => { showSignalKey(); pictureChanged(); drawCut(); });
// settings the server would treat as the same (its threshold no lower than the floor)
const PKEYS = ['channel', 'skip', 'threshold', 'min_um', 'max_um', 'background_um', 'smooth_um', 'fill_um', 'min_peak', 'mode'];
function sameParams(a, b) {
  const thr = x => Math.max(minThreshold(), +x.threshold);
  return PKEYS.every(k => k === 'threshold' ? thr(a) === thr(b) : k === 'mode' ? modeOf(a) === modeOf(b) : +(a[k] ?? DEFAULTS[k]) === +(b[k] ?? DEFAULTS[k]));
}
// ---- markers: C's picker (each marker's own settings), D's rows (name, colour, symbol, shown, delete) ----------------
async function markerOp(body) {
  await settingsSent;
  const st = await post(body);
  if (!st) return null;
  $('dMarkStatus').textContent = st.error || '';
  if (st.error) markerRowsKey = '';                    // (refused: D's rows show the markers as they are again)
  show(st);
  return st;
}
$('dMarkSel').addEventListener('change', () => markerOp({ op: 'marker_select', id: $('dMarkSel').value }));
$('dMarkAdd').addEventListener('click', () => markerOp({ op: 'marker_add', params }));
// D's + New marker: an empty marker (no detection settings), C's own left as it was; + Add on for it, its name to type
$('dMarkNew').addEventListener('click', async () => {
  const before = new Set(markerList().map(m => m.id));
  const st = await markerOp({ op: 'marker_add', select: false });
  const m = st && !st.error && st.markers.find(x => !before.has(x.id));
  if (!m) return;
  setAdding(m.id);
  const name = document.querySelector(`#dMarkers .mrow[data-id="${m.id}"] input.mname`);
  if (name) { name.focus(); name.select(); }
});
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
  // (held back only while a still-existing marker's name or symbol has the focus: a button clicked keeps the focus too,
  // and a ✕ clicked left its deleted row on the page)
  const f = document.activeElement, fr = rows.contains(f) && f.closest && f.closest('.mrow');
  const typing = !!fr && f.matches('input.mname, select') && ms.some(m => m.id === fr.dataset.id);
  if (key !== markerRowsKey && !typing) {
    markerRowsKey = key;
    rows.innerHTML = '';
    for (const m of ms) {
      const r = document.createElement('div');
      r.className = 'mrow' + (m.id === st.active ? ' active' : ''); r.dataset.id = m.id;
      r.innerHTML = `<input type="checkbox" title="Show this marker's cells (2D and 3D). A hidden marker is left out when only the shown markers are exported (Save as keeps them all)."${isHidden(m.id) ? '' : ' checked'}>` +
        `<input type="color" value="${m.color.toLowerCase()}" title="Its colour: the circles in 2D, the dots in 3D, and in NeuroInfo">` +
        `<select title="Its symbol in NeuroInfo">${st.symbols.map(s => `<option${s === m.symbol ? ' selected' : ''}>${s}</option>`).join('')}</select>` +
        `<input class="mname" type="text" value="${escHtml(m.name)}" title="Its name: NeuroInfo's marker name, and the .csv's first column">` +
        `<span class="mcount dim"></span><div class="mbtns">` +
        `<button class="madd${addingTo === m.id ? ' on' : ''}" title="Add points to this marker by hand: while on, each click on the section in 2D places one (a missed cell, an injection site…). They are kept like found cells (drag to move, Delete, Ctrl+Z), and a run or Keep leaves them in place. Click again or press Esc to stop.">+ Add point(s)</button>` +
        `<button class="mdel" title="Delete this marker and its kept cells">✕</button></div>`;
      const [chk, col, sym, name] = r.querySelectorAll('input, select');
      r.querySelector('.madd').addEventListener('click', () => setAdding(addingTo === m.id ? null : m.id));
      chk.addEventListener('change', () => {
        if (chk.checked) hiddenMarkers.delete(m.id); else hiddenMarkers.add(m.id);
        rebuildPoints(); drawCut(); if (dstate) show(dstate);
      });
      col.addEventListener('change', () => markerOp({ op: 'marker_edit', id: m.id, color: col.value }));
      sym.addEventListener('change', () => markerOp({ op: 'marker_edit', id: m.id, symbol: sym.value }));
      name.addEventListener('change', () => markerOp({ op: 'marker_edit', id: m.id, name: name.value }));
      name.addEventListener('keydown', e => { if (e.key === 'Enter') name.blur(); });
      r.querySelector('.mdel').addEventListener('click', () => {
        if (m.cells && !confirm(`Delete ${m.name} and its ${fmtN(m.cells)} kept cells?`)) return;
        markerOp({ op: 'marker_delete', id: m.id });
      });
      rows.appendChild(r);
    }
  }
  if (addingTo !== null && !ms.some(m => m.id === addingTo)) setAdding(null);     // (its marker deleted)
  for (const m of ms) {
    const r = rows.querySelector(`.mrow[data-id="${m.id}"]`);
    if (!r) continue;
    r.querySelector('input[type=checkbox]').checked = !isHidden(m.id);
    const el = r.querySelector('.mcount');
    el.textContent = m.cells ? fmtN(m.cells) : 'none';
    el.title = m.cells ? `${fmtN(m.cells)} cells kept in ${m.sections} of ${st.sections} sections` : 'No cells kept yet';
  }
  const others = ms.filter(m => m.cells && m.id !== st.active && !hiddenMarkers.has(m.id)).length;       // (C's "Show other markers")
  $('dOthersRow').hidden = !others;
  $('dOthersN').textContent = $('dOthers').checked ? '' : ` (${others} hidden)`;
  // the 3D dots: one cloud per marker, in its colour (a deleted marker's goes)
  for (const [mid, p] of markerPoints) if (!ms.some(m => m.id === mid)) {
    scene.remove(p); p.geometry.dispose(); p.material.dispose(); markerPoints.delete(mid); keptCells.delete(mid);
  }
  for (const m of ms) {
    const p = pointsOf(m.id), vis = $('d3d').checked && !isHidden(m.id);
    if (p.visible !== vis) { p.visible = vis; draw(); }
    if (p.material.color.getHex() !== hex(m.color)) { p.material.color.setHex(hex(m.color)); draw(); }
  }
}
$('dRun').addEventListener('click', () => {
  if (!dstate) return;
  const size = dstate.sizes.find(z => z.skip === params.skip);
  const keep = (dstate.results.by_params || []).filter(g => sameParams(g.params, params));       // (found with these settings: stay)
  const same = keep.reduce((n, g) => n + g.sections, 0), erased = dstate.results.cells - keep.reduce((n, g) => n + g.cells, 0);
  const todo = dstate.sections - same;
  const est = Math.round(size.estimate_s * todo / Math.max(1, dstate.sections));
  if (!todo) { alert('Every section\u2019s cells are kept already with these settings: there is nothing to find.'); return; }
  const m = markerList().find(x => x.id === dstate.active), mname = (m || {}).name || 'this marker';
  const go = () => post({ op: 'run', params }).then(st => st && show(st));
  if (!(erased > 0)) { go(); return; }               // (asked only when cells would be lost: user, 2027-01-01)
  // the marker has cells already: a new marker for the ones found now, or these replaced. The main button (Enter) is the new
  // marker, unless its cells were found in this same channel (then the settings were only adjusted)
  const found = (dstate.results.by_params || []).filter(g => Number.isFinite(g.params.channel) && g.cells > 0);
  const chans = [...new Set(found.map(g => g.params.channel))], name = c => (dstate.channels[c] || {}).name || `channel ${c + 1}`;
  if (m && m.file_params && (dstate.results.by_params || []).some(g => g.params.imported) && !chans.includes(m.file_params.channel))
    chans.push(m.file_params.channel);              // (loaded with its settings)
  const again = chans.length === 1 && chans[0] === params.channel;
  const loadedFrom = ((dstate.results.by_params || []).find(g => g.params.imported) || { params: {} }).params.imported;
  const all = Math.round(size.estimate_s);
  $('runAskTitle').textContent = `${mname} already has ${fmtN(dstate.results.cells)} cell${dstate.results.cells === 1 ? '' : 's'}`;
  $('runAskText').textContent =
    (loadedFrom ? `They were loaded from ${loadedFrom}${chans.length ? ` (found in ${chans.map(name).join(', ')})` : ''}.` : chans.length ? `They were found in ${chans.map(name).join(', ')}.` : 'They were placed or edited by hand.') +
    ` This search is in ${name(params.channel)}, at ${size.label.toLowerCase()}.` +
    `\n\nNew marker: ${mname} stays as it is, and the cells found go in a marker of their own (about ${fmtDur(all)}).` +
    `\n\nReplace: ${fmtN(erased)} of ${mname}\u2019s cells are erased first, including any placed or edited by hand (about ${fmtDur(est)}).` +
    (same ? ` Its cells in ${same} section${same === 1 ? '' : 's'} already searched with these settings are kept.` : '') +
    '\n\nOther markers\u2019 cells stay as they are. Keep the Step 6 window open while it runs.';
  $('runAskReplace').textContent = `Replace ${fmtN(erased)} cell${erased === 1 ? '' : 's'}`;
  const main = $(again ? 'runAskReplace' : 'runAskNew');
  for (const b of ['runAskReplace', 'runAskNew']) $(b).classList.toggle('main', $(b) === main);
  const ask = $('runAsk'), wanted = Object.assign({}, params);
  ask.returnValue = '';                              // (Esc leaves it: cancelled)
  ask.onclose = async () => {
    if (ask.returnValue === 'replace') go();
    else if (ask.returnValue === 'new') {
      const st = await markerOp({ op: 'marker_add', params: wanted, restore: true });
      if (st && !st.error) go();                     // (C now shows the new marker, with these settings: adoptMarker)
    }
  };
  ask.showModal(); main.focus();
});
$('dCancel').addEventListener('click', () => post({ op: 'cancel' }));
// Export: the Section Assembler asks where (a Save dialog in its window, the name filled in: export_ask), then writes there.
// The dialog asks about writing over the chosen file; for NeuroInfo's three, the others there already are asked about here.
let exporting = false, saving = false;   // (saving: the files are being written)
let exportSkip = [];                      // (the markers left out: the hidden ones, with Shown markers; else none)
async function exportCells(op, aside = false) {
  if (exporting) return;
  exporting = true;
  const ss = $('dSaveStatus');
  try {
    ss.textContent = 'Choose where to save, in the Section Assembler\u2019s window\u2026'; ss.className = 'astatus'; ss.title = '';
    say('export', 'Choose where to save', { sub: 'in the Section Assembler\u2019s window' });
    const asked = await post({ op: 'export_ask', kind: op === 'export_xml' ? 'xml' : 'csv' });
    if (!asked || asked.error || !asked.chosen) {
      ss.textContent = asked && asked.error ? asked.error : 'Not exported.'; ss.className = asked && asked.error ? 'astatus bad' : 'astatus';
      if (asked && asked.error) say('export', asked.error, { kind: 'bad' }); else unsay('export');
      if (asked) show(asked);
      return;
    }
    // (red: closing the Section Assembler now would stop the files half-written)
    ss.textContent = 'Exporting\u2026 don\u2019t close the Section Assembler until this says Exported.'; ss.className = 'astatus bad';
    say('export', 'Exporting\u2026', { sub: 'Don\u2019t close the Section Assembler until this says Exported.' });
    saving = true;                       // (show() leaves the note be till then: no older "Saved:" over it)
    await exportTo(op, asked.chosen, aside);
  } catch (e) {
    ss.textContent = `Not exported: ${e.message}`; ss.className = 'astatus bad';
    say('export', ss.textContent, { kind: 'bad' });
  } finally { exporting = saving = false; }
}
// (aside: every marker's cells put away before others replace them: loading transforms that come with cells)
async function exportTo(op, path, aside) {
  const body = { op, path, confirmed: true, aside, skip: aside ? [] : exportSkip,             // (Shown markers: the hidden ones are left out)
                 summary: localStorage.getItem(EXPORT_SUMMARY_KEY) === '1' };
  let st = await post(body);
  if (st && st.exists) {
    // (the NeuroInfo export writes three things; the server lists just those there already, one per line)
    const there = st.exists.split('\n'), names = there.map(p => p.split(/[\\/]/).pop());
    const folder = there[0].slice(0, there[0].length - names[0].length);
    const many = there.length > 1;
    const ask = op === 'export_xml'
      ? `Already in ${folder}:\n\n${names.map(n => '   ' + n).join('\n')}\n\n` +
        `Exporting for NeuroInfo writes the .xml, its _transforms folder and its _points.csv` +
        `${body.summary ? ' and _summary.csv' : ''}. Replace ${there.length > 1 ? 'these' : 'it'}?`
      : `${st.exists}\n\n${many ? 'These files exist' : 'This file exists'} already. Replace ${many ? 'them' : 'it'}?`;
    if (confirm(ask)) st = await post(Object.assign(body, { overwrite: true }));
    else { $('dSaveStatus').textContent = 'Not exported.'; $('dSaveStatus').className = 'astatus'; unsay('export'); show(st); return; }
  }
  saving = false;
  if (!st) {
    $('dSaveStatus').textContent = 'The Section Assembler did not answer: the files may not be saved.';
    say('export', $('dSaveStatus').textContent, { kind: 'bad' }); return;
  }
  if (st.error) { $('dSaveStatus').textContent = st.error; $('dSaveStatus').className = 'astatus bad'; say('export', 'Not exported', { kind: 'bad', sub: st.error }); }
  else say('export', 'Exported', { kind: 'done', sub: path.split(/[\\/]/).pop() });
  show(st);
  window.dispatchEvent(new Event('exported'));
}
// (Export: a dialog picks all markers or the shown ones, then .xml for NeuroInfo + .csv (the .xml export writes the
// .csv too) or .csv only; the last choices are remembered)
const EXPORT_KIND_KEY = 'atlas3d.exportKind', EXPORT_SUMMARY_KEY = 'atlas3d.exportSummary', EXPORT_WHICH_KEY = 'atlas3d.exportWhich';
$('dSave').addEventListener('click', () => {
  if (exporting) return;
  const kind = localStorage.getItem(EXPORT_KIND_KEY) === 'export' ? 'export' : 'export_xml';
  $(kind === 'export' ? 'exportCsv' : 'exportXml').checked = true;
  // (each with how many markers it writes: those with cells; none shown with cells: only "all")
  const withCells = markerList().filter(m => m.sections), shown = withCells.filter(m => !hiddenMarkers.has(m.id));
  const n = ms => { const k = ms.length, p = ms.reduce((t, m) => t + m.cells, 0);
                    return `${k} marker type${k === 1 ? '' : 's'}, ${fmtN(p)} point${p === 1 ? '' : 's'}`; };
  $('exportAllText').textContent = `All markers (${n(withCells)})`;
  $('exportShownText').textContent = `Shown markers (${n(shown)})`;
  $('exportShown').disabled = !shown.length;
  const which = localStorage.getItem(EXPORT_WHICH_KEY) === 'shown' && shown.length ? 'shown' : 'all';
  $(which === 'shown' ? 'exportShown' : 'exportAll').checked = true;
  $('exportSummary').checked = localStorage.getItem(EXPORT_SUMMARY_KEY) === '1';
  $('exportDlg').showModal();
});
$('exportCancel').addEventListener('click', () => $('exportDlg').close());
$('exportForm').addEventListener('submit', e => {
  e.preventDefault();
  const kind = $('exportCsv').checked ? 'export' : 'export_xml';
  const shownOnly = $('exportShown').checked;
  exportSkip = shownOnly ? [...hiddenMarkers] : [];
  try {
    localStorage.setItem(EXPORT_WHICH_KEY, shownOnly ? 'shown' : 'all');
    localStorage.setItem(EXPORT_KIND_KEY, kind);
    localStorage.setItem(EXPORT_SUMMARY_KEY, $('exportSummary').checked ? '1' : '0');
  } catch (_) { /* (not kept) */ }
  $('exportDlg').close();
  exportCells(kind);
});

const minThreshold = () => (dstate && dstate.hard_min) || 50;     // (the least the server takes; the page's own limit: lowestThreshold)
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

// the run, in the middle of the 3D view too; its ✕ hides it until the next run
let runShown = null, runHidden = false;            // (runShown: the run seen going, by its start)
function showRun(run) {
  if (run.running) {
    if (runShown !== run.started) { runShown = run.started; runHidden = false; }
    if (!runHidden) say('run', 'Finding cells in all sections\u2026', {
      sub: `Section ${run.done} of ${run.total} · ${fmtN(run.cells)} cells` + (run.eta != null ? ` · about ${fmtDur(run.eta)} left` : ''),
      share: run.done / Math.max(1, run.total), onHide: () => { runHidden = true; } });
  } else if (runShown !== null) {                   // (not a run that ended before this page was opened)
    runShown = null;
    const found = `${fmtN(run.cells)} cells in ${run.finished ? run.total : `${run.done} of ${run.total}`} sections`;
    if (run.error) say('run', 'Finding cells: there was a problem', { kind: 'bad', sub: `${found}. ${run.error}` });
    else say('run', run.finished ? 'Cells found' : 'Stopped finding cells', { kind: 'done', sub: found });
  }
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
  $('detectOn').hidden = false; $('detectOff').hidden = true; $('cellsOn').hidden = false; $('cellSizeGroup').hidden = false;
  // (Step 6 opened from Step 4: sections changed there since the export are not searched until it is exported again)
  const stale = st.stale || { all: false, sections: [] }, sn = stale.sections || [];
  $('dStale').hidden = !stale.all && !sn.length;
  $('dStale').textContent = stale.all ? 'Sections were reordered or deleted in Step 4 since the export: export again (Step 5) to find cells.' :
    sn.length ? `Step 4 changed section${sn.length > 1 ? 's' : ''} ${sn.slice(0, 12).join(', ')}${sn.length > 12 ? ' and more' : ''} ` +
                `since the export: export again (Step 5) to find ${sn.length > 1 ? 'their' : 'its'} cells. Cells already found there will not line up with the new image: find them again after exporting.` : '';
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
    pvs.textContent = `Section ${label.split(':')[0]}: ${fmtN(pv.cells)} cells` + (pv.dim ? ` (and ${fmtN(pv.dim)} under the minimum peak, in grey)` : '');
  }
  showSignalKey();
  // the slider's bottom: lowestThreshold (finer steps once a frame shows 12-bit values)
  const lowest = lowestThreshold();
  if (thrLo !== lowest) {
    thrLo = lowest; thrStep = Math.max(1, Math.round(Math.min(50 * st.min_threshold / 1000, lowest / 10)));
    $('dThrN').min = thrLo; $('dThrN').step = thrStep; $('dThr').value = thrToSlider(params.threshold);
  }
  $('dThrN').title = !$('dAllowLow').checked && pv.levels ?
    `No lower than ${fmtN(lowest)}: the ${ordinal(100 - st.floor_pct)} percentile of this section's tissue pixels, by brightness above surround. ` +
    'Lower thresholds can be allowed in More settings.' : '';
  // (the allow-lower box: its tip and label from the session's floor percentile and the stack's lowest threshold)
  const pctl = ordinal(100 - st.floor_pct), bits = st.pic_bits;
  $('dAllowLowLabel').textContent = `Allow thresholds below the ${pctl} percentile`;
  $('dAllowLowRow').title = `Unchecked: the minimum detection threshold is at the ${pctl} percentile of pixel brightness above ` +
    `surround for this section. Checked: it can go lower, until about a quarter of the tissue is over it (or to ${fmtN(st.min_threshold)}` +
    (bits ? `, for this stack's ${bits}-bit pictures` : '') + (st.min_known === false ? ', until a section is read' : '') +
    ', if that is lower). Going below the lowest threshold already prepared for a section ' +
    'recalculates it, which is slower the lower it goes.';
  // (raised to the floor only once the floor is known: before a frame is decoded it is the 16-bit one, and a 12-bit stack's
  // saved lower threshold would be lost to it)
  // (the preview, asked with the lower one, answered for the floor and was set aside as outdated: asked again)
  if (st.min_known !== false && params.threshold < minThreshold()) {
    params.threshold = minThreshold(); fillControls();
    if (pvActive) preview();
  }
  if (pv.levels && pv.levels.signal_max) {
    const top = Math.max(1000, Math.ceil(pv.levels.signal_max / 500) * 500);
    if (thrHi !== top) { thrHi = top; $('dThr').value = thrToSlider(params.threshold); $('dPk').value = pkToSlider(params.min_peak); }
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
  $('dRun').disabled = run.running || !!(st.stale && (st.stale.all || (st.stale.sections || []).length)); $('dCancel').hidden = !run.running;
  $('dProg').hidden = !run.running; $('dProg').max = Math.max(1, run.total); $('dProg').value = run.done;
  rs.className = run.error ? 'astatus bad' : 'astatus';
  if (run.running) rs.textContent = `Section ${run.done} of ${run.total} · ${fmtN(run.cells)} cells` +
                                    (run.eta != null ? ` · about ${fmtDur(run.eta)} left` : '');
  else if (run.total) rs.textContent = (run.finished ? `${fmtN(run.cells)} cells in ${run.total} sections.` :
                                        `Stopped after ${run.done} of ${run.total} sections: ${fmtN(run.cells)} cells.`);
  else rs.textContent = '';
  showRun(run);
  if (run.total && run.reused) rs.textContent += ` (${run.reused} kept from before)`;
  if (run.error) rs.textContent += ' ' + run.error;
  // (greyed until a marker has cells: by a run, points added, or a loaded .csv; its dialog then picks all or the shown)
  const none = !st.markers.some(m => m.sections);
  $('dSave').disabled = none;
  $('dSaveRow').title = none ? 'Nothing to export yet: find the cells first ("Find cells in all sections"), add points, or load a .csv.' : '';
  // D: the kept cells, all markers' and the selected section's (the page's own copy: keptCells)
  const total = st.markers.reduce((n, m) => n + m.cells, 0), withCells = st.markers.filter(m => m.sections).length;
  $('dKeptStatus').textContent = withCells ?
    `${fmtN(total)} cells kept${st.markers.length > 1 ? ` in ${withCells} of ${st.markers.length} markers` : ''}.` :
    'No cells kept yet: find them in C (Find cells in all sections).';
  showSectionKept();
  const mixed = st.markers.filter(m => (m.by_params || []).length > 1);
  $('dMixed').hidden = !mixed.length;
  $('dMixed').textContent = mixed.map(m =>
    `Note: ${m.name}\u2019s ${m.sections} kept sections were found with ${m.by_params.length} different settings.`).join(' ');
  window.dispatchEvent(new Event('celledits'));        // (edit.js: the cells' Undo / Redo, while C or D is open)
  window.dispatchEvent(new CustomEvent('cellssaved', { detail: !!st.unsaved }));      // (edit.js: what is not saved yet)
  if (st.saved_to && !saving) { $('dSaveStatus').textContent = ({ load: 'As loaded from: ', save: 'Saved: ' }[st.saved_kind] || 'Exported: ') + st.saved_to.split(/[\\/]/).pop(); $('dSaveStatus').title = st.saved_to;
                     $('dSaveStatus').className = 'astatus';
    const mv = st.saved_moved || [];                   // (the cells went along; the file did not)
    if (mv.length) {
      $('dSaveStatus').textContent += `. ${mv.length} section${mv.length > 1 ? 's' : ''} with cells moved since: the cells moved too, ` +
        'but export again to update their atlas positions and regions in the file.';
      $('dSaveStatus').className = 'astatus bad';
    } }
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
  forgetCellSelection();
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
                             q.min_um !== params.min_um || q.max_um !== params.max_um || q.min_peak !== params.min_peak || modeOf(q) !== modeOf(params))) return;
    (msg.preview ? pvCells : keptOf(msg.marker || 'm1')).set(String(msg.id), msg.cells);
    if (!msg.preview) showSectionKept();
    if (!msg.preview && msg.edit !== 'move' && String(msg.id) === String(state.selected)) forgetCellSelection(msg.marker || 'm1');
    if (msg.preview) for (const k of [...pvCells.keys()]) if (k !== String(msg.id)) pvCells.delete(k);
    redrawSoon(state.ribbons || String(msg.id) === state.selected);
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
  await folderCells();
}

// ---- the cells that came with the transforms folder (its <name>_points.csv): loaded with it ------------------------
// Once per folder (the Section Assembler remembers: a reloaded page doesn't load them again). They take the place of
// every marker there; cells not saved as they are (Save as, or an export of every marker for NeuroInfo) are asked about first: replace
// them, export them first (then replace), or keep them (the folder's are not loaded; yours follow the new transforms).
let folderCellsBusy = false;
export async function folderCells() {
  if (folderCellsBusy || !dstate || !dstate.available) return;
  folderCellsBusy = true;
  const ks = $('dKeptStatus');
  try {
    let st = null;
    try { st = await post({ op: 'state' }); } catch (e) {}
    if (!st || !st.available) return;
    show(st);
    const fc = st.folder_cells;
    if (!fc) return;
    if (fc.too_big) {
      show(await post({ op: 'folder_cells_skip' }));
      ks.textContent = `${fc.name} came with these transforms, but at ${Math.round(fc.size / 2 ** 20)} MB it is too large ` +
                       'to load here.';
      return;
    }
    for (;;) {
      const mine = markerList().filter(m => m.cells), n = mine.reduce((k, m) => k + m.cells, 0);
      if (!mine.length || !dstate.unsaved) break;          // (none, or all of them saved as they are: replaced)
      const a = await askFolderCells(fc, n, mine.length);
      if (a === 'replace') break;
      if (a === 'export') { await exportCells('export_xml', true); continue; }   // (exported: replaced; else asked again)
      show(await post({ op: 'folder_cells_skip' }));
      ks.textContent = `Kept your cells: ${fc.name}, which came with these transforms, was not loaded (Load .csv… loads it).`;
      return;
    }
    ks.textContent = `Loading the cells that came with these transforms (${fc.name})…`;
    await cellsBusy(async () => {
      const r = await fetch('detect/folder_cells.csv');
      if (!r.ok) throw new Error(await r.text() || `${r.status}`);
      await addCsv(fc.name, await r.text(), { folder: true, replaceAll: true });
    });
  } catch (e) {
    ks.textContent = `Couldn\u2019t load the cells that came with these transforms: ${e.message}`;
  } finally { folderCellsBusy = false; }
}
function askFolderCells(fc, n, markers) {
  const dlg = $('cellsAsk');
  $('cellsAskText').textContent =
    `${fc.name}. You have ${fmtN(n)} cells (${markers} marker${markers > 1 ? 's' : ''}) that are ` +
    'not saved as they are now. Loading the folder\u2019s cells replaces yours.\n\nYour cells stay ' +
    'correct either way: they are placed in the atlas by whichever transforms are shown.';
  return new Promise(resolve => {
    dlg.returnValue = '';
    dlg.addEventListener('close', () => resolve(dlg.returnValue || 'keep'), { once: true });
    dlg.showModal();
  });
}
// the run's cells as the Section Assembler has them (also after other transforms were loaded: their atlas places changed)
export async function reloadRunCells() {
  if (!dstate || !dstate.available) return;
  await cellsBusy(async () => {
    const r = await (await fetch('detect/results.json')).json();
    keptCells.clear();
    for (const [mid, secs] of Object.entries(r.markers || {}))
      for (const [id, cells] of Object.entries(secs)) keptOf(mid).set(id, cells);
    rebuildPoints(); drawCut(); showSectionKept();
    await nextFrame();                                // (gone once they are on screen)
  });
}
// "Drawing cells…" over the 3D view while fn runs (nested: shown until the last one ends); it gets a frame to show first
let cellsBusyN = 0;
const nextFrame = () => new Promise(r => requestAnimationFrame(() => setTimeout(r, 0)));
async function cellsBusy(fn) {
  if (cellsBusyN++ === 0) { say('cells', 'Drawing cells\u2026'); await nextFrame(); }
  try { return await fn(); }
  finally { if (--cellsBusyN === 0) unsay('cells'); }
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
let lastFill = null;                               // (the filled gaps last drawn complete)
let lastOver = null;                               // (the over-threshold layer last drawn complete)
// (the pixels over the threshold are always marked over the brightness above surround: its "Mark pixels over the
// threshold" checkbox went, 2026-12-07)
// What `draw(context)` draws, in diagonal stripes STRIPE_PX screen pixels wide, whatever the zoom (they move with the picture)
const STRIPE_PX = 4;
let stripeLayer = null, stripeTile = null;
function drawStriped(ctx, v, draw) {
  const dpr = window.devicePixelRatio || 1, { width: w, height: h } = ctx.canvas;
  const n = Math.max(4, Math.round(2 * STRIPE_PX * Math.SQRT2 * dpr));    // (the pattern's repeat, across and down)
  if (!stripeTile || stripeTile.width !== n) {
    stripeTile = document.createElement('canvas'); stripeTile.width = stripeTile.height = n;
    const g = stripeTile.getContext('2d');
    g.beginPath(); g.moveTo(0, 0); g.lineTo(n / 2, 0); g.lineTo(0, n / 2); g.closePath();
    g.moveTo(n, 0); g.lineTo(n, n / 2); g.lineTo(n / 2, n); g.lineTo(0, n); g.closePath(); g.fill();
  }
  stripeLayer = stripeLayer || document.createElement('canvas');
  if (stripeLayer.width !== w || stripeLayer.height !== h) { stripeLayer.width = w; stripeLayer.height = h; }
  const g = stripeLayer.getContext('2d');
  g.setTransform(1, 0, 0, 1, 0, 0); g.globalCompositeOperation = 'source-over'; g.clearRect(0, 0, w, h);
  g.setTransform(ctx.getTransform()); draw(g);
  const ox = Math.round(dpr * v.ox) % n, oy = Math.round(dpr * v.oy) % n;
  g.setTransform(1, 0, 0, 1, ox, oy); g.globalCompositeOperation = 'destination-in';
  g.fillStyle = g.createPattern(stripeTile, 'repeat'); g.fillRect(-ox, -oy, w, h);
  ctx.save(); ctx.setTransform(1, 0, 0, 1, 0, 0); ctx.drawImage(stripeLayer, 0, 0); ctx.restore();
}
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
  // over the picture: the dark gaps filled for the background, striped. As the over-threshold layer below: asked for after the
  // picture's own tiles, the last complete one shown while new ones come
  if (!sig && !$('dSignal').checked && $('dShowFill').checked && pv.filled && signalReady(pv)) {
    const fbase = `det|fill|${pv.id}|${pv.gen}|${params.channel}|`;
    const fill = {
      prefix: `${fbase}${pv.sig_gen}|${own || ''}|`, base: fbase, W, H, tile: pv.tile || 512, top: false, ask: !got.missing,
      url: (L, x, y) => layer.url(L, x, y) + `&show=fill&sg=${pv.sig_gen}` };
    const g1 = drawTileLayer(ctx, s, v, T, Object.assign({}, fill, { draw: false }));
    const old = g1.missing && lastFill && lastFill.base === fbase && lastFill.prefix !== fill.prefix;
    drawStriped(ctx, v, g => drawTileLayer(g, s, v, T, Object.assign({}, old ? lastFill : fill, { ask: false })));
    if (!got.missing && !g1.missing) lastFill = fill;
  }
  // over it (with brightness above surround, always): those pixels pale red, each piece outlined; for
  // the preview's basins as they are (bgen) at this threshold, mode and sizes. Asked for once the picture's own tiles are
  // in (one queue of tiles: drawTileLayer); the last complete one stays under while new ones come
  if (sig && pv.bgen && pv.basins_um === params.min_um) {
    const q = `${Math.floor(Math.max(params.threshold, minThreshold()))}|${modeOf(params)}|${params.min_um}|${params.max_um}`;
    const obase = `det|over|${pv.id}|${pv.gen}|${pv.bgen}|`;
    const over = {
      prefix: `${obase}${q}|`, base: obase, W, H, tile: pv.tile || 512, top: false, ask: !got.missing,
      url: (L, x, y) => `detect/tile?id=${pv.id}&gen=${pv.gen}&channel=${params.channel}&level=${L}&x=${x}&y=${y}&show=over` +
                        `&bg=${pv.bgen}&thr=${Math.max(params.threshold, minThreshold())}&mode=${modeOf(params)}` +
                        `&min=${params.min_um}&max=${params.max_um}` };
    // (see-through: the old layer and the new one drawn together would show both sets of outlines, so while the new
    // one's tiles come only the old one is drawn, and then only the new one)
    const g2 = drawTileLayer(ctx, s, v, T, Object.assign({}, over, { draw: false }));
    const old = lastOver && lastOver.base === obase && lastOver.prefix !== over.prefix;
    if (g2.missing && old) drawTileLayer(ctx, s, v, T, Object.assign({}, lastOver, { ask: false }));
    else drawTileLayer(ctx, s, v, T, Object.assign({}, over, { ask: false }));
    if (!got.missing && !g2.missing) lastOver = over;
  }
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
// (a level kept from a brighter section can be beyond this one's histogram: its line is then at the edge, still there to drag)
const histX = (x, w) => Math.min(w - 1, Math.max(0, w * (x - hist.range[0]) / (hist.range[1] - hist.range[0])));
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
    const at = Math.round(histX(x, w)) + 0.5;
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
  const r = $('dHist').getBoundingClientRect(), px = x => histX(x, r.width);
  const [lo, hi] = levelsNow(), at = e.clientX - r.left, dLo = Math.abs(at - px(lo)), dHi = Math.abs(at - px(hi));
  const dThr = hist.kind === 'signal' ? Math.abs(at - px(params.threshold)) : Infinity;
  if (Math.min(dLo, dHi, dThr) > GRAB_PX) return null;
  if (dThr <= Math.min(dLo, dHi)) return 'threshold';                      // (on a level line too: the threshold first)
  return dLo < dHi || (dLo === dHi && at < px(lo)) ? 'black' : 'white';   // (lines together: the side pointed at)
}
function dragHistLine(e, final) {
  const x = histValueAt(e);
  if (histDrag === 'threshold') {                   // (as the threshold slider: shown at once, previewed ten times a second)
    const v = Math.max(lowestThreshold(), Math.round(x));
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

// the 2D cell circles' diameter in um on the section (the 2D toolbar's Marker size slider, 20-120, kept in localStorage): they
// scale with the zoom; a cell found larger is drawn at its own size. Kept cells only: the preview's are drawn at the size
// found (drawDetectLayer)
// Auto (the default): from how closely the kept cells sit, over every section together (one size for all: autoCellUm)
const CELL2D_KEY = 'atlas3d.cell2dUm', CELL2D_AUTO_KEY = 'atlas3d.cell2dAuto';
let cell2dManual = 60, cell2dAuto = true, autoUm = 60, cell2dUm = 60;
try {
  const v = +localStorage.getItem(CELL2D_KEY); if (v >= 5 && v <= 120) cell2dManual = v;
  cell2dAuto = localStorage.getItem(CELL2D_AUTO_KEY) !== '0';
} catch (e) {}
function showCellSize() {
  cell2dUm = cell2dAuto ? autoUm : cell2dManual;
  $('cellSize').value = cell2dUm; $('cellSizeN').textContent = `${cell2dUm} µm`;
  $('cellSizeAuto').checked = cell2dAuto;
}
showCellSize();
$('cellSize').addEventListener('input', () => {
  cell2dManual = +$('cellSize').value; cell2dAuto = false;
  try { localStorage.setItem(CELL2D_KEY, String(cell2dManual)); localStorage.setItem(CELL2D_AUTO_KEY, '0'); } catch (e) {}
  showCellSize(); drawCut();
});
$('cellSizeAuto').addEventListener('change', () => {
  cell2dAuto = $('cellSizeAuto').checked;
  try { localStorage.setItem(CELL2D_AUTO_KEY, cell2dAuto ? '1' : '0'); } catch (e) {}
  showCellSize(); drawCut();
});
// The typical distance from a cell to its nearest neighbour on its section (the median, over every shown marker's kept
// cells in every section; each counted up to NN_CAP), and circles AUTO_FRACTION of that across (AUTO_MIN .. AUTO_MAX um):
// neighbours then barely overlap, and dense stacks get small circles, sparse ones larger. A grid of NN_BIN um cells finds
// the neighbours (looking two cells around); past 200 000 cells only a sample is measured (every cell is a neighbour).
const NN_BIN = 25, NN_CAP = 50, AUTO_FRACTION = 0.7, AUTO_MIN = 6, AUTO_MAX = 35;
function autoCellUm() {
  const f = dstate && dstate.frame;
  if (!f) return autoUm;
  const us = f.w * f.pixel_um, ut = f.h * f.pixel_um;
  const bySection = new Map();
  for (const m of markerList()) {
    if (isHidden(m.id)) continue;
    for (const [sid, c] of keptOf(m.id)) if (c.st.length) (bySection.get(sid) || bySection.set(sid, []).get(sid)).push(c.st);
  }
  let total = 0; for (const ls of bySection.values()) for (const l of ls) total += l.length;
  if (total < 2) return autoUm;
  const every = Math.max(1, Math.ceil(total / 200000)), d = [];
  for (const lists of bySection.values()) {
    const xs = [], ys = [];
    for (const l of lists) for (const p of l) { xs.push(p[0] * us); ys.push(p[1] * ut); }
    const grid = new Map(), key = (i, j) => i * 1000003 + j;
    for (let k = 0; k < xs.length; k++) {
      const g = key(Math.floor(xs[k] / NN_BIN), Math.floor(ys[k] / NN_BIN));
      (grid.get(g) || grid.set(g, []).get(g)).push(k);
    }
    for (let k = 0; k < xs.length; k += every) {
      const i0 = Math.floor(xs[k] / NN_BIN), j0 = Math.floor(ys[k] / NN_BIN);
      let best = NN_CAP * NN_CAP;
      for (let i = i0 - 2; i <= i0 + 2; i++) for (let j = j0 - 2; j <= j0 + 2; j++) {
        const cell = grid.get(key(i, j)); if (!cell) continue;
        for (const q of cell) {
          if (q === k) continue;
          const dx = xs[q] - xs[k], dy = ys[q] - ys[k], dd = dx * dx + dy * dy;
          if (dd < best) best = dd;
        }
      }
      d.push(Math.sqrt(best));
    }
  }
  d.sort((a, b) => a - b);
  const median = d[Math.floor(d.length / 2)];
  return Math.round(Math.min(AUTO_MAX, Math.max(AUTO_MIN, AUTO_FRACTION * median)));
}
function measureCellSize() {
  const um = autoCellUm();
  if (um !== autoUm) { autoUm = um; if (cell2dAuto) { showCellSize(); drawCut(); } }
}
// ---- the cells' symbols in 2D: each marker drawn in its NeuroInfo symbol, as big as the cell (to see them as circles,
// choose OpenCircle in D: the toolbar's "Draw markers as circles" went, 2026-12-07). The preview's and loaded .csv cells
// stay circles.
const FILLED = new Set(['Dot', 'FilledStar', 'FilledSquare', 'FilledDownTriangle']);
const LINES = new Set(['Cross', 'Plus', 'SnowFlake']);          // (strokes only: nothing to fill)
function poly(ctx, cs, ct, rs, rt, pts) {        // a closed outline of unit points [x, y] (y down), scaled to the cell
  pts.forEach(([x, y], i) => (i ? ctx.lineTo : ctx.moveTo).call(ctx, cs + x * rs, ct + y * rt));
  ctx.closePath();
}
const star = [...Array(10)].map((_, i) => { const a = -Math.PI / 2 + i * Math.PI / 5, r = i % 2 ? 0.42 : 1; return [r * Math.cos(a), r * Math.sin(a)]; });
// adds the symbol's path (one cell) to the current path: the circle's ellipse, or the shape inside it
const symbolOf = m => m.symbol || 'OpenCircle';
function symbolPath(ctx, sym, cs, ct, rs, rt) {
  const k = Math.SQRT1_2;
  switch (sym) {
    case 'Cross':
      ctx.moveTo(cs - k * rs, ct - k * rt); ctx.lineTo(cs + k * rs, ct + k * rt);
      ctx.moveTo(cs + k * rs, ct - k * rt); ctx.lineTo(cs - k * rs, ct + k * rt); return;
    case 'Plus':
      ctx.moveTo(cs - rs, ct); ctx.lineTo(cs + rs, ct); ctx.moveTo(cs, ct - rt); ctx.lineTo(cs, ct + rt); return;
    case 'SnowFlake':
      for (let i = 0; i < 3; i++) {
        const a = Math.PI / 2 + i * Math.PI / 3, x = Math.cos(a), y = Math.sin(a);
        ctx.moveTo(cs - x * rs, ct - y * rt); ctx.lineTo(cs + x * rs, ct + y * rt);
      }
      return;
    case 'OpenUpTriangle': poly(ctx, cs, ct, rs, rt, [[0, -1], [0.866, 0.5], [-0.866, 0.5]]); return;
    case 'OpenDownTriangle': case 'FilledDownTriangle': poly(ctx, cs, ct, rs, rt, [[0, 1], [0.866, -0.5], [-0.866, -0.5]]); return;
    case 'OpenSquare': case 'FilledSquare': poly(ctx, cs, ct, rs, rt, [[-k, -k], [k, -k], [k, k], [-k, k]]); return;
    case 'OpenStar': case 'FilledStar': poly(ctx, cs, ct, rs, rt, star); return;
    case 'Flower':
      for (let i = 0; i < 6; i++) {
        const a = i * Math.PI / 3, x = cs + 0.6 * rs * Math.cos(a), y = ct + 0.6 * rt * Math.sin(a);
        ctx.moveTo(x + 0.4 * rs, y); ctx.ellipse(x, y, 0.4 * rs, 0.4 * rt, 0, 0, 2 * Math.PI);
      }
      return;
    default:                                      // (OpenCircle, Dot, and any other)
      ctx.moveTo(cs + rs, ct); ctx.ellipse(cs, ct, rs, rt, 0, 0, 2 * Math.PI);
  }
}

// While the 2D view shows the one channel searched: a small picture of the section in that channel (detect_session.small_png),
// under the tiles and until they come, instead of the section's picture in all its colours. undefined: not in that view, or
// there is none (the usual picture then); null: asked for, in a moment. The sections next to it are asked for along with it.
const smallPics = new Map();          // `id|channel` -> {img (null: none yet), lv (the levels asked with), busy, failed}; oldest first
const SMALL_KEEP = 24;
function askSmall(id, lv) {
  const key = `${id}|${params.channel}`;
  let e = smallPics.get(key);
  if (e && (e.busy || e.failed || e.lv === lv)) return e;
  if (!e) { e = { img: null }; smallPics.set(key, e); }
  while (smallPics.size > SMALL_KEEP) smallPics.delete(smallPics.keys().next().value);
  e.lv = lv; e.busy = true;
  const img = new Image();
  img.onload = () => { e.img = img; e.busy = false; if (String(state.selected) === String(id)) drawCut(); };
  img.onerror = () => { e.failed = !e.img; e.busy = false; if (String(state.selected) === String(id)) drawCut(); };
  img.src = `detect/small?id=${id}&channel=${params.channel}${lv}`;
  return e;
}
export function smallPicture(s, id) {
  const pv = dstate && dstate.preview;
  if (!showsOwnPicture() || !dstate || !dstate.available || id === null || (pv && pv.id === String(id) && pv.error)) return undefined;
  const own = ownLevels('picture'), lv = own ? `&lo=${own[0]}&hi=${own[1]}` : '';
  const read = pv && pv.id === String(id) && pv.gen && pv.dims, had = smallPics.get(`${id}|${params.channel}`);
  const e = read && had ? had : askSmall(id, lv);       // (its tiles are there or coming: no need to follow the levels)
  if (e.img) for (const d of [1, -1]) { const n = neighbour(id, d); if (n !== null && n !== undefined) askSmall(n, lv); }
  return e.failed ? undefined : e.img;
}

// The preview's cells outlined along their pixels (detect_session.outlines), instead of circles, once zoomed in to about the
// picture's own pixels (not over the brightness above surround: its tiles have outlines). Asked for the part in view and as
// much again around it; the last ones stay until the newest are in. false: none to draw (circles then)
const CELL_COLOR = '#ffe066', DIM_COLOR = '#a8a8a8', OUTLINE_PX = 1.25, OUTLINE_ZOOM = 1.5, OUTLINE_MAX = 8192;
let outline = null, outlineBusy = false;      // {base, settings, box, cells, dim (Path2D, in the frame's pixels)}
function drawOutlines(ctx, s, v, T, pv, id) {
  if (!pv || pv.id !== id || !pv.dims || !pv.gen || $('dSignal').checked) return false;
  const [W, H] = pv.dims, dpr = window.devicePixelRatio || 1;
  const perPx = Math.max(W / (Math.hypot(T[0], T[1]) * v.k * dpr), H / (Math.hypot(T[2], T[3]) * v.k * dpr));   // (frame pixels per screen pixel)
  if (perPx > OUTLINE_ZOOM) return false;
  const base = `${id}|${pv.gen}|${params.channel}`;
  const thr = Math.max(params.threshold, minThreshold());
  const settings = `bg=${pv.bgen}&thr=${thr}&mode=${modeOf(params)}&min=${params.min_um}&max=${params.max_um}&peak=${params.min_peak}`;
  const [s0, t0, s1, t1] = viewedPart(s, v, T, W, H).rect, see = [s0 * W, t0 * H, s1 * W, t1 * H];
  const covers = o => o.box[0] <= see[0] && o.box[1] <= see[1] && o.box[2] >= see[2] && o.box[3] >= see[3];
  const mine = outline && outline.base === base ? outline : null;
  if (pv.bgen && pv.basins_um === params.min_um && !outlineBusy && see[2] > see[0] && see[3] > see[1] &&
      !(mine && mine.settings === settings && (covers(mine) || mine.failed)))
    askOutlines(id, base, settings, see, W, H);
  if (!mine || mine.failed || !covers(mine)) return false;
  const det = Math.abs(T[0] * T[3] - T[1] * T[2]);
  ctx.save(); ctx.transform(...T); ctx.scale(1 / W, 1 / H);
  ctx.lineWidth = OUTLINE_PX * Math.sqrt(W * H) / (v.k * Math.sqrt(det)); ctx.lineCap = 'round';
  ctx.strokeStyle = DIM_COLOR; ctx.stroke(mine.dim);
  ctx.strokeStyle = CELL_COLOR; ctx.stroke(mine.cells);
  ctx.restore();
  return true;
}
function askOutlines(id, base, settings, [x0, y0, x1, y1], W, H) {
  const mx = Math.max(0, Math.min((x1 - x0) / 2, (OUTLINE_MAX - (x1 - x0)) / 2 - 2)), my = Math.max(0, Math.min((y1 - y0) / 2, (OUTLINE_MAX - (y1 - y0)) / 2 - 2));
  const box = [Math.max(0, Math.floor(x0 - mx)), Math.max(0, Math.floor(y0 - my)), Math.min(W, Math.ceil(x1 + mx)), Math.min(H, Math.ceil(y1 + my))];
  const path = e => {
    const p = new Path2D();
    for (let i = 0; i < e.v.length; i += 3) { p.moveTo(e.v[i], e.v[i + 1]); p.lineTo(e.v[i], e.v[i + 2]); }
    for (let i = 0; i < e.h.length; i += 3) { p.moveTo(e.h[i + 1], e.h[i]); p.lineTo(e.h[i + 2], e.h[i]); }
    return p;
  };
  outlineBusy = true;
  fetch(`detect/outlines?id=${id}&${settings}&x0=${box[0]}&y0=${box[1]}&x1=${box[2]}&y1=${box[3]}`)
    .then(async r => { if (!r.ok) throw new Error(String(r.status)); const e = await r.json(); outline = { base, settings, box, cells: path(e.cells), dim: path(e.dim) }; })
    .catch(() => { outline = { base, settings, box, failed: true }; })       // (circles; asked again at the next change)
    .finally(() => { outlineBusy = false; drawCut(); });
}

// The ribbon views (sagittal.js): one ribbon's cells, those kept whose middles are in its strip, of the shown markers. ctx: in
// the view's own um, cut to the ribbon; T: the section's picture (s, t) -> there; off = [per s, per t, at 0]: how far
// to the side of the cut (left-right; up-down) a place of the picture is, um; half: the ribbon's half width; win: [left, top, right,
// bottom] in view; k: screen pixels per um. Zoomed out, where the symbols would be too small to tell apart, each cell is a dot.
const RIBBON_DOT_PX = 1.25, RIBBON_SYMBOL_PX = 3.5;              // (radii on the screen: of a dot at least; from which symbols are drawn)
export function drawRibbonCells(ctx, id, s, T, off, half, win, k) {
  const sets = [];
  for (const l of loaded) if (l.show && !l.pending && l.bySection && l.bySection[id]) sets.push([l.bySection[id], l.css, 'OpenCircle']);
  for (const m of markerList()) {
    const c = !isHidden(m.id) && keptOf(m.id).get(String(id));
    if (c && c.st.length) sets.push([c.st, m.color, symbolOf(m)]);
  }
  if (!sets.length) return;
  const e = s.mesh.matrix.elements, um = Math.hypot(e[0], e[1], e[2]) / sectionUm(s)[0];         // (the atlas's um per um of the section)
  const least = cell2dUm / 2 * um, dots = least * k < RIBBON_SYMBOL_PX, minR = Math.max(least, RIBBON_DOT_PX / k);
  ctx.save();
  ctx.lineWidth = 1.5 / k;
  for (const [st, color, sym] of sets) {
    ctx.beginPath();
    for (let i = 0; i < st.length; i++) {
      const c = st[i], cs = c[0], ct = c[1];
      if (Math.abs(off[0] * cs + off[1] * ct + off[2]) > half) continue;
      const r = Math.max(c[2] / 2 * um, minR), y = T[1] * cs + T[3] * ct + T[5];
      const x = T[0] * cs + T[2] * ct + T[4];
      if (y < win[1] - r || y > win[3] + r || x < win[0] - r || x > win[2] + r) continue;
      if (dots) { ctx.moveTo(x + r, y); ctx.arc(x, y, r, 0, 2 * Math.PI); } else symbolPath(ctx, sym, x, y, r, r);
    }
    ctx.fillStyle = ctx.strokeStyle = color;
    if (dots) ctx.fill();
    else {
      if (FILLED.has(sym)) { ctx.globalAlpha = 0.55; ctx.fill(); ctx.globalAlpha = 1; }
      ctx.stroke();
    }
  }
  ctx.restore();
}

export function drawDetectLayer(ctx, s, v) {
  const id = state.selected, T = displayTransform(s, id), pv = dstate && dstate.preview;      // (where the picture is drawn)
  const detail = channelOnly() || $('dSignal').checked;
  const tiled = pvActive && pv && detail && pv.id === id && pv.dims && pv.gen;
  if (!tiled) hideLevels();                      // (the levels are the detail tiles': shown only with them)
  if (tiled) { drawTiles(ctx, s, v, T, pv); drawPixelGrid(ctx, s, v, T, ...pv.dims); }
  else if (pvActive && pv && detail && id !== null && !pv.error) {
    // (the preview is on but this section's channel is still being read: its picture will look different, one channel)
    const ch = dstate.channels[params.channel];
    showLoading(`Loading ${ch ? ch.name : 'the channel'}…`);
  } else if (id !== null) {
    drawFrameTiles(ctx, s, v, T, id);                                 // (the normal view: sharper as it zooms in)
    const wh = finestPicture(s); if (wh) drawPixelGrid(ctx, s, v, T, ...wh);
  }
  else showLoading('');
  // the cells: loaded .csv sets (in their colours, when shown), then the preview's or the kept ones on top
  const sets = [];
  if (id !== null) for (const l of loaded) if (l.show && !l.pending && l.bySection && l.bySection[id]) sets.push([l.bySection[id], l.css, 'OpenCircle']);
  // each shown marker's kept cells in its colour; the preview's (yellow) instead of the selected marker's
  const pvc = id !== null && pvCells.get(id);
  for (const m of markerList()) {
    if (isHidden(m.id) || (pvc && m.id === dstate.active)) continue;
    const c = keptOf(m.id).get(id);
    if (c && c.st.length) sets.push([c.st, m.color, symbolOf(m)]);
  }
  // (zoomed in: their own outlines, see drawOutlines; else circles)
  if (pvc && !drawOutlines(ctx, s, v, T, pv, id)) {
    if (pvc.dim) sets.push([pvc.dim, DIM_COLOR, 'OpenCircle', true]);          // (under the minimum peak: not cells)
    if (pvc.st.length) sets.push([pvc.st, CELL_COLOR, 'OpenCircle', true]);   // (true: at the size found, see below)
  }
  if (sets.length) {
    const [us, ut] = sectionUm(s), det = Math.abs(T[0] * T[3] - T[1] * T[2]);
    ctx.save(); ctx.transform(...T);
    ctx.lineWidth = 1.5 / (v.k * Math.sqrt(det));
    // (cell2dUm across, or the cell's own size if larger; and never under a pixel on screen. The preview's: exactly the
    // size found, the diameter of a circle of its area, to judge the size limits by)
    const pxS = 1 / (v.k * Math.hypot(T[0], T[1])), pxT = 1 / (v.k * Math.hypot(T[2], T[3]));
    const minS = Math.max(cell2dUm / 2 / us, pxS), minT = Math.max(cell2dUm / 2 / ut, pxT);
    for (const [st, color, sym, own] of sets) {
      const ms = own ? pxS : minS, mt = own ? pxT : minT;
      ctx.strokeStyle = color;
      ctx.beginPath();
      for (const [cs, ct, d] of st) symbolPath(ctx, sym, cs, ct, Math.max(d / 2 / us, ms), Math.max(d / 2 / ut, mt));
      if (FILLED.has(sym)) { ctx.globalAlpha = 0.55; ctx.fillStyle = color; ctx.fill(); ctx.globalAlpha = 1; }
      ctx.stroke();
    }
    // (the preview cell under the pointer: a white ring; its size in the label beside the pointer, pvHoverAt)
    if (pvc && pvHover >= 0 && pvOne(pvc, pvHover)) {
      const [cs, ct, d] = pvOne(pvc, pvHover);
      ctx.beginPath(); ctx.ellipse(cs, ct, Math.max(d / 2 / us, pxS), Math.max(d / 2 / ut, pxT), 0, 0, 2 * Math.PI);
      ctx.lineWidth = 3 / (v.k * Math.sqrt(det)); ctx.strokeStyle = '#ffffff'; ctx.stroke();
    }
    // (C or D open: the selected cells filled in their colour inside a white ring; the one under the pointer brighter)
    if (cellsMode() && (selectedCells.size || hover)) {
      const px = 1 / (v.k * Math.sqrt(det));             // (one screen pixel, in the picture's units)
      const one = (mid, i, f) => {
        const c = keptOf(mid).get(id), m = markerList().find(x => x.id === mid);
        if (!c || !m || isHidden(mid) || !c.st[i]) return;
        const [cs, ct, d] = c.st[i], rs = Math.max(d / 2 / us, minS), rt = Math.max(d / 2 / ut, minT);
        f(cs, ct, rs, rt, m.color, symbolOf(m));
      };
      for (const key of selectedCells) {
        const [mid, i] = splitKey(key);
        one(mid, i, (cs, ct, rs, rt, color, sym) => {
          ctx.beginPath(); symbolPath(ctx, sym, cs, ct, rs, rt);
          if (!LINES.has(sym)) { ctx.globalAlpha = 0.45; ctx.fillStyle = color; ctx.fill(); ctx.globalAlpha = 1; }
          ctx.lineWidth = (LINES.has(sym) ? 3 : 2) * px; ctx.strokeStyle = color; ctx.stroke();
          ctx.beginPath(); ctx.ellipse(cs, ct, rs + 3 * px, rt + 3 * px, 0, 0, 2 * Math.PI);
          ctx.lineWidth = 2 * px; ctx.strokeStyle = '#ffffff'; ctx.stroke();
        });
      }
      if (hover) one(hover.mid, hover.i, (cs, ct, rs, rt, color, sym) => {
        ctx.save(); ctx.globalCompositeOperation = 'lighter';
        ctx.beginPath(); symbolPath(ctx, sym, cs, ct, rs, rt);
        if (!LINES.has(sym)) { ctx.globalAlpha = 0.3; ctx.fillStyle = color; ctx.fill(); ctx.globalAlpha = 1; }
        ctx.lineWidth = 3.5 * px; ctx.strokeStyle = color; ctx.stroke(); ctx.stroke();
        ctx.restore();
      });
    }
    ctx.restore();
  }
  if (gauge && gauge.at) drawGauge(ctx, s, v, T);
  drawRubber(ctx);
}

// ---- C or D open: the kept cells edited by hand in the 2D view -------------------------------------------------------
// The cell under the pointer is drawn brighter. A click selects it (Shift-click: adds it, or takes it out again); a drag
// moves it, and every other selected cell with it; a drag from no cell (or Alt-drag from anywhere) draws a rectangle and
// selects the cells in it (Shift: adds them); Delete (or Backspace) removes the selected ones; Esc, or a click on no
// cell, unselects. Right- or Ctrl-drag pans, as elsewhere in the 2D view. Only the kept cells of shown markers, as drawn (not the preview's yellow ones, nor a loaded set's
// shown in 3D only). Each move or delete is a step of the cells' own Undo, kept in the Section Assembler (cell_edit):
// the 2D bar's Undo / Redo and Ctrl+Z / Ctrl+Y are the cells' while C or D is open (edit.js). A moved cell keeps the
// brightness and size it was found with; its atlas place follows it.
let hover = null;                                  // {mid, i}: the cell under the pointer
const selectedCells = new Set();                   // 'mid:i' on the selected section
let cellDrag = null;                               // {items: [{mid, i, c, s0, t0}], at: [s, t], x, y, moved, key, shift}
let rubber = null;                                 // the rectangle being dragged: {x0, y0, x1, y1} (client px), shift
const cellKey = (mid, i) => `${mid}:${i}`;
const splitKey = k => { const j = k.lastIndexOf(':'); return [k.slice(0, j), +k.slice(j + 1)]; };
export function forgetCellSelection(mid) {         // (all, or one marker's)
  let any = false;
  for (const k of [...selectedCells]) if (mid === undefined || splitKey(k)[0] === mid) { selectedCells.delete(k); any = true; }
  if (mid === undefined || (hover && hover.mid === mid)) { if (hover) any = true; hover = null; }
  if (any) drawCut();
}
function editableCells(id) {                       // [{mid, c}]: the kept cells drawn on section id that can be edited
  if (!dstate || !dstate.available || id === null || !cellsMode()) return [];
  const pvc = pvCells.get(id), out = [];
  for (const m of markerList()) {
    if (isHidden(m.id) || (pvc && m.id === dstate.active)) continue;
    const c = keptOf(m.id).get(id);
    if (c && c.st.length) out.push({ mid: m.id, c });
  }
  return out;
}
function texAt(e, T) {                             // the pointer in the section's texture units (s, t), as drawn
  const [x, y] = viewPoint(e), [a, b, c, d, ex, f] = T, det = a * d - b * c;
  const X = x - ex, Y = y - f;
  return [(d * X - c * Y) / det, (a * Y - b * X) / det];
}
function cellAt(e) {                               // the cell whose circle (as drawn; at least 6 px) is under the pointer: nearest middle
  const id = state.selected, s = sections.get(id);
  if (!s || !cellsMode()) return null;
  const T = displayTransform(s, id), [ps, pt] = texAt(e, T), [us, ut] = sectionUm(s), v = viewNow();
  const umPx = us / (v.k * Math.hypot(T[0], T[1])), minR = Math.max(cell2dUm / 2, 6 * umPx);
  let best = null, bd = Infinity;
  for (const { mid, c } of editableCells(id)) {
    const st = c.st;
    for (let i = 0; i < st.length; i++) {
      const dx = (ps - st[i][0]) * us, dy = (pt - st[i][1]) * ut, q = dx * dx + dy * dy, r = Math.max(st[i][2] / 2, minR);
      if (q <= r * r && q < bd) { bd = q; best = { mid, i }; }
    }
  }
  return best;
}
export function cellHover(e) {                     // (view2d.js, on every move without a button down): true over a cell
  const h = cellsMode() && addingTo === null ? cellAt(e) : null;      // (adding: a click places a point, even on a cell)
  if ((h && h.mid) !== (hover && hover.mid) || (h && h.i) !== (hover && hover.i)) { hover = h; drawCut(); }
  pvHoverAt(h ? null : e);
  valueAt(e);
  return !!h;
}
export function clearCellHover() { pvHoverAt(null); valueAt(null); if (hover) { hover = null; drawCut(); } }
// The 2D status line's value under the pointer, while the preview's detail picture is shown: the channel's own value, or
// with "Show brightness above surround" that brightness (what the threshold is compared with). Asked of the Section
// Assembler (op value): the newest point only, one request at a time; shown after ML / DV / AP (view2d showWhere, valueText).
let valNow = '', valNext = null, valBusy = false;
export const valueText = () => valNow ? ` · <span class="val">${valNow}</span>` : '';
function showValue(text) {
  valNow = text;
  const el = document.getElementById('whereVal');
  if (el) el.innerHTML = valueText();
}
function valueAt(e) {
  const id = state.selected, s = id !== null && sections.get(id), pv = dstate && dstate.preview;
  const detail = channelOnly() || $('dSignal').checked;
  if (!e || !s || !pvActive || !pv || !detail || pv.id !== id || !pv.dims || !pv.gen) { valNext = null; if (valNow) showValue(''); return; }
  const [ps, pt] = texAt(e, displayTransform(s, id));
  if (ps < 0 || ps > 1 || pt < 0 || pt > 1) { valNext = null; if (valNow) showValue(''); return; }
  valNext = { op: 'value', id, gen: pv.gen, channel: params.channel, s: ps, t: pt, show: $('dSignal').checked ? 'signal' : 'picture' };
  if (!valBusy) askValue();
}
function askValue() {
  const q = valNext; valNext = null;
  if (!q) return;
  valBusy = true;
  post(q).then(r => {
    if (!r || r.error) { showValue(''); return; }
    const ch = dstate && dstate.channels[q.channel];
    showValue(q.show === 'signal' ? `${fmtN(r.value)} above surround` : `${ch ? escHtml(ch.name) : 'channel'} ${fmtN(r.value)}`);
  }).catch(() => {}).finally(() => { valBusy = false; if (valNext) askValue(); });
}
// The preview cell under the pointer (its circle as drawn, at least PV_HIT_PX across): ringed white, and a label beside
// the pointer with its size and brightness, to set the size limits and the threshold by
const PV_HIT_PX = 5;
let pvHover = -1;                     // (its place among the preview's cells, those under the minimum peak after them: pvOne)
const pvOne = (c, i) => c.st[i] || (c.dim && c.dim[i - c.st.length]);
const pvTip = document.createElement('div');
pvTip.id = 'pvCellTip'; pvTip.hidden = true;
document.body.appendChild(pvTip);
function pvCellAt(e) {
  const id = state.selected, s = id !== null && sections.get(id), c = pvActive && s && pvCells.get(id);
  if (!c || !pvOne(c, 0)) return -1;
  const T = displayTransform(s, id), [ps, pt] = texAt(e, T), [us, ut] = sectionUm(s), v = viewNow();
  const minR = PV_HIT_PX * us / (v.k * Math.hypot(T[0], T[1]));
  let best = -1, bd = Infinity;
  for (let i = 0, one; (one = pvOne(c, i)); i++) {
    const dx = (ps - one[0]) * us, dy = (pt - one[1]) * ut, q = dx * dx + dy * dy, r = Math.max(one[2] / 2, minR);
    if (q <= r * r && q < bd) { bd = q; best = i; }
  }
  return best;
}
function pvHoverAt(e) {                            // (e null: none)
  const i = e ? pvCellAt(e) : -1;
  if (i !== pvHover) { pvHover = i; drawCut(); }
  if (i < 0) { pvTip.hidden = true; return; }
  const c = pvCells.get(state.selected), [, , d, peak, mean] = pvOne(c, i);
  const big = d > params.max_um ? ' (over the largest)' : d < params.min_um ? ' (under the smallest)' : '';
  pvTip.textContent = `Ø ${d.toFixed(1)} µm${big}` + (peak != null ? ` · above surround: peak ${fmtN(Math.round(peak))}${i >= c.st.length ? ' (under the minimum)' : ''}` +
    (mean != null ? `, average ${fmtN(Math.round(mean))}` : '') : '');
  pvTip.hidden = false;
  const w = pvTip.offsetWidth, x = e.clientX + 14;               // (left of the pointer where it would run off the window)
  pvTip.style.left = `${x + w > window.innerWidth - 4 ? Math.max(4, e.clientX - 10 - w) : x}px`; pvTip.style.top = `${e.clientY + 16}px`;
}
export const cellDragging = () => cellDrag !== null;
export function cellDown(e) {                      // true: a left press while C or D is open (a cell, or a rectangle)
  pvHoverAt(null);
  if (!cellsMode() || e.button !== 0 || e.ctrlKey || e.metaKey || state.selected === null) return false;
  if (addingTo !== null) { e.preventDefault(); cellDrag = { items: [] }; addPoint(e); return true; }
  const h = e.altKey ? null : cellAt(e);
  if (!h) {                                        // (no cell under it, or Alt: a rectangle)
    e.preventDefault();
    rubber = { x0: e.clientX, y0: e.clientY, x1: e.clientX, y1: e.clientY, shift: e.shiftKey };
    cellDrag = { items: [], rubber: true };
    return true;
  }
  const id = state.selected, key = cellKey(h.mid, h.i), s = sections.get(id);
  if (e.shiftKey) {
    if (selectedCells.has(key)) selectedCells.delete(key); else selectedCells.add(key);
    cellDrag = { items: [], shift: true };
    drawCut();
    return true;
  }
  if (!selectedCells.has(key)) { selectedCells.clear(); selectedCells.add(key); }
  const items = [];
  for (const k of selectedCells) {
    const [mid, i] = splitKey(k), c = keptOf(mid).get(id);
    if (c && c.st[i]) items.push({ mid, i, c, s0: c.st[i][0], t0: c.st[i][1] });
  }
  cellDrag = { items, at: texAt(e, displayTransform(s, id)), x: e.clientX, y: e.clientY, moved: false, key };
  drawCut();
  return true;
}
export function cellMove(e) {
  if (rubber) { rubber.x1 = e.clientX; rubber.y1 = e.clientY; drawCut(); return; }
  const d = cellDrag, s = sections.get(state.selected);
  if (!d.items.length || !s) return;
  if (!d.moved && Math.hypot(e.clientX - d.x, e.clientY - d.y) < 3) return;        // (a click, not a drag, so far)
  d.moved = true;
  const [ps, pt] = texAt(e, displayTransform(s, state.selected)), ds = ps - d.at[0], dt = pt - d.at[1];
  for (const it of d.items) { it.c.st[it.i][0] = it.s0 + ds; it.c.st[it.i][1] = it.t0 + dt; }
  drawCut();
}
export async function cellUp() {
  if (rubber) { const r = rubber; rubber = null; cellDrag = null; selectInRect(r); return; }
  const d = cellDrag; cellDrag = null;
  if (!d || !d.items.length) return;
  if (!d.moved) {                                  // (a click on a cell of several selected: that one alone)
    selectedCells.clear(); selectedCells.add(d.key); drawCut();
    return;
  }
  const byMarker = new Map();
  for (const it of d.items) {
    if (!byMarker.has(it.mid)) byMarker.set(it.mid, { idx: [], s: [], t: [], c: it.c });
    const g = byMarker.get(it.mid);
    g.idx.push(it.i); g.s.push(it.c.st[it.i][0]); g.t.push(it.c.st[it.i][1]);
  }
  for (const [mid, g] of byMarker)
    await cellOp({ kind: 'move', marker: mid, id: String(state.selected), count: g.c.st.length, idx: g.idx, s: g.s, t: g.t });
}
// the rectangle let go: the editable cells whose middles are inside it selected (Shift: added); hardly moved, a click on
// no cell: everything unselected (Shift: nothing changes)
function selectInRect(r) {
  const small = Math.abs(r.x1 - r.x0) < 3 && Math.abs(r.y1 - r.y0) < 3;
  if (!r.shift) selectedCells.clear();
  const id = state.selected, s = sections.get(id);
  if (!small && s) {
    const T = displayTransform(s, id), v = viewNow(), b = cut.getBoundingClientRect();
    const xa = Math.min(r.x0, r.x1) - b.left, xb = Math.max(r.x0, r.x1) - b.left;
    const ya = Math.min(r.y0, r.y1) - b.top, yb = Math.max(r.y0, r.y1) - b.top;
    for (const { mid, c } of editableCells(id)) c.st.forEach(([cs, ct], i) => {
      const x = v.ox + v.k * (T[0] * cs + T[2] * ct + T[4]), y = v.oy + v.k * (T[1] * cs + T[3] * ct + T[5]);
      if (x >= xa && x <= xb && y >= ya && y <= yb) selectedCells.add(cellKey(mid, i));
    });
  }
  drawCut();
}
function drawRubber(ctx) {
  if (!rubber) return;
  const b = cut.getBoundingClientRect(), dpr = window.devicePixelRatio || 1;
  const x = Math.min(rubber.x0, rubber.x1) - b.left, y = Math.min(rubber.y0, rubber.y1) - b.top;
  const w = Math.abs(rubber.x1 - rubber.x0), h = Math.abs(rubber.y1 - rubber.y0);
  ctx.save(); ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.fillStyle = 'rgba(255, 255, 255, 0.08)'; ctx.fillRect(x, y, w, h);
  ctx.setLineDash([5, 4]); ctx.lineWidth = 1; ctx.strokeStyle = '#ffffff';
  ctx.strokeRect(Math.round(x) + 0.5, Math.round(y) + 0.5, Math.round(w), Math.round(h));
  ctx.restore();
}
export function cellClickAway() { if (cellsMode() && selectedCells.size) { selectedCells.clear(); drawCut(); } }
export async function deleteSelectedCells() {      // (main.js: Delete or Backspace while C or D is open)
  if (!selectedCells.size) return false;
  const id = String(state.selected), byMarker = new Map();
  for (const k of selectedCells) { const [mid, i] = splitKey(k); (byMarker.get(mid) || byMarker.set(mid, []).get(mid)).push(i); }
  selectedCells.clear(); hover = null;
  for (const [mid, idx] of byMarker) {
    const c = keptOf(mid).get(id);
    if (c) await cellOp({ kind: 'delete', marker: mid, id, count: c.st.length, idx });
  }
  return true;
}
let lastCellOp = Promise.resolve();
const cellOp = body => (lastCellOp = sendCellOp(body));
async function sendCellOp(body) {
  const st = await post(Object.assign({ op: 'cell_edit' }, body));
  if (!st) return;
  if (st.error) { alert(st.error); await reloadRunCells(); }    // (refused: the cells as the Section Assembler has them)
  show(st);
}
state.cellEdits = {
  undo: () => cellOp({ kind: 'undo' }),
  redo: () => cellOp({ kind: 'redo' }),
  idle: () => lastCellOp,                        // (once the answer to the last edit is in: next is then what the server has)
  next: which => dstate && (dstate.cell_next || [])[which === 'undo' ? 0 : 1] || null,     // ({id, what}: edit.js runSteps)
  counts: () => [dstate && dstate.cell_undo || 0, dstate && dstate.cell_redo || 0],
};
for (const id of ['detectBox', 'cellsBox']) $(id).addEventListener('toggle', () => { forgetCellSelection(); drawCut(); });

// ---- D's Add: points placed by hand ---------------------------------------------------------------------------------
function setAdding(mid) {
  if (mid !== null && state.ribbons) $('viewCoronal').click();       // (points are placed on a section)
  addingTo = mid;
  if (mid !== null && isHidden(mid)) {    // (adding to a hidden marker: it is shown, so the points can be seen)
    hiddenMarkers.delete(mid); rebuildPoints();
    const box = document.querySelector(`#dMarkers .mrow[data-id="${mid}"] input[type=checkbox]`);
    if (box) box.checked = true;
    if (dstate) show(dstate);                      // (and the export: it is no longer left out)
  }
  for (const b of document.querySelectorAll('#dMarkers .madd')) b.classList.toggle('on', b.closest('.mrow').dataset.id === mid);
  if (mid !== null) {
    forgetCellSelection(); hover = null;
    const m = markerList().find(x => x.id === mid);
    $('where').innerHTML = `<span class="dim">Click on the section to add a point to ${escHtml(m ? m.name : 'the marker')}. Esc stops.</span>`;
  } else $('where').innerHTML = '<span class="dim">Point at the section to name the region there.</span>';
  drawCut();
}
export function stopAdding() { if (addingTo !== null) { setAdding(null); return true; } return false; }   // (main.js: Esc)
$('cellsBox').addEventListener('toggle', () => { if (!$('cellsBox').open) stopAdding(); });
async function addPoint(e) {
  const id = state.selected, s = sections.get(id);
  if (!s) return;
  const [ps, pt] = texAt(e, displayTransform(s, id));
  if (!(ps >= 0 && ps <= 1 && pt >= 0 && pt <= 1)) return;          // (off the section: nothing)
  const c = keptOf(addingTo).get(id);
  await cellOp({ kind: 'add', marker: addingTo, id: String(id), count: c ? c.st.length : 0, s: [ps], t: [pt] });
}

// ---- the round cursor that measures a cell: the wheel sizes it, a click sets the smallest / largest size ----------
let gauge = null;                     // {which: 'min_um' | 'max_um', d: um, at: [x, y] css px in the panel}
function setGauge(g) {
  gauge = g;
  $('dMinG').classList.toggle('on', !!gauge && gauge.which === 'min_um');
  $('dMaxG').classList.toggle('on', !!gauge && gauge.which === 'max_um');
  if (gauge) $('where').innerHTML = `<span class="dim">Size the circle to a ${gauge.which === 'min_um' ? 'smallest' : 'largest'} cell with ` +
                                     'the mouse wheel, then click to use it. Esc cancels.</span>';
  else $('where').innerHTML = '<span class="dim">Point at the section to name the region there.</span>';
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
// The dots add up where they overlap on the screen, so how bright a region looks is the number of cells along the line of
// sight through it, however deep. Their opacity is set by itself at every frame (autoOpacity), so that where the cells are
// densest as seen (the densest 5% of them) they just add up to full brightness: the cells per um^2 seen from this direction
// (projDensity: the front, side and top projections, blended by how much the view looks along each), times the um^2 a dot
// covers at this zoom. The Brightness slider scales that: its middle (50) is the automatic level, each 12.5 twice or half.
const DOTS_KEY = 'atlas3d.detectDots2';
const dotStyle = { size: 2, rel: 50 };              // rel: 0..100, 50 = automatic
try { Object.assign(dotStyle, JSON.parse(localStorage.getItem(DOTS_KEY) || '{}')); } catch (e) {}
const PROJ_BIN = 50, PROJ_TOP = 0.05;               // um; the share of cells counted as "the densest"
let proj = null;                                    // {d: [seen along x, along y, along z] cells/um^2, c: [x, y, z]}
const _dir = new THREE.Vector3(), _size = new THREE.Vector2();
function autoOpacity(renderer, _scene, camera, _geometry, material) {
  if (!proj) { material.opacity = 0.1; return; }
  camera.getWorldDirection(_dir);
  const w = [_dir.x * _dir.x, _dir.y * _dir.y, _dir.z * _dir.z];
  const dens = w[0] * proj.d[0] + w[1] * proj.d[1] + w[2] * proj.d[2];          // (cells per um^2, as seen)
  renderer.getSize(_size);
  const dist = Math.max(1, Math.hypot(camera.position.x - proj.c[0], camera.position.y - proj.c[1], camera.position.z - proj.c[2]));
  const umPerPx = 2 * dist * Math.tan(camera.fov * Math.PI / 360) / Math.max(1, _size.y);
  const area = (dotStyle.size * umPerPx) ** 2;                                   // (um^2 a dot covers)
  const auto = dens > 0 ? 1 / (dens * area) : 1;
  material.opacity = Math.min(1, Math.max(0.0005, auto * 2 ** ((dotStyle.rel - 50) / 12.5)));
}
// the shown clouds' cells projected along each axis onto PROJ_BIN um squares; the density PROJ_TOP of the cells are at or above
function measureProjection() {
  const arrays = [];
  for (const [mid, p] of markerPoints) if (p.visible && !isHidden(mid)) arrays.push(p.geometry.attributes.position?.array);
  for (const s of loaded) if (s.points.visible) arrays.push(s.points.geometry.attributes.position?.array);
  let n = 0, c = [0, 0, 0];
  for (const a of arrays) if (a) for (let i = 0; i < a.length; i += 3) { c[0] += a[i]; c[1] += a[i + 1]; c[2] += a[i + 2]; n++; }
  if (!n) { proj = null; return; }
  c = c.map(v => v / n);
  const d = [0, 1, 2].map(axis => {
    const [b, e] = [[1, 2], [0, 2], [0, 1]][axis], bins = new Map();
    for (const a of arrays) if (a) for (let i = 0; i < a.length; i += 3) {
      const k = Math.floor(a[i + b] / PROJ_BIN) * 100003 + Math.floor(a[i + e] / PROJ_BIN);
      bins.set(k, (bins.get(k) || 0) + 1);
    }
    const counts = [...bins.values()].sort((x, y) => y - x);
    let acc = 0;
    for (const k of counts) { acc += k; if (acc >= PROJ_TOP * n) return k / (PROJ_BIN * PROJ_BIN); }
    return counts[counts.length - 1] / (PROJ_BIN * PROJ_BIN);
  });
  proj = { d, c };
}
const dotMaterial = (color, cloud) => new THREE.PointsMaterial({
  size: cloud ? dotStyle.size : 3, sizeAttenuation: false, color, transparent: true, depthTest: false, depthWrite: false,
  opacity: cloud ? 0.1 : 1, blending: cloud ? THREE.AdditiveBlending : THREE.NormalBlending });
function dots(color, cloud = true) {
  const p = new THREE.Points(new THREE.BufferGeometry(), dotMaterial(color, cloud)); p.frustumCulled = false; p.renderOrder = 20;
  if (cloud) p.onBeforeRender = autoOpacity;
  return p;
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
    p.material.size = dotStyle.size;
  }
  $('dDotSizeN').textContent = `${dotStyle.size} px`;
  draw();
}
$('dDotAuto').addEventListener('click', () => {
  dotStyle.rel = 50; $('dDotBright').value = 50; applyDotStyle();
  try { localStorage.setItem(DOTS_KEY, JSON.stringify(dotStyle)); } catch (e) {}
});
for (const [id, key] of [['dDotSize', 'size'], ['dDotBright', 'rel']]) {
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
// a section's cells in the atlas: where its picture is now (its matrix takes s, t there), so that they stay on it whatever
// moved it since they were found; without a picture, where the Section Assembler said
function placesOf(id, c) {
  const s = sections.get(String(id));
  if (!s) return c.atlas;
  const m = s.mesh.matrix.elements;                   // (by columns)
  return c.st.map(([a, b]) => [m[0] * a + m[4] * b + m[12], m[1] * a + m[5] * b + m[13], m[2] * a + m[6] * b + m[14]]);
}
const placedCells = cells => [...cells].map(([id, c]) => placesOf(id, c));
function rebuildPoints() {                            // (and showPoints: each marker shown or hidden)
  for (const m of markerList()) setPositions(pointsOf(m.id), placedCells(keptOf(m.id)));
  setPositions(pvPoints, placedCells(pvCells));
  showPoints();
}
// sections moved (main.js, 'matrices'): their cells' dots go with them, a few times a second while they are dragged; how
// densely the dots lie (their brightness) is measured again once it is over
const FOLLOW_MS = 120, FOLLOW_SETTLE_MS = 500;
const toFollow = new Set();
let followTimer = 0, followSettle = 0;
export function cellsFollow(ids) {
  for (const id of ids) toFollow.add(String(id));
  if (!followTimer) followTimer = setTimeout(() => {
    followTimer = 0;
    const has = cells => [...toFollow].some(id => cells.get(id)?.st.length);
    let any = false;
    for (const m of markerList()) if (has(keptOf(m.id))) { setPositions(pointsOf(m.id), placedCells(keptOf(m.id))); any = true; }
    if (has(pvCells)) { setPositions(pvPoints, placedCells(pvCells)); any = true; }
    toFollow.clear();
    if (!any) return;
    draw();
    clearTimeout(followSettle);
    followSettle = setTimeout(() => { measureProjection(); draw(); }, FOLLOW_SETTLE_MS);
  }, FOLLOW_MS);
}
const loaded = [];                    // {name, marker, points, swatch}
const PALETTE = [0xff6b6b, 0x4dabf7, 0xffa94d, 0xda77f2, 0x69db7c, 0xf783ac, 0x66d9e8, 0xffd43b];
function showPoints() {
  const on = $('d3d').checked;
  pvPoints.visible = on;
  for (const [mid, p] of markerPoints) p.visible = on && !isHidden(mid);
  for (const s of loaded) s.points.visible = on && s.show && !s.pending;
  measureProjection(); measureCellSize();
  draw();
}
$('d3d').addEventListener('change', showPoints);
$('dLoad').addEventListener('click', () => $('dLoadFile').click());
$('dLoadFile').addEventListener('change', async () => {
  for (const file of $('dLoadFile').files) {
    try {
      const data = await file.arrayBuffer();
      const sha256 = [...new Uint8Array(await crypto.subtle.digest('SHA-256', data))].map(b => b.toString(16).padStart(2, '0')).join('');
      await addCsv(file.name, new TextDecoder().decode(data), { sha256 });      // (by it its detection settings are found)
    }
    catch (e) { alert(`${file.name}: ${e.message}`); }
  }
  $('dLoadFile').value = '';
});
// opts.folder: the transforms folder's own cells (placed now, replacing every marker if opts.replaceAll; no questions)
function addCsv(name, text, opts = {}) {
  // NeuroInfo's _points.csv: two header rows; 'Atlas' in the first names the atlas x, y, z columns, the second row's first
  // 'x' is the Experiment (image) x, y, z, then 'strength' and a 'channel ...' column each; the marker is column 0 (the
  // numbers come before the region names, so splitting at commas is safe up to them)
  const lines = text.split(/\r?\n/);
  const head = lines[0].split(','), h2 = (lines[1] || '').split(',');
  const ax = head.indexOf('Atlas'), ex = h2.indexOf('x'), si = h2.indexOf('strength');
  if (ax < 0) throw new Error('not a NeuroInfo points file (no "Atlas" columns)');
  const chs = []; for (let k = 0; k < ax; k++) if (/^channel /.test(h2[k] || '')) chs.push(k);
  const groups = new Map();              // marker -> {atlas: [[x, y, z]], img: [[x, y, z]], strength: [], ch: [[...]]}
  for (let i = 2; i < lines.length; i++) {
    const f = lines[i].split(',');
    if (f.length <= ax + 2) continue;
    const p = [+f[ax], +f[ax + 1], +f[ax + 2]];
    if (!p.every(Number.isFinite)) continue;
    if (!groups.has(f[0])) groups.set(f[0], { atlas: [], img: [], strength: [], ch: [] });
    const g = groups.get(f[0]);
    g.atlas.push(p);
    if (ex >= 0) {
      g.img.push([+f[ex], +f[ex + 1], +f[ex + 2]]);
      if (si >= 0) g.strength.push(+f[si] || 0);
      if (chs.length) g.ch.push(chs.map(k => +f[k] || 0));
    }
  }
  if (!groups.size) throw new Error('no cells in it');
  const added = [];
  // (cells that will become markers, with a detection session: not drawn meanwhile, as a set of their own in its colour
  // and as circles, only for the markers to replace them a few seconds later; those on no section are shown after)
  const pending = ex >= 0 && !!dstate && !!dstate.available;
  if (pending) $('dKeptStatus').textContent = `Adding the cells from ${name}…`;
  for (const [marker, g] of groups) {
    const color = PALETTE[loaded.length % PALETTE.length];
    const points = dots(color);
    setPositions(points, [g.atlas]); scene.add(points);
    const set = { name, marker, points, show: true, color, css: '#' + color.toString(16).padStart(6, '0'),
                  count: g.atlas.length, bySection: null, g, pending };
    loaded.push(set); added.push(set);
  }
  listLoaded(); showPoints();
  if (opts.folder) return ex >= 0 ? placeOnSections(name, added, opts) : post({ op: 'folder_cells_skip' }).then(show);
  // then each cell on its section (after the 3D dots are drawn: the placement waits a frame, so they show first)
  if (ex >= 0) setTimeout(() => placeOnSections(name, added, opts).catch(e => alert(`${name}: ${e.message}`)), 50);
}
// Each loaded cell on the section whose z is nearest its Experiment z (within half the sections' smallest spacing; else
// it is on none: another JPX's), at s = x / (px W), t = -y / (px H) (as points_csv writes them). With a detection session
// the placed cells become markers (one per marker name: kept cells like any others, their colour, symbol and name
// editable in D, and exported); those on no section stay here as a set shown in 3D only. Without one, the set is drawn.
async function placeOnSections(name, sets, opts = {}) {
  try { return await cellsBusy(() => placeOnSectionsNow(name, sets, opts)); }
  finally {                                       // (whatever is left of the sets is shown now: on no section, or not made markers)
    if (sets.some(s => s.pending)) {
      for (const s of sets) s.pending = false;
      listLoaded(); showPoints(); drawCut();
    }
  }
}
async function placeOnSectionsNow(name, sets, opts = {}) {
  const zmap = dstate && dstate.section_z, f = dstate && dstate.frame;
  if (!zmap || !f) return;
  const zs = Object.entries(zmap).map(([id, z]) => [z, id]).sort((a, b) => a[0] - b[0]);
  if (!zs.length) return;
  let tol = Infinity;
  for (let i = 1; i < zs.length; i++) { const g = zs[i][0] - zs[i - 1][0]; if (g > 0) tol = Math.min(tol, g / 2); }
  if (!Number.isFinite(tol)) tol = 1;
  // A file written before the distance between sections was changed (Steps 4-5) has the old distance in its z: its
  // sections are told apart by the file's own step (the smallest gap between its z values; missing sections only make
  // gaps larger), rescaled to the stack's about z0, so each cell still goes to its own section
  const z0 = +dstate.z0 || 0, sp = Math.abs(+dstate.z_spacing || 0);
  let fileSp = Infinity;
  { const all = [...new Set(sets.flatMap(s => s.g.img.map(p => p[2])))].sort((a, b) => a - b);
    for (let i = 1; i < all.length; i++) { const g = all[i] - all[i - 1]; if (g > 1e-6) fileSp = Math.min(fileSp, g); } }
  // (but not if every z is a section's as it is: cells on sections 3 and 5 only have a step of two sections, not another distance)
  const fits = sets.every(s => s.g.img.every(p => { const k = (p[2] - z0) / sp; return Math.abs(k - Math.round(k)) * sp <= Math.max(0.6, sp * 0.005); }));
  const zk = (sp > 0 && !fits && Number.isFinite(fileSp) && Math.abs(fileSp / sp - 1) > 0.005) ? sp / fileSp : 1;
  const sx = 1 / (f.pixel_um * f.w), sy = 1 / (f.pixel_um * f.h);
  const r2 = v => Math.round(v * 100) / 100;
  let placed = 0, none = 0;
  for (const set of sets) {
    const by = {}, secs = {}, off = [], g = set.g;
    g.img.forEach(([x, y, z], i) => {
      z = z0 + (z - z0) * zk;
      let lo = 0, hi = zs.length - 1;                 // (the nearest z: binary search)
      while (hi - lo > 1) { const m = (lo + hi) >> 1; if (zs[m][0] <= z) lo = m; else hi = m; }
      const j = Math.abs(zs[lo][0] - z) <= Math.abs(zs[hi][0] - z) ? lo : hi;
      if (!(Math.abs(zs[j][0] - z) <= tol)) { none++; off.push(g.atlas[i]); return; }
      const id = zs[j][1];
      (by[id] ||= []).push([x * sx, -y * sy, 0]);
      const c = secs[id] ||= { x: [], y: [], strength: [], channels: g.ch.length ? [] : null };
      c.x.push(r2(x)); c.y.push(r2(y)); c.strength.push(g.strength[i] || 0);
      if (c.channels) c.channels.push(g.ch[i]);
      placed++;
    });
    Object.assign(set, { bySection: by, secs, off });
  }
  if (!dstate.available || !placed) {                 // (no markers to make: the set is drawn, in 2D too)
    for (const set of sets) set.g = set.secs = null;
    if (opts.folder && dstate.available) show(await post({ op: 'folder_cells_skip' }));
    drawCut();
    if (none) alert(`${name}: ${fmtN(none)} of ${fmtN(placed + none)} cells are on no section of this JPX ` +
                    '(their z matches none): they show in 3D only.');
    return;
  }
  // the placed cells as markers: a marker of the same name with cells already is replaced, or kept beside (asked)
  const stem = name.replace(/\.csv$/i, '').replace(/_points$/i, '');
  const groups = [];
  for (const set of sets) {
    if (!Object.keys(set.secs).length) continue;
    const mname = set.marker || stem, k = Object.values(set.secs).reduce((n, c) => n + c.x.length, 0);
    const there = markerList().find(m => m.name === mname.trim().replace(/\s+/g, ' ') && m.cells);
    const replace = !opts.folder && !!there && confirm(`${there.name} has ${fmtN(there.cells)} kept cells already. Replace them with the ` +
      `${fmtN(k)} from ${name}?\n\nCancel: add the file\u2019s as a new marker beside it.`);
    groups.push({ name: mname, replace, sections: set.secs });
  }
  $('dKeptStatus').textContent = `Adding ${fmtN(placed)} cells from ${name} as markers…`;
  const st = await post({ op: 'import', file: name, groups, replace_all: !!opts.replaceAll, folder: !!opts.folder, off: none,
                          sha256: opts.sha256 });
  if (!st || st.error) {                              // (kept as a drawn set, as without a session)
    for (const set of sets) set.g = set.secs = null;
    drawCut();
    alert(`${name}: ${st ? st.error : 'the Section Assembler did not answer'} Its cells are shown, but not as markers.`);
    if (st) show(st);
    return;
  }
  shownActive = null;                                 // (C shows the selected marker's settings again: they can be the file's now)
  show(st);
  const got = st.markers.filter(m => m.imported === name && m.file_params).map(m => m.name);
  $('dMarkStatus').textContent = got.length ? `The detection settings of ${got.join(', ')} came with the file: C has them.` : '';
  if (opts.replaceAll) {                              // (every marker went: so do the sets loaded before, and the selection)
    forgetCellSelection();
    for (const s of loaded.filter(s => !sets.includes(s))) {
      scene.remove(s.points); s.points.geometry.dispose(); s.points.material.dispose(); loaded.splice(loaded.indexOf(s), 1);
    }
  }
  await reloadRunCells();
  if (opts.folder) $('dKeptStatus').textContent = `Loaded ${fmtN(placed)} cells that came with these transforms (${name}).`;
  // the set keeps only the cells on no section (3D only); none: it goes
  for (const set of sets) {
    const i = loaded.indexOf(set);
    if (!set.off.length) {
      scene.remove(set.points); set.points.geometry.dispose(); set.points.material.dispose();
      if (i >= 0) loaded.splice(i, 1);
    } else {
      setPositions(set.points, [set.off]); set.count = set.off.length;
      set.marker = `${set.marker || stem} (on no section)`;
    }
    set.bySection = set.g = set.secs = set.off = null;
  }
  listLoaded(); showPoints(); drawCut();
  if (none) alert(`${name}: ${fmtN(none)} of ${fmtN(placed + none)} cells are on no section of this JPX (their z matches ` +
                  'none): they show in 3D only, under "Loaded", and are not exported.');
}
function listLoaded() {
  const box = $('dLoaded'); box.innerHTML = '';
  loaded.forEach(s => {
    if (s.pending) return;                         // (becoming markers: not shown till then)
    const row = document.createElement('div'); row.className = 'set';
    row.innerHTML = `<input type="checkbox"${s.show ? ' checked' : ''}><span class="swatch" style="background:#${s.color.toString(16).padStart(6, '0')}"></span>` +
      `<span class="name" title="${s.name}: ${s.marker}">${s.marker || '(no marker)'} · ${fmtN(s.count)} <span class="dim">${s.name}</span></span><button title="Remove">✕</button>`;
    row.querySelector('input').addEventListener('change', e => { s.show = e.target.checked; showPoints(); drawCut(); });
    row.querySelector('button').addEventListener('click', () => {
      scene.remove(s.points); s.points.geometry.dispose(); s.points.material.dispose(); loaded.splice(loaded.indexOf(s), 1); listLoaded(); draw(); drawCut();
    });
    box.appendChild(row);
  });
}

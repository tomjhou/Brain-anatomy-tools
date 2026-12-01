// "Level the sections" (section_symmetry, through atlas_view3d's /level routes): the Section Assembler estimates, in the
// background, how much to turn each section and move it left-right so that it is mirror-symmetric about the atlas's midline;
// this shows the estimate along the stack (#levelChart, over the bottom of the 3D view), previews it in the 2D view (Preview,
// on by default: the picture drawn where Apply would put it) and applies it (POST /edit {"op": "level"}: one Undo step).
// Progress and the result come as {"kind": "level"} events (main.js passes them here).
import { $, state } from './state.js';
import { select, sliderSteps } from './scene3d.js';
import { sendOp, askState, forgetRedo } from './edit.js';
import { aligned, drawCut } from './view2d.js';

let result = null, hover = -1, shownSel = null, byId = new Map();

// ---- the preview: the 2D view shows each picture as Apply would place it (view2d.js asks previewTransform) ---------------
// (only the picture moves: the atlas cut and the region names stay with the sections as they really are, so the picture is
// seen moving against the still atlas, which is what Apply would do)
const previewOn = () => $('lvPreview').checked;
export function previewTransform(id) {          // 2D affine [a, b, c, d, e, f] in the frame (u, v), or null
  if (!result || loading || !previewOn() || !aligned()) return null;
  const r = byId.get(String(id));
  if (!r || isAnchorNow(r) || (!r.deg && !r.du && !r.dv)) return null;
  const t = r.deg * Math.PI / 180, c = Math.cos(t), s = Math.sin(t), [pu, pv] = r.pivot;
  // x' = R (x - p) + p + (du, dv), R turning u toward v (as atlas_edit's in-frame turn)
  return [c, s, -s, c, pu - c * pu + s * pv + r.du, pv - s * pu - c * pv + (r.dv || 0)];
}

// ---- fine-tuning the estimate by hand: while the preview shows a section, dragging it in the 2D view (edit.js) changes
// that section's correction, not the section, so the estimate stays; Apply applies it as adjusted. Undo takes back the
// last adjustment first (these are not edits of the sections yet). The server keeps the adjusted rows (op level_tweak).
let tweakUndo = [];
export function levelRowToEdit(id) {            // the estimate's row for section id, if a drag there adjusts it
  if (!result || loading || !previewOn() || !aligned()) return null;
  const r = byId.get(String(id));
  return r && !isAnchorNow(r) ? r : null;
}
export function levelPivot(r) { return [r.pivot[0] + r.du, r.pivot[1] + (r.dv || 0)]; }   // (where the preview's centre is)
let tweakStart = null;                          // (a drag's starting values: one Undo step, kept once it changes something)
// (an Undo step: the rows' values before it, {rows: [rowValues...], after: the sections' undo count then})
const rowValues = r => ({ id: String(r.id), deg: r.deg, du: r.du, dv: r.dv || 0, tweaked: !!r.tweaked });
export function beginLevelTweak(r) { tweakStart = { rows: [rowValues(r)], after: undoCount }; }
export const levelTweaked = () => !!result && tweakUndo.length > 0;
export function tweakLevel(r, ddeg, ddu, ddv) {
  if (tweakStart) { tweakUndo.push(tweakStart); tweakStart = null; $('undoBtn').disabled = false; tweakRedo = []; forgetRedo(); }
  // (a turn about the shown centre keeps the shift as it is: R'(x - p) + p + d with the shown centre p + d fixed)
  r.deg += ddeg; r.du += ddu; r.dv = (r.dv || 0) + ddv; r.tweaked = true;
  sendTweak(r); drawCut(); drawCharts(); updateApply();
  $('lvStatus').textContent = `Section ${r.n}: turn ${r.deg >= 0 ? '+' : ''}${r.deg.toFixed(2)}°, move ${r.du.toFixed(0)}, ${r.dv.toFixed(0)} µm ` +
    '(adjusted by hand; Undo takes it back, Apply applies it).';
  $('lvStatus').className = 'astatus';
}
export function undoLevelTweak() {              // true: the last adjustment was taken back (else Undo is the sections')
  if (!result || !tweakUndo.length) return false;
  if (tweakUndo[tweakUndo.length - 1].after < undoCount) return false;   // (a section edit made after it: that is undone first)
  const u = tweakUndo.pop(), rows = u.rows.map(v => [v, byId.get(v.id)]).filter(([, r]) => r);
  if (!rows.length) return false;
  tweakRedo.push({ rows: rows.map(([, r]) => rowValues(r)), after: u.after });     // (Redo puts these back)
  for (const [v, r] of rows) Object.assign(r, { deg: v.deg, du: v.du, dv: v.dv, tweaked: v.tweaked });
  sendTweaks(rows.map(([, r]) => r)); drawCut(); drawCharts(); updateApply();
  $('lvStatus').textContent = rows.length === 1 ? `Section ${rows[0][1].n}: adjustment taken back.`
                                                : `${rows.length} sections: interpolation taken back.`;
  $('lvStatus').className = 'astatus';
  if (!tweakUndo.length) askState();            // (the Undo button: whether the sections have edits to undo)
  return true;
}
// Redo of an adjustment Undo took back (edit.js calls it in turn with the sections' own Redo)
let tweakRedo = [];
export function redoLevelTweak() {
  if (!result || !tweakRedo.length) return false;
  const u = tweakRedo.pop(), rows = u.rows.map(v => [v, byId.get(v.id)]).filter(([, r]) => r);
  if (!rows.length) return false;
  tweakUndo.push({ rows: rows.map(([, r]) => rowValues(r)), after: u.after }); $('undoBtn').disabled = false;
  for (const [v, r] of rows) Object.assign(r, { deg: v.deg, du: v.du, dv: v.dv, tweaked: v.tweaked });
  sendTweaks(rows.map(([, r]) => r)); drawCut(); drawCharts(); updateApply();
  $('lvStatus').textContent = rows.length === 1 ? `Section ${rows[0][1].n}: adjustment put back.` : `${rows.length} sections: put back.`;
  $('lvStatus').className = 'astatus';
  return true;
}
let tweakBusy = false;
const tweakWaiting = new Map();                 // (one request at a time, with every row waiting: a row's newest values win)
const sendTweak = r => sendTweaks([r]);
function sendTweaks(rows) {
  for (const r of rows || [])
    tweakWaiting.set(String(r.id), { id: String(r.id), deg: r.deg, du: r.du, dv: r.dv || 0, tweaked: !!r.tweaked });
  if (tweakBusy || !tweakWaiting.size) return;
  const op = { op: 'level_tweak', rows: [...tweakWaiting.values()] };
  tweakWaiting.clear(); tweakBusy = true;
  fetch('edit', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(op) })
    .then(r => r.json())
    .then(j => { const taken = +j.ok || 0; if (j.error || taken < op.rows.length) tweaksLost(op.rows.length - taken); })
    .catch(() => tweaksLost(op.rows.length))
    .finally(() => { tweakBusy = false; sendTweaks(null); });
}
// Adjustments the Section Assembler did not take (an older program than this page, or no estimate there): Apply would
// leave them out while the preview shows them, so it is blocked, and said loudly, until the chart is the server's again
// (a new estimate, or the stack opened again).
let tweakLost = 0, lostTold = false;
function tweaksLost(n) {
  tweakLost += Math.max(n, 1);
  $('lvStatus').textContent = `${tweakLost} hand adjustment${tweakLost > 1 ? 's' : ''} did not reach the Section Assembler, so Apply ` +
    'would leave them out: Apply is blocked. Close the Section Assembler and open the stack again (it may be older than this page).';
  $('lvStatus').className = 'astatus bad';
  $('lcSelInfo').textContent = 'Adjustments not received: Apply blocked'; $('lcSelInfo').style.color = '#ff6b6b';
  updateApply();
  if (!lostTold) {
    lostTold = true;
    alert('Your leveling adjustments are not reaching the Section Assembler, so Apply would not apply them.\n\n' +
          'Apply is blocked. Close the Section Assembler and open the stack again.');
  }
}
const drainTweaks = async () => { while (tweakBusy || tweakWaiting.size) await new Promise(q => setTimeout(q, 30)); };
function setPreview(on) {
  $('lvPreview').checked = $('lcPreview').checked = on;
  drawCut();
}
$('lvPreview').addEventListener('change', () => setPreview($('lvPreview').checked));
$('lcPreview').addEventListener('change', () => setPreview($('lcPreview').checked));
// (edits made since the estimate do not void it: the preview, and Apply, put each correction on top of the section as it
// is now. Only Apply, a new estimate or other transforms end it; Undo of the Apply brings it back.)
let undoCount = 0;                              // (the sections' undo steps, from atlas_edit: orders Undo with the adjustments)
window.addEventListener('editstate', e => {
  if (!e.detail) return;
  anchorsNow = e.detail.anchors || [];
  if (typeof e.detail.undo_count === 'number') undoCount = e.detail.undo_count;
  if (result) { drawCut(); drawCharts(); updateApply(); }   // (an anchor made or cleared since: shown as Apply will treat it)
  if (blankAfterApply) { blankAfterApply = false; blankIfNone(); }
});
const isAnchorNow = r => anchorsNow.includes(r.n);    // (as they are now: an anchor cleared since can be levelled)

async function post(path, body = {}) {
  try { return await (await fetch(path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) })).json(); }
  catch (e) { return { error: 'Not connected: ' + e.message }; }
}
let anchorsNow = [];                            // (the anchors, from edit.js's newest state)
let keepTweaks = false;                         // (Estimate: sections levelled by hand stay as they are)
const ALL = ['deg', 'du', 'dv'], NAMES = { deg: 'turn', du: 'left-right', dv: 'up-down' };
let estParams = ALL;                            // (what the estimate under way is of)
async function estimate() {
  $('lvStatus').textContent = 'Starting…'; $('lvStatus').className = 'astatus';
  const r = await post('level/estimate', { keep: keepTweaks, params: estParams });
  if (r.error) { $('lvStatus').textContent = r.error; $('lvStatus').className = 'astatus bad'; }
}
// No estimate needed: opening B gives every section a correction of zero (the chart flat), so sections can be levelled by
// hand in the 2D view (Preview) and applied straight away, when the stack is close already.
let running = false, blankAfterApply = false;
function blankIfNone() {
  if (!result && !running && !loading && $('levelBox').open && state.editOK !== false) post('level/blank');
}
// (drawCut: with B open, the 2D view shows a cross hair instead of the atlas: view2d.js)
$('levelBox').addEventListener('toggle', () => { drawCut(); if ($('levelBox').open) { blankIfNone(); if (result) { $('levelChart').hidden = false; drawCharts(); } } });
// Estimate all three (B's button), or one (each chart's own): the others stay as they are in the chart.
// With anchors chosen already (C comes after B), leveling holds them still: ask first whether to clear them instead.
$('lvEstimate').addEventListener('click', () => startEstimate(ALL));
for (const b of document.querySelectorAll('#levelChart [data-est]')) b.addEventListener('click', () => startEstimate([b.dataset.est]));
function startEstimate(params) {
  estParams = params;
  const what = params.length === 3 ? 'every correction' : NAMES[params[0]];
  const byHand = (result || []).filter(r => r.tweaked).length;
  keepTweaks = false;
  if (byHand) {
    keepTweaks = confirm(`You have levelled ${byHand} section${byHand > 1 ? 's' : ''} by hand.\n\nOK: keep them as you set them, ` +
                         `and estimate ${what} of the others.\nCancel: estimate ${what} of every section (your hand levelling of it is replaced).`);
  }
  if (!anchorsNow.length) { estimate(); return; }
  $('levelAskText').textContent = `Sections ${anchorsNow.join(', ')} are anchors. Leveling holds anchors still, so they would ` +
    'keep their turn and place while every other section is levelled. Or clear them (nothing moves), level every section, ' +
    'and choose anchors again afterwards (C).';
  const dlg = $('levelAsk');
  dlg.returnValue = 'cancel';
  dlg.onclose = async () => {
    if (dlg.returnValue === 'keep') estimate();
    else if (dlg.returnValue === 'clear') {
      try {
        await fetch('edit', { method: 'POST', headers: { 'Content-Type': 'application/json' },
                              body: JSON.stringify({ op: 'clear_anchors', id: state.selected }) });
      } catch (e) {}
      askState();                                 // (the page shows them gone; the server has them gone already)
      estimate();
    }
  };
  dlg.showModal();
}
$('lvStop').addEventListener('click', () => post('level/cancel'));
$('lvShow').addEventListener('click', () => { $('levelChart').hidden = false; drawCharts(); });
$('lcClose').addEventListener('click', () => { $('levelChart').hidden = true; });
async function apply() {
  if (!result) return;
  $('lvApply').disabled = $('lcApply').disabled = true;
  await drainTweaks();                            // (every adjustment there first: else Apply would go without the last)
  if (tweakLost || !result) { updateApply(); return; }
  sendOp({ op: 'level', id: state.selected });
  result = null; showResult();
  blankAfterApply = true;                         // (B still open: a flat chart again, once the Apply is done: editstate)
  $('lvStatus').textContent = 'Applied (Undo takes it back, and brings the estimate back with your adjustments).';
  $('lvStatus').className = 'astatus changed';
}
$('lvApply').addEventListener('click', apply);
$('lcApply').addEventListener('click', apply);

export function onLevelEvent(msg) {
  running = !!msg.running;
  $('lvEstimate').disabled = running;
  for (const b of document.querySelectorAll('#levelChart [data-est]')) b.disabled = running;
  $('lvStop').hidden = !running;
  $('lvProg').hidden = !running;
  if (running) {
    $('lvProg').max = Math.max(msg.total || 1, 1); $('lvProg').value = msg.done || 0;
    const half = (msg.total || 0) / 2;
    const sym = estParams.includes('deg') || estParams.includes('du');
    $('lvStatus').textContent = (msg.done || 0) <= half
      ? (sym ? `Measuring each section's symmetry: ${msg.done || 0} of ${half}` : `Preparing the sections: ${msg.done || 0} of ${half}`)
      : `Comparing neighbours: ${msg.done - half} of ${half - 1}`;
    $('lvStatus').className = 'astatus';
    return;
  }
  if ('result' in msg) { result = msg.result; showResult(); if (result) $('levelChart').hidden = false; }
  if (msg.error) { $('lvStatus').textContent = (msg.error === 'stopped' ? 'Stopped.' : 'Could not estimate: ' + msg.error) +
                     (result ? ' (what there was before is kept)' : '');
                   $('lvStatus').className = msg.error === 'stopped' ? 'astatus' : 'astatus bad'; }
  if (!running && !result) blankIfNone();
}
export async function startLevel() {          // (an estimate made before the page was opened, or reloaded)
  try {
    const r = await (await fetch('level')).json();
    onLevelEvent(r);
    if (r.result && !$('levelBox').open) $('levelChart').hidden = true;      // (kept, but not put over the view unasked)
  } catch (e) {}
}

function updateApply() {                       // (nothing to apply while every correction is zero, e.g. not estimated nor levelled)
  $('lvApply').disabled = $('lcApply').disabled = tweakLost > 0 || !(result && result.some(r => !isAnchorNow(r) && (r.deg || r.du || r.dv)));
}
function showResult() {
  tweakUndo = []; tweakRedo = []; tweakStart = null; picked.clear(); showPicked();
  tweakLost = 0; $('lcSelInfo').style.color = '';        // (the chart is the server's again)
  const has = !!(result && result.length);
  byId = new Map((result || []).map(r => [String(r.id), r]));
  drawCut();
  updateApply();
  $('lvShow').hidden = !has;
  if (!has) { $('levelChart').hidden = true; return; }
  const flagged = result.filter(r => r.flag).length, measured = result.filter(r => r.own_deg !== null).length;
  const big = result.filter(r => Math.abs(r.deg) >= 1 || Math.abs(r.du) >= 50).length;
  const byHand = result.filter(r => r.tweaked).length;
  $('lvStatus').textContent = result.every(r => r.blank)
    ? 'Not estimated: every section as it is' + (byHand ? `, ${byHand} levelled by hand. ` : '. ') +
      'With Preview on, drag a section in the 2D view to move it, Shift-drag to turn it; then Apply. Or Estimate.'
    : `${result.length} sections: ${big} would turn 1° or more, or move 50 µm or more. ` +
      (flagged ? `${flagged} could not be measured well (torn, uneven, half a section): they follow their neighbours. ` : '') +
      (byHand ? `${byHand} levelled by hand.` : '');
  $('lvStatus').className = 'astatus';
  drawCharts();
}

// ---- the charts: one per correction, each section where the section slider below has it (the charts and the slider span
// the page's width and line up, so that with many sections each still has room) ----------------------------------------
const CHARTS = [['lcDeg', 'own_deg', 'deg', 1, '°'], ['lcDu', 'own_du', 'du', 100, 'µm'], ['lcDv', null, 'dv', 100, 'µm']];
const THUMB = 7;                                 // (half the slider's thumb: its centre's first and last places)
let xs = [];                                     // (each row's x in the charts, as drawn last: for the pointer)
function placeRows(canvas) {
  const cr = canvas.getBoundingClientRect(), sr = $('secSlider').getBoundingClientRect();
  let x0 = sr.left + THUMB - cr.left, x1 = sr.right - THUMB - cr.left;
  if (!(sr.width > 2 * THUMB) || x0 < 30) { x0 = 40; x1 = cr.width - 8; }       // (no slider to line up with)
  const steps = sliderSteps(), at = new Map(steps.map((id, i) => [String(id), i])), n = steps.length;
  return result.map((r, i) => {
    const k = at.get(String(r.id));
    const f = k !== undefined && n > 1 ? k / (n - 1) : result.length > 1 ? i / (result.length - 1) : 0.5;
    return x0 + f * (x1 - x0);
  });
}
function chartGeom(canvas) {
  const dpr = window.devicePixelRatio || 1, w = canvas.clientWidth, h = canvas.clientHeight;
  if (canvas.width !== Math.round(w * dpr) || canvas.height !== Math.round(h * dpr)) { canvas.width = Math.round(w * dpr); canvas.height = Math.round(h * dpr); }
  const ctx = canvas.getContext('2d'); ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  return { ctx, w, h, top: 4, bottom: 4 };
}
function drawChart(canvas, ownKey, solvedKey, minRange, unit) {
  const g = chartGeom(canvas), ctx = g.ctx, val = r => r[solvedKey] || 0;
  ctx.clearRect(0, 0, g.w, g.h);
  const left = xs[0], right = xs[xs.length - 1];
  let top = minRange;
  for (const r of result) { top = Math.max(top, Math.abs(val(r))); if (ownKey && r[ownKey] !== null) top = Math.max(top, Math.min(Math.abs(r[ownKey]), 4 * minRange)); }
  const yOf = v => g.top + (1 - (Math.max(-top, Math.min(top, v)) + top) / (2 * top)) * (g.h - g.top - g.bottom);
  const vline = (x, style, dash) => { ctx.strokeStyle = style; ctx.setLineDash(dash || []); ctx.beginPath(); ctx.moveTo(x, g.top); ctx.lineTo(x, g.h - g.bottom); ctx.stroke(); ctx.setLineDash([]); };
  ctx.font = '10px Segoe UI, sans-serif'; ctx.fillStyle = '#8b94a7'; ctx.textAlign = 'right'; ctx.textBaseline = 'middle';
  for (const v of [top, 0, -top]) { ctx.fillText((v > 0 ? '+' : '') + v.toFixed(unit === '°' ? 1 : 0), left - 8, yOf(v)); }
  ctx.strokeStyle = '#3c4458'; ctx.lineWidth = 1;
  ctx.beginPath(); ctx.moveTo(left, yOf(0)); ctx.lineTo(right, yOf(0)); ctx.stroke();
  const sel = result.findIndex(r => String(r.id) === String(state.selected));         // (the selected section)
  if (sel >= 0) vline(xs[sel], '#5b9bff');
  result.forEach((r, i) => { if (isAnchorNow(r)) vline(xs[i], '#ffd16688', [3, 3]); });   // (anchors: held still)
  if (ownKey) result.forEach((r, i) => {                                             // own estimates
    if (r[ownKey] === null) return;
    const x = xs[i], y = yOf(r[ownKey]);
    ctx.fillStyle = `rgba(160, 200, 255, ${0.2 + 0.8 * r.conf})`;
    ctx.beginPath(); ctx.arc(x, y, 2.2, 0, 2 * Math.PI); ctx.fill();
    if (r.flag) { ctx.strokeStyle = '#ff6b6b'; ctx.beginPath(); ctx.arc(x, y, 4, 0, 2 * Math.PI); ctx.stroke(); }
  });
  ctx.strokeStyle = '#ffd166'; ctx.lineWidth = 1.5; ctx.beginPath();                 // what Apply does
  result.forEach((r, i) => { const y = yOf(val(r)); if (i) ctx.lineTo(xs[i], y); else ctx.moveTo(xs[i], y); });
  ctx.stroke(); ctx.lineWidth = 1;
  ctx.fillStyle = '#7ee08a';                                                          // (adjusted by hand)
  result.forEach((r, i) => { if (r.tweaked) { ctx.beginPath(); ctx.arc(xs[i], yOf(val(r)), 2.6, 0, 2 * Math.PI); ctx.fill(); } });
  ctx.strokeStyle = '#ffffff'; ctx.lineWidth = 2;                                     // (selected: Shift-click)
  result.forEach((r, i) => { if (picked.has(String(r.id))) { ctx.beginPath(); ctx.arc(xs[i], yOf(val(r)), 5, 0, 2 * Math.PI); ctx.stroke(); } });
  ctx.lineWidth = 1;
  if (hover >= 0) vline(xs[hover], '#dde3ee55');
}
function drawCharts() {
  if (!result || !result.length || $('levelChart').hidden) return;
  xs = placeRows($('lcDeg'));
  for (const [id, own, solved, range, unit] of CHARTS) drawChart($(id), own, solved, range, unit);
  shownSel = state.selected;
}
function indexAt(e) {                            // (the row nearest the pointer, as drawn)
  const x = e.clientX - e.currentTarget.getBoundingClientRect().left;
  let best = 0;
  for (let i = 1; i < xs.length; i++) if (Math.abs(xs[i] - x) < Math.abs(xs[best] - x)) best = i;
  return best;
}
for (const [id] of CHARTS) {
  const c = $(id);
  c.addEventListener('mousemove', e => {
    if (!result || !xs.length) return;
    hover = indexAt(e);
    const r = result[hover], own = r.own_deg === null ? 'not measured' : `own ${r.own_deg >= 0 ? '+' : ''}${r.own_deg.toFixed(2)}°, ${r.own_du >= 0 ? '+' : ''}${r.own_du.toFixed(0)} µm`;
    $('lcInfo').textContent = `Section ${r.n}: ${isAnchorNow(r) ? 'anchor, left as it is' : `turn ${r.deg >= 0 ? '+' : ''}${r.deg.toFixed(2)}°, move ${r.du >= 0 ? '+' : ''}${r.du.toFixed(0)} µm` +
      (r.dv ? `, ${r.dv >= 0 ? '+' : ''}${r.dv.toFixed(0)} µm up-down` : '') + (r.tweaked ? ', adjusted by hand' : '')}` +
      `  (${own}; sure ${(r.conf * 100).toFixed(0)}%${r.flag ? '; not followed' : ''})`;
    drawCharts();
  });
  c.addEventListener('mouseleave', () => { hover = -1; $('lcInfo').textContent = ''; drawCharts(); });
  c.addEventListener('mousedown', e => { if (e.shiftKey) e.preventDefault(); });      // (no text selected by Shift-click)
  c.addEventListener('click', e => {
    if (!result || !xs.length) return;
    const r = result[indexAt(e)];
    if (e.shiftKey) { const k = String(r.id); if (picked.has(k)) picked.delete(k); else picked.add(k); showPicked(); drawCharts(); }
    else select(String(r.id), true);
  });
}
window.addEventListener('resize', drawCharts);
setInterval(() => { if (result && !$('levelChart').hidden && state.selected !== shownSel) drawCharts(); }, 250);

// ---- selecting points (Shift-click) and interpolating between them ----------------------------------------------------
let picked = new Set();                          // (the selected rows' ids)
function showPicked() {
  const n = picked.size;
  $('lcSelInfo').textContent = n ? `${n} selected` : '';
  $('lcInterp').disabled = n < 2;
  for (const b of document.querySelectorAll('#levelChart [data-interp]')) b.disabled = n < 2;
  $('lcClearSel').disabled = !n;
}
$('lcClearSel').addEventListener('click', () => { picked.clear(); showPicked(); drawCharts(); });
// A smooth curve through the selected sections' values, without overshoot (monotone cubic, Fritsch-Carlson): each section
// between the first and last selected one takes the curve's turn, left-right and up-down. Anchors are left as they are.
function pchip(x, y) {
  const n = x.length, h = [], d = [], m = new Array(n).fill(0);
  for (let k = 0; k < n - 1; k++) { h.push(x[k + 1] - x[k]); d.push((y[k + 1] - y[k]) / h[k]); }
  if (n === 2) { m[0] = m[1] = d[0]; }
  else {
    m[0] = d[0]; m[n - 1] = d[n - 2];
    for (let k = 1; k < n - 1; k++) {
      if (d[k - 1] * d[k] <= 0) continue;
      const w1 = 2 * h[k] + h[k - 1], w2 = h[k] + 2 * h[k - 1];
      m[k] = (w1 + w2) / (w1 / d[k - 1] + w2 / d[k]);
    }
  }
  return t => {
    let k = 0;
    while (k < n - 2 && t > x[k + 1]) k++;
    const s = (t - x[k]) / h[k], s2 = s * s, s3 = s2 * s;
    return (2 * s3 - 3 * s2 + 1) * y[k] + (s3 - 2 * s2 + s) * h[k] * m[k] + (-2 * s3 + 3 * s2) * y[k + 1] + (s3 - s2) * h[k] * m[k + 1];
  };
}
// (the header's Interpolate all: every correction; each chart's own: that one alone, the others left as they are)
$('lcInterp').addEventListener('click', () => interpolate(ALL));
for (const b of document.querySelectorAll('#levelChart [data-interp]')) b.addEventListener('click', () => interpolate([b.dataset.interp]));
function interpolate(keys) {
  if (!result || picked.size < 2) return;
  const steps = sliderSteps(), at = new Map(steps.map((id, i) => [String(id), i]));
  const pos = (r, i) => at.has(String(r.id)) ? at.get(String(r.id)) : i;         // (along the stack, as the slider has it)
  const knots = result.map((r, i) => [pos(r, i), r]).filter(([, r]) => picked.has(String(r.id))).sort((a, b) => a[0] - b[0]);
  const x = knots.map(k => k[0]);
  const curves = Object.fromEntries(keys.map(key => [key, pchip(x, knots.map(([, r]) => r[key] || 0))]));
  const lo = x[0], hi = x[x.length - 1], changed = [];
  result.forEach((r, i) => {
    const t = pos(r, i);
    if (t <= lo || t >= hi || picked.has(String(r.id)) || isAnchorNow(r)) return;
    changed.push(rowValues(r));
    for (const key of keys) r[key] = curves[key](t);
    r.tweaked = true;
  });
  if (!changed.length) return;
  tweakUndo.push({ rows: changed, after: undoCount }); $('undoBtn').disabled = false; tweakRedo = []; forgetRedo();
  sendTweaks(changed.map(u => byId.get(u.id)));
  drawCut(); drawCharts(); updateApply();
  $('lvStatus').textContent = `${changed.length} sections between ${knots[0][1].n} and ${knots[knots.length - 1][1].n}: ` +
    `${keys.length === 3 ? 'every correction' : NAMES[keys[0]]} follows a smooth curve through the selected ones ` +
    '(Undo takes it back, Apply applies it).';
  $('lvStatus').className = 'astatus';
}

// ---- while the sections are loading, B and its chart are greyed out (the estimate and the preview need them all) -----
let loading = true;
window.addEventListener('sectionsloading', e => {
  loading = !!e.detail;
  $('levelBox').classList.toggle('busy', loading);
  $('levelChart').classList.toggle('busy', loading);
  $('lvLoading').hidden = !loading;
  drawCut();
  if (!loading) blankIfNone();
});
$('levelBox').classList.add('busy'); $('levelChart').classList.add('busy'); $('lvLoading').hidden = false;

// ---- the bottom strip: the chart, when shown, sits above the section bar across the page, and the 2D panel ends above
// both (page.css --dock) ---------------------------------------------------------------------------------------------------
let dockNow = '';
function updateDock() {
  const c = $('levelChart'), px = c.hidden ? 66 : 66 + c.offsetHeight + 6;
  const v = px + 'px';
  if (v === dockNow) return;
  dockNow = v;
  document.documentElement.style.setProperty('--dock', v);
  window.dispatchEvent(new Event('resize'));     // (the 2D view fits its new height; the charts redraw)
}
new MutationObserver(updateDock).observe($('levelChart'), { attributes: true, attributeFilter: ['hidden'] });
new ResizeObserver(updateDock).observe($('levelChart'));

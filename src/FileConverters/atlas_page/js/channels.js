// The 2D panel's "Channels" window: which channels are shown and their black and white levels, for the colour pictures
// of every section, in 2D and 3D (channel_levels.py colours them; one set for all sections, kept per JPX, apart from
// Step 4's). A floating window, starting over the 2D view, that can be dragged anywhere on the page, the 3D view too (its place and whether it is open remembered in this browser), see-through
// until the mouse is over it. Per channel: shown or not (every channel shown at the start), its colour (click the circle:
// presets or any colour; remembered), and a histogram of the section in view with a black (left) and a
// white (right) handle to drag. Greyed while the 2D view shows C's picture of one channel, which has its own levels.
import { $, state } from './state.js';
import { drawCut } from './view2d.js';
import { setFramesGen } from './tiles.js';
import { showsOwnPicture } from './detect.js';

const OTHER_SETTLE_MS = 600;           // ("Other…" colour: the sections re-coloured once the dot rests this long)
const POS_KEY = 'atlas3d.chanWinPagePos', SEND_EVERY_MS = 150;
const win = $('chanWin'), rows = $('chanRows'), host = $('cutHost');
document.body.appendChild(win);                 // (out of the 2D panel: free to go over the 3D view)
let info = null;                      // GET channels: {channels [{name, color}], levels [[shown, low, high]], max, gen}
                                      // (color: the colour shown, #rrggbb; changed here)
let hist = null, histFor = null;      // the histograms of section histFor: [{top, counts}]
let scale = [];                       // per channel: the histogram's x range (0 .. scale), fixed while a handle is dragged
let dragging = null;                  // {c, which: 1 (black) | 2 (white)}
let picking = false;                  // (a colour picker open: the page's colour wins over the answers to older sends)
let sendTimer = null, lastSent = 0;
const esc = s => String(s).replace(/[&<>"]/g, ch => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[ch]));
const fmt = v => (v >= 100 ? Math.round(v) : +v.toFixed(1)).toLocaleString();

async function getInfo() {
  try { const r = await fetch('channels', { cache: 'no-store' }); if (!r.ok) return null; const j = await r.json(); return j.available ? j : null; }
  catch (e) { return null; }
}
async function post(body) {
  try {
    const r = await fetch('channels', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
    const j = await r.json();
    $('chanNote').textContent = j.error || '';
    if (!j.error && !dragging && !picking) { info = j; setFramesGen(j.gen); fixScales(); drawRows(); }
  } catch (e) { $('chanNote').textContent = 'The Section Assembler did not answer.'; }
}
// the levels changed while dragging: sent at most every SEND_EVERY_MS, and at the end
function send(final) {
  clearTimeout(sendTimer);
  const go = () => { lastSent = performance.now(); post({ op: 'set', levels: info.levels, colors: info.channels.map(ch => ch.color), id: state.selected }); };
  sendTimer = setTimeout(go, final ? 0 : Math.max(0, SEND_EVERY_MS - (performance.now() - lastSent)));
}

// ---- the rows -------------------------------------------------------------------------------------------------------
function fixScales() {
  if (!info) return;
  scale = info.levels.map((l, c) => {
    const h = hist && hist[c];
    return Math.min(info.max, Math.max(h ? h.top : 0, l[2] * 1.1, 16));
  });
}
function buildRows() {
  rows.innerHTML = '';
  if (!info) { rows.innerHTML = '<div class="astatus dim">The sections’ pictures are not in yet.</div>'; return; }
  info.channels.forEach((ch, c) => {
    const row = document.createElement('div'); row.className = 'chanRow';
    row.innerHTML = `<span class="chanTitle"><input type="checkbox" id="chanShow${c}" title="Show this channel"><button class="chanColor" title="Change this channel's colour"></button><label class="chanName" for="chanShow${c}" title="Show this channel">${esc(ch.name)}</label></span>` +
      '<span class="chanNums dim"></span>' +
      '<canvas class="chanHist" title="Drag the left handle: the black level (dimmer is black); the right handle: the white level (brighter is full colour)"></canvas>';
    const box = row.querySelector('input[type=checkbox]'), cv = row.querySelector('canvas'), col = row.querySelector('.chanColor');
    box.addEventListener('change', () => { info.levels[c][0] = box.checked; drawRows(); send(true); });
    col.addEventListener('click', e => { e.stopPropagation(); openPicker(c, col); });
    cv.addEventListener('pointerdown', e => {
      if (win.classList.contains('off')) return;
      const v = valueAt(cv, c, e), [, lo, hi] = info.levels[c];
      dragging = { c, which: Math.abs(v - lo) <= Math.abs(v - hi) ? 1 : 2 };
      cv.setPointerCapture(e.pointerId); win.classList.add('dragging');
      setHandle(v);
    });
    cv.addEventListener('pointermove', e => { if (dragging && dragging.c === c) setHandle(valueAt(cv, c, e)); });
    const end = () => { if (!dragging || dragging.c !== c) return; dragging = null; win.classList.remove('dragging'); send(true); };
    cv.addEventListener('pointerup', end); cv.addEventListener('pointercancel', end);
    rows.appendChild(row);
  });
  drawRows();
}
function valueAt(cv, c, e) {
  const r = cv.getBoundingClientRect();
  return Math.max(0, Math.min(1, (e.clientX - r.left) / r.width)) * scale[c];
}
function setHandle(v) {
  const l = info.levels[dragging.c], gap = Math.max(1, scale[dragging.c] / 200);
  if (dragging.which === 1) l[1] = Math.min(v, l[2] - gap); else l[2] = Math.max(v, l[1] + gap);
  drawRows(); send(false);
}
function drawRows() {
  $('chanMatchRow').hidden = !info || info.match == null;   // (null: the sections' levels don't differ)
  if (info) $('chanMatch').checked = !!info.match;
  if (!info) return;
  [...rows.querySelectorAll('.chanRow')].forEach((row, c) => {
    const [shown, lo, hi] = info.levels[c], color = info.channels[c].color;
    row.querySelector('input[type=checkbox]').checked = shown;
    row.querySelector('.chanColor').style.background = color;
    row.classList.toggle('hiddenChan', !shown);
    row.querySelector('.chanNums').textContent = `${fmt(lo)} – ${fmt(hi)}`;
    const cv = row.querySelector('canvas'), dpr = window.devicePixelRatio || 1;
    const w = Math.round(cv.clientWidth * dpr), h = Math.round(cv.clientHeight * dpr);
    if (cv.width !== w || cv.height !== h) { cv.width = w; cv.height = h; }
    const g = cv.getContext('2d'), S = scale[c] || 1, x = v => (v / S) * w;
    g.clearRect(0, 0, w, h);
    g.fillStyle = 'rgba(255,255,255,0.06)'; g.fillRect(x(lo), 0, x(hi) - x(lo), h);        // (the range shown)
    const hc = hist && hist[c];
    if (hc && hc.counts.length) {                                    // (log counts, so the dim tail shows)
      const n = hc.counts.length, peak = Math.log1p(Math.max(...hc.counts)) || 1, bw = (hc.top / S) * w / n;
      g.fillStyle = color; g.globalAlpha = 0.65;
      hc.counts.forEach((k, i) => { const bh = Math.log1p(k) / peak * (h - 3); if (bh > 0) g.fillRect(i * bw, h - bh, Math.max(1, bw - 0.3 * dpr), bh); });
      g.globalAlpha = 1;
    }
    const handle = (v, fill) => {
      const X = Math.round(x(v)) + 0.5;
      g.strokeStyle = fill; g.lineWidth = 1.5 * dpr;
      g.beginPath(); g.moveTo(X, 0); g.lineTo(X, h); g.stroke();
      g.beginPath(); g.moveTo(X - 5 * dpr, h); g.lineTo(X + 5 * dpr, h); g.lineTo(X, h - 7 * dpr); g.closePath();
      g.fillStyle = fill; g.fill(); g.strokeStyle = '#888'; g.lineWidth = 1 * dpr; g.stroke();
    };
    handle(lo, '#000'); handle(hi, '#fff');
  });
}
async function loadHist() {
  const id = state.selected;
  histFor = id;
  if (id === null || !info) { hist = null; fixScales(); drawRows(); return; }
  try {
    const j = await (await fetch(`channels/hist?id=${encodeURIComponent(id)}`, { cache: 'no-store' })).json();
    if (histFor !== id) return;
    hist = j.channels && j.channels.length ? j.channels : null;
  } catch (e) { hist = null; }
  if (!dragging) { fixScales(); drawRows(); }
}

// ---- a channel's colour: preset swatches, or any colour (the browser's own picker) ------------------------------------
const PRESETS = [['#ff0000', 'red'], ['#00ff00', 'green'], ['#0000ff', 'blue'], ['#00ffff', 'cyan'], ['#ff00ff', 'magenta'],
                 ['#ffff00', 'yellow'], ['#ffffff', 'white'], ['#000000', 'black (not shown)']];
const picker = document.createElement('div');
picker.id = 'chanPick'; picker.hidden = true;
picker.innerHTML = PRESETS.map(([k, n]) => `<button class="chanSwatch" data-color="${k}" title="${n}" style="background:${k}"></button>`).join('') +
  '<label class="chanOther" title="Any colour"><input type="color">Other…</label>';
win.appendChild(picker);
let pickFor = null;                   // the channel whose colour the picker sets
function setColor(k, final) {
  if (pickFor === null) return;
  info.channels[pickFor].color = k; drawRows(); send(final);
}
function openPicker(c, at) {
  if (win.classList.contains('off')) return;
  if (pickFor === c && !picker.hidden) { closePicker(); return; }
  pickFor = c; picker.hidden = false;
  picker.querySelector('input').value = info.channels[c].color;
  const w = win.getBoundingClientRect(), r = at.getBoundingClientRect();
  picker.style.left = `${Math.max(4, Math.min(w.width - picker.offsetWidth - 4, r.left - w.left - 4))}px`;
  picker.style.top = `${r.bottom - w.top + 4}px`;
  win.classList.add('picking');
}
function closePicker() { picker.hidden = true; pickFor = null; picking = false; win.classList.remove('picking'); }
picker.addEventListener('click', e => {
  const b = e.target.closest('.chanSwatch');
  if (b) { setColor(b.dataset.color, true); closePicker(); }
});
{
  const other = picker.querySelector('input');
  // (while the dot is dragged in the browser's picker: only the circle and histogram follow; the sections are coloured again
  // once the dot rests for OTHER_SETTLE_MS, or the picker closes. The browser doesn't tell the page when the mouse is let go.)
  let settle = null;
  other.addEventListener('input', () => {
    if (pickFor === null) return;
    picking = true; info.channels[pickFor].color = other.value; drawRows();
    clearTimeout(settle); settle = setTimeout(() => send(true), OTHER_SETTLE_MS);
  });
  other.addEventListener('change', () => { clearTimeout(settle); picking = false; setColor(other.value, true); closePicker(); });
}
document.addEventListener('pointerdown', e => { if (!picker.hidden && !picker.contains(e.target) && !e.target.closest('.chanColor')) closePicker(); }, true);
document.addEventListener('keydown', e => { if (e.key === 'Escape' && !picker.hidden) closePicker(); });

// ---- the window ---------------------------------------------------------------------------------------------------
function placeWin(pos) {                         // (page coordinates, kept inside the browser window)
  const W = window.innerWidth, H = window.innerHeight, w = win.offsetWidth, h = win.offsetHeight;
  if (!pos) { try { pos = JSON.parse(localStorage.getItem(POS_KEY)); } catch (e) {} }
  const r = host.getBoundingClientRect();         // (first time: the 2D view's top right)
  let [x, y] = pos && Number.isFinite(pos.x) ? [pos.x, pos.y] : [r.right - w - 10, r.top + 10];
  x = Math.max(0, Math.min(W - w, x)); y = Math.max(0, Math.min(Math.max(0, H - h), y));
  win.style.left = `${x}px`; win.style.top = `${y}px`;
  return { x, y };
}
async function setOpen(open) {
  if (!open) closePicker();
  win.hidden = !open; $('chanBtn').classList.toggle('on', open);
  if (!open) return;
  const got = await getInfo();
  if (got) { info = got; setFramesGen(got.gen); }
  buildRows(); placeWin(); syncOff(); await loadHist(); placeWin();
}
$('chanBtn').addEventListener('click', () => setOpen(win.hidden));
$('chanClose').addEventListener('click', () => setOpen(false));
$('chanAuto').addEventListener('click', () => post({ op: 'auto', id: state.selected }));
$('chanMatch').addEventListener('change', () => post({ op: 'match', on: $('chanMatch').checked, id: state.selected }).then(loadHist));
$('chanReset').addEventListener('click', () => post({ op: 'reset', id: state.selected }));
{
  const head = $('chanHead');
  let start = null;
  head.addEventListener('pointerdown', e => {
    if (e.target.closest('button')) return;
    start = [e.clientX, e.clientY, win.offsetLeft, win.offsetTop]; head.setPointerCapture(e.pointerId); win.classList.add('dragging');
  });
  head.addEventListener('pointermove', e => { if (start) placeWin({ x: start[2] + e.clientX - start[0], y: start[3] + e.clientY - start[1] }); });
  const end = () => {
    if (!start) return;
    start = null; win.classList.remove('dragging');
    try { localStorage.setItem(POS_KEY, JSON.stringify({ x: win.offsetLeft, y: win.offsetTop })); } catch (e) {}
  };
  head.addEventListener('pointerup', end); head.addEventListener('pointercancel', end);
}
// (the 2D view shows C's picture of one channel, with its own levels: these wait. With C's preview off, or its "All channels"
// chosen, the 2D picture is coloured by these)
function syncOff() { const off = showsOwnPicture(); win.classList.toggle('off', off); $('chanOff').hidden = !off; }
window.addEventListener('detectpicture', syncOff);
window.addEventListener('resize', () => { if (!win.hidden) placeWin(); });
// (the 2D panel opened: placed again, now that it has a size to start from)
new MutationObserver(() => { if (!win.hidden && document.body.classList.contains('split')) placeWin(); })
  .observe(document.body, { attributes: true, attributeFilter: ['class'] });
// (another section in view: its histogram)
setInterval(() => { if (!win.hidden && state.selected !== histFor) loadHist(); }, 400);

// the Section Assembler's news: new levels (from here, Auto, Reset, or another page)
export function onLevels(msg) {
  setFramesGen(msg.gen);
  if (info && !dragging && !picking) {
    info.levels = msg.levels; info.gen = msg.gen; info.match = msg.match;
    if (msg.colors) msg.colors.forEach((k, c) => { if (info.channels[c]) info.channels[c].color = k; });
    fixScales(); drawRows();
  }
  drawCut();
}
// the one channel shown, when all the others are turned off here (else null): cell detection starts on it (detect.js)
export function soleShownChannel() {
  if (!info || !info.levels) return null;
  const on = info.levels.map((l, c) => (l[0] ? c : -1)).filter(c => c >= 0);
  return on.length === 1 ? on[0] : null;
}
export async function startChannels() {
  const got = await getInfo();
  if (got) { info = got; setFramesGen(got.gen); }
  setOpen(true);                       // (always open at the start: user, 2026-12-06)
}

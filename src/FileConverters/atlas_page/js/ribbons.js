// The sagittal view's sharper ribbons (sagittal.js draws the ribbons from the 3D view's pictures, some 20 um a pixel; ribbon_tiles.py on
// the server). Once the view rests, the ribbons in it are asked for at the screen's level, the middle ones first; as each
// comes in, its tiles are fetched and drawn over it. Tiles of coarser levels in hand stand in meanwhile. Only where the page shows the
// JPX's own frames (as the coronal view's sharper picture: tiles.js). Of each frame it reads the server keeps a small whole copy: the
// view of the whole brain is drawn from those in hand, and asks for none (that would read the whole JPX).
import { state } from './state.js';
import { finestPicture, hasFrameTiles, currentGen, showLoading } from './tiles.js';
import { drawCut } from './view2d.js';

const TILE = 256, COARSEST = 4, REST_MS = 200, KEEP = 600, MAX_IN_FLIGHT = 6;
const tiles = new Map();              // "gen|id|level|x|y" -> {img, seen: the drawing that last used it}; least recently used first
let drawing = 0;                      // (counts the drawings of the view)
const bands = new Map();              // "id|level" -> [s0, t0, s1, t1]: what the server has in hand
const unread = new Set();             // "id|level" the server couldn't read: not asked for again
let inFlight = 0, queue = [], restTimer = null, askedFor = '';
const stages = new Map();             // id -> 'read' | 'decode': what the server is doing for it
let lackSince = 0, quietSince = 0, sayTimer = null;     // since when ribbons are lacking, and since when none has come in

// The level of the frame whose pixels are about the screen's, or null (the ribbons' own pictures are as sharp).
// umPerPx: um per device pixel; umWide: how wide the whole frame is, um
export function ribbonLevel(s, umPerPx, umWide) {
  if (!hasFrameTiles() || !s.image) return null;
  const W = finestPicture(s)[0], L = Math.max(0, Math.floor(Math.log2(umPerPx / (umWide / W))));
  return L > COARSEST || L >= Math.floor(Math.log2(W / s.image.width)) ? null : L;
}

// The same for the view of the whole brain: the level of the small copies, or null where the ribbons' own pictures are as sharp
export function overviewLevel(s, umPerPx, umWide) {
  if (!hasFrameTiles() || !s.image) return null;
  return finestPicture(s)[0] / 2 ** COARSEST > 1.2 * s.image.width && umPerPx < umWide / s.image.width ? COARSEST : null;
}

// Before the ribbons are drawn anew: what this drawing uses is not let go (a large view needs more than KEEP: they were dropped and
// fetched again in a circle, and the ribbons flickered)
export function newDrawing() { drawing++; }
function letGo() {                    // the oldest tiles not in view, past KEEP of them
  let spare = 0;
  for (const t of tiles.values()) if (t.img && t.seen !== drawing) spare++;
  for (const [k, t] of tiles) { if (spare <= KEEP) break; if (t.img && t.seen !== drawing) { tiles.delete(k); spare--; } }
}

// Draw one ribbon's tiles in hand, in the picture's own (s, t) square, which ctx is set to. part: [s0, t0, s1, t1], what shows of it;
// pad: [s, t], about half a screen pixel, by which tiles overlap (no seams). Returns the level's tiles not in hand,
// [[key, url]], and in its .share how much of the level's it is, 0..1
export function drawRibbonTiles(ctx, id, s, level, part, pad) {
  const [W, H] = finestPicture(s), g = currentGen(), missing = [];
  let all = 0;
  for (let L = COARSEST; L >= level; L--) {
    const u = TILE * 2 ** L / W, v = TILE * 2 ** L / H;
    const x1 = Math.min(Math.ceil(1 / u) - 1, Math.floor(part[2] / u)), y1 = Math.min(Math.ceil(1 / v) - 1, Math.floor(part[3] / v));
    for (let y = Math.max(0, Math.floor(part[1] / v)); y <= y1; y++) for (let x = Math.max(0, Math.floor(part[0] / u)); x <= x1; x++) {
      const key = `${g}|${id}|${L}|${x}|${y}`, t = tiles.get(key);
      if (t) t.seen = drawing;
      if (L === level) all++;
      if (t && t.img) {
        tiles.delete(key); tiles.set(key, t);
        // (its own size: the last tile of a row or column is smaller)
        const w = t.img.width * 2 ** L / W, h = t.img.height * 2 ** L / H;
        ctx.drawImage(t.img, x * u - pad[0], y * v - pad[1], w + 2 * pad[0], h + 2 * pad[1]);
      } else if (!t && L === level) missing.push([key, `ribbon/tile?id=${id}&level=${L}&x=${x}&y=${y}&g=${g}`]);
    }
  }
  missing.share = all ? missing.length / all : 0;
  return missing;
}

// After a drawing: what it lacks. ribbons: [{id, part, missing}] in view, the most wanted first (level null: nothing sharper to show).
// inHand: only what the server has already
export function wantRibbons(level, ribbons, inHand = false) {
  queue = [];
  if (level === null || !ribbons.length) { clearTimeout(restTimer); askedFor = ''; lackSince = 0; say(false); return; }
  const lack = [];
  for (const r of ribbons) {
    if (!r.missing.length || unread.has(`${r.id}|${level}`)) continue;
    const b = bands.get(`${r.id}|${level}`);
    if (b && b[0] <= r.part[0] + 1e-9 && b[1] <= r.part[1] + 1e-9 && b[2] >= r.part[2] - 1e-9 && b[3] >= r.part[3] - 1e-9) queue.push(...r.missing.map(m => [...m, r.id, level]));
    else if (!inHand) lack.push([String(r.id), ...r.part]);
  }
  pump();
  const loading = !inHand && (lack.length || queue.length || inFlight);
  if (!lack.length) lackSince = 0; else if (!lackSince) lackSince = quietSince = performance.now();
  say(loading);
  const key = lack.length ? JSON.stringify({ level, items: lack }) : '';
  if (key === askedFor) return;                  // (asked for, or about to be)
  askedFor = key;
  clearTimeout(restTimer);
  if (key) restTimer = setTimeout(async () => {
    try {
      const r = await fetch('ribbon/want', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ level, items: lack, page_ms: Math.round(performance.now() - lackSince) }) });
      const ready = (await r.json()).ready || [];
      for (const [id, ...part] of ready) bands.set(`${id}|${level}`, part);
      if (ready.length) drawCut();
    } catch (e) { askedFor = ''; }
  }, REST_MS);
}
// The message while they load; when none has come in for some seconds, also what it is waiting for
function say(loading) {
  clearInterval(sayTimer); sayTimer = null;
  if (!loading) { showLoading(''); return; }
  const text = () => {
    const s = Math.floor((performance.now() - quietSince) / 1000);
    if (!lackSince || s < 4) return 'Loading sharper ribbons…';
    const now = [...stages.values()];
    return `Loading sharper ribbons… (${now.includes('read') ? 'reading the JPX' : now.length ? 'decoding' : 'waiting for the Section Assembler'}: ${s} s)`;
  };
  showLoading(text());
  sayTimer = setInterval(() => showLoading(text()), 500);
}
export function onRibbonStage(msg) { stages.set(msg.id, msg.stage); }
export function onRibbonReady(msg) {
  stages.delete(String(msg.id)); quietSince = performance.now();
  if (msg.ok) bands.set(`${msg.id}|${msg.level}`, msg.part); else unread.add(`${msg.id}|${msg.level}`);
  if (state.sagittal) drawCut();
}
function pump() {
  while (inFlight < MAX_IN_FLIGHT && queue.length) {
    const [key, url, id, level] = queue.shift();
    if (tiles.has(key)) continue;
    const t = { img: null, seen: drawing }; tiles.set(key, t); inFlight++;
    const img = new Image(), end = () => {
      inFlight--;
      letGo();
      pump();
      if (state.sagittal) drawCut();
    };
    img.onload = () => { t.img = img; end(); };
    // (the server let that band go to make room: asked for again. A tile beyond the picture never comes, but none is asked for)
    img.onerror = () => { tiles.delete(key); bands.delete(`${id}|${level}`); setTimeout(end, 300); };
    img.src = url;
  }
}

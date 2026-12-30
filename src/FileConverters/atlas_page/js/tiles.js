// The 2D panel's sharper pictures, as tiles: TILE-pixel squares of a frame at levels L = 0 (full detail) .. Lmax (the
// whole frame in one tile), each shrunk 2**L times. Two layers use this: cell detection's single channel
// (detect_session.tile_png) and the normal view's colour picture (frame_tiles.py).
//
// A layer asks for the level whose pixels are about the screen's, only for the tiles it does not have; fetched tiles
// are kept (TILE_KEEP, least recently used dropped first), so zooming back or panning over a seen place shows it at
// once. Until a tile is in, coarser tiles in hand are shown in its place. A server may answer 202 ("being read"): the
// tile then waits until forgetWaiting() is called for it (when the server says the frame is in), and is asked again.
import { $ } from './state.js';
import { cut, drawCut, fitView } from './view2d.js';

const TILE_KEEP = 300, MAX_IN_FLIGHT = 4;
// Zoomed far in (as the xlef viewer): from PIXEL_ZOOM screen pixels per picture pixel, the pixels are drawn as hard squares
// (no smoothing) with a faint line along their edges
export const PIXEL_ZOOM = 16;
export const MAX_PIXEL_ZOOM = 32;   // (the most the 2D view zooms in)
const PIXEL_GRID_COLOR = '#484848';   // (the xlef viewer's)
const tiles = new Map();              // key -> {state: 'loading' | 'waiting' | 'ready' | 'failed', img}; least recently used first
let inFlight = 0, wanted = [];

export const showLoading = text => { const m = $('detailMsg'); m.hidden = !text; if (text) m.textContent = text; };

function tileAt(key) {                // (and marks it recently used)
  const t = tiles.get(key);
  if (t) { tiles.delete(key); tiles.set(key, t); }
  return t;
}
function trimTiles() {
  for (const [k, t] of tiles) { if (tiles.size <= TILE_KEEP) break; if (t.state !== 'loading') tiles.delete(k); }
}
function pumpTiles() {
  while (inFlight < MAX_IN_FLIGHT && wanted.length) {
    const [key, url] = wanted.shift();
    if (tiles.has(key)) continue;
    const t = { state: 'loading', img: null };
    tiles.set(key, t); inFlight++;
    fetch(url).then(async r => {
      if (r.status === 202) { t.state = 'waiting'; return; }        // (the server is reading the frame: asked again later)
      if (!r.ok) throw new Error(String(r.status));
      const img = new Image(), blobUrl = URL.createObjectURL(await r.blob());
      // (the load event, not img.decode(): a page in a hidden window may put decoding off indefinitely)
      await new Promise((ok, bad) => { img.onload = ok; img.onerror = bad; img.src = blobUrl; });
      URL.revokeObjectURL(blobUrl);
      t.img = img; t.state = 'ready';
    }).catch(() => { t.state = 'failed'; })
      .finally(() => { inFlight--; trimTiles(); drawCut(); });
  }
}

// tiles waiting for a frame (keys starting with `prefix`): dropped, so they are asked for again
export function forgetWaiting(prefix) {
  for (const [k, t] of [...tiles]) if (k.startsWith(prefix) && t.state === 'waiting') tiles.delete(k);
}

// the part of the section on screen (texture units, clamped to it) and the level matching the screen for W x H pixels
export function viewedPart(s, v, T, W, H) {
  const dpr = window.devicePixelRatio || 1;
  const r = cut.getBoundingClientRect(), [a, b, c, d, e, f] = T, det = a * d - b * c;
  const toTex = (x, y) => { const X = (x - v.ox) / v.k - e, Y = (y - v.oy) / v.k - f; return [(d * X - c * Y) / det, (a * Y - b * X) / det]; };
  const corners = [toTex(0, 0), toTex(r.width, 0), toTex(0, r.height), toTex(r.width, r.height)];
  const clamp = q => Math.max(0, Math.min(1, q));
  const rect = [clamp(Math.min(...corners.map(p => p[0]))), clamp(Math.min(...corners.map(p => p[1]))),
                clamp(Math.max(...corners.map(p => p[0]))), clamp(Math.max(...corners.map(p => p[1])))];
  const perDevS = W / (Math.hypot(a, b) * v.k * dpr), perDevT = H / (Math.hypot(c, d) * v.k * dpr);
  return { rect, level: Math.floor(Math.log2(Math.max(1e-9, Math.min(perDevS, perDevT)))), det };
}

// Draw a layer's tiles in hand (levels `coarsest` down to the screen's, coarse first) and ask for the screen level's
// missing ones (with layer.top: the coarsest level's too, first). Returns {missing, bare}: tiles still to come, and of
// those how many have no coarser tile in hand to stand in for them.
//   layer = {prefix, url(L, x, y), W, H, tile, coarsest (level), top (bool), ask (false: only draw what is in hand,
//            e.g. the tiles of the levels just left, under the new ones while those come), draw (false: only ask for the
//            missing ones and count them, drawing nothing: a see-through layer shown in full or not at all)}
export function drawTileLayer(ctx, s, v, T, layer) {
  const { W, H } = layer, TS = layer.tile || 512;
  const Lmax = Math.max(0, Math.ceil(Math.log2(Math.max(W, H) / TS)));
  const coarsest = Math.min(Lmax, layer.coarsest ?? Lmax);
  const seen = viewedPart(s, v, T, W, H), [s0, t0, s1, t1] = seen.rect;
  if (s1 <= s0 || t1 <= t0) return { missing: 0, bare: 0 };
  const L = Math.max(0, Math.min(coarsest, seen.level));
  const key = (lev, x, y) => `${layer.prefix}${lev}|${x}|${y}`;
  const span = lev => TS * 2 ** lev;                                 // frame pixels per tile side at a level
  const range = lev => [Math.floor(s0 * W / span(lev)), Math.floor((s1 * W - 1e-6) / span(lev)),
                        Math.floor(t0 * H / span(lev)), Math.floor((t1 * H - 1e-6) / span(lev))];
  const pad = 0.6 / (Math.sqrt(Math.abs(seen.det)) * v.k);           // (a hair of overlap: no seams between tiles)
  ctx.save(); ctx.transform(...T); ctx.imageSmoothingEnabled = !hardPixels(v, T, W, H);
  for (let lev = coarsest; lev >= L && layer.draw !== false; lev--) {
    const [x0, x1, y0, y1] = range(lev);
    for (let y = y0; y <= y1; y++) for (let x = x0; x <= x1; x++) {
      const t = tileAt(key(lev, x, y));
      if (!t || t.state !== 'ready') continue;
      const u0 = x * span(lev) / W, v0 = y * span(lev) / H;
      const u1 = Math.min(1, (x + 1) * span(lev) / W), v1 = Math.min(1, (y + 1) * span(lev) / H);
      ctx.drawImage(t.img, u0 - pad, v0 - pad, u1 - u0 + 2 * pad, v1 - v0 + 2 * pad);
    }
  }
  ctx.restore();
  if (layer.ask === false) return { missing: 0, bare: 0 };
  // what to ask for: (the coarsest level first, if wanted) then this level's, nearest the middle of the screen first
  const need = [], [x0, x1, y0, y1] = range(L), cx = (x0 + x1) / 2, cy = (y0 + y1) / 2;
  for (let y = y0; y <= y1; y++) for (let x = x0; x <= x1; x++) need.push([key(L, x, y), L, x, y]);
  need.sort((p, q) => Math.hypot(p[2] - cx, p[3] - cy) - Math.hypot(q[2] - cx, q[3] - cy));
  const top = [];
  if (layer.top) {
    const [tx0, tx1, ty0, ty1] = range(coarsest);
    for (let y = ty0; y <= ty1; y++) for (let x = tx0; x <= tx1; x++) top.push([key(coarsest, x, y), coarsest, x, y]);
  }
  wanted = [...top, ...need].filter(([k]) => !tiles.has(k)).map(([k, lev, x, y]) => [k, layer.url(lev, x, y)]);
  pumpTiles();
  let missing = 0, bare = 0;
  for (const [k, lev, x, y] of need) {
    const t = tiles.get(k);
    if (t && (t.state === 'ready' || t.state === 'failed')) continue;
    missing++;
    let covered = false;
    for (let up = lev + 1; up <= coarsest && !covered; up++) {
      const k2 = 2 ** (up - lev), t2 = tiles.get(key(up, Math.floor(x / k2), Math.floor(y / k2)));
      covered = !!t2 && t2.state === 'ready';
    }
    if (!covered) bare++;
  }
  return { missing, bare };
}

// screen (device) pixels per picture pixel, for a W x H picture drawn by T, and whether that is PIXEL_ZOOM or more
export function screenPerPixel(v, T, W, H) {
  const dpr = window.devicePixelRatio || 1;
  return Math.min(Math.hypot(T[0], T[1]) / W, Math.hypot(T[2], T[3]) / H) * v.k * dpr;
}
export const hardPixels = (v, T, W, H) => screenPerPixel(v, T, W, H) >= PIXEL_ZOOM - 1e-9;
// the faint line along every pixel's edge of a W x H picture, when zoomed in that far (only over the section: inside its
// outline, as the frame tiles are)
export function drawPixelGrid(ctx, s, v, T, W, H) {
  if (!W || !H || !hardPixels(v, T, W, H)) return;
  const [s0, t0, s1, t1] = viewedPart(s, v, T, W, H).rect;
  const i0 = Math.floor(s0 * W), i1 = Math.ceil(s1 * W), j0 = Math.floor(t0 * H), j1 = Math.ceil(t1 * H);
  if ((i1 - i0) + (j1 - j0) > 4000) return;
  const dpr = window.devicePixelRatio || 1, [a, b, c, d, e, f] = T;
  // (not turned: each line on a whole screen pixel, crisp rather than smeared over two)
  const square = Math.abs(b) < 1e-6 * Math.abs(a) && Math.abs(c) < 1e-6 * Math.abs(d), snap = q => square ? Math.round(q) + 0.5 : q;
  const scr = (u, t) => [snap(dpr * (v.k * (a * u + c * t + e) + v.ox)), snap(dpr * (v.k * (b * u + d * t + f) + v.oy))];
  ctx.save();
  const o = s.outline || [];
  if (o.length >= 6) {
    ctx.transform(...T);
    ctx.beginPath(); ctx.moveTo(o[0], o[1]);
    for (let k = 2; k + 1 < o.length; k += 2) ctx.lineTo(o[k], o[k + 1]);
    ctx.closePath(); ctx.clip();
  }
  ctx.setTransform(1, 0, 0, 1, 0, 0);
  ctx.strokeStyle = PIXEL_GRID_COLOR; ctx.lineWidth = 1;
  ctx.beginPath();
  const ta = j0 / H, tb = j1 / H, ua = i0 / W, ub = i1 / W;
  for (let i = i0; i <= i1; i++) { const [x0, y0] = scr(i / W, ta), [x1, y1] = scr(i / W, tb); ctx.moveTo(x0, y0); ctx.lineTo(x1, y1); }
  for (let j = j0; j <= j1; j++) { const [x0, y0] = scr(ua, j / H), [x1, y1] = scr(ub, j / H); ctx.moveTo(x0, y0); ctx.lineTo(x1, y1); }
  ctx.stroke();
  ctx.restore();
}
// the picture whose pixels are the finest shown in the normal view: the JPX frame (frame tiles), else the section's own
export const finestPicture = s => frameInfo ? [frameInfo.w, frameInfo.h] : s.image ? [s.image.width, s.image.height] : null;
export const hasFrameTiles = () => !!frameInfo;

// ---- the normal view's colour picture (frame_tiles.py): wherever it is sharper than the section's picture -----------------
let frameInfo = null;                 // {w, h, tile} of the JPX frames, or null (no frame tiles here)
let framesGen = 0;                    // (the Channels window's levels they are coloured by: channels.js; new levels, new tiles)
export function setFramesGen(g) { framesGen = g || 0; }
export const currentGen = () => framesGen;
export async function startFrameTiles() {
  try { const r = await fetch('frame/info'); if (r.ok) { const j = await r.json(); if (j.available) frameInfo = j; } } catch (e) {}
}
export function onFrameReady(msg) { forgetWaiting(`frame|${framesGen}|${msg.id}|`); drawCut(); }
export function drawFrameTiles(ctx, s, v, T, id) {
  if (!frameInfo || !s.image) { showLoading(''); return; }
  // (the starting view too: a big canvas, e.g. a fitted export 21504 px wide, comes as a picture of at most 512 px, drawn
  // enlarged even there, which looked pixelated. Only what the screen can show finer than the picture is read: one level
  // finer is a few tiles a section)
  const W = frameInfo.w, H = frameInfo.h;
  // (sharper than the section's own picture only below this level: until then, nothing is read)
  const pictureLevel = Math.floor(Math.log2(W / s.image.width));
  if (viewedPart(s, v, T, W, H).level >= pictureLevel) { showLoading(''); return; }
  // (only inside the section's outline, as its picture is: the frame around it is the canvas's background, whose faint noise
  // showed as blocks once brightened)
  ctx.save();
  const o = s.outline || [];
  if (o.length >= 6) {
    const m = ctx.getTransform();
    ctx.transform(...T);
    ctx.beginPath(); ctx.moveTo(o[0], o[1]);
    for (let i = 2; i + 1 < o.length; i += 2) ctx.lineTo(o[i], o[i + 1]);
    ctx.closePath(); ctx.clip();
    ctx.setTransform(m);
  }
  const g = framesGen;
  const got = drawTileLayer(ctx, s, v, T, { prefix: `frame|${g}|${id}|`, W, H, tile: frameInfo.tile, coarsest: pictureLevel - 1,
                                             url: (L, x, y) => `frame/tile?id=${id}&level=${L}&x=${x}&y=${y}&g=${g}` });
  ctx.restore();
  showLoading(got.missing ? 'Loading sharper image…' : '');          // (the section's own picture stands in meanwhile)
}

#!/usr/bin/env python3
"""
ribbon_tiles.py

Sharper ribbons for Step 6's sagittal and horizontal views (atlas_page/js/ribbons.js). frame_tiles.py's tiles are for one section at a time: it keeps a
few whole decoded frames. The sagittal view needs some tens of sections at once, but only a narrow band of each, so here a frame is
decoded at the size the view needs, the band around the cut is kept, and the rest let go.

  POST /ribbon/want   {level, items: [[id, s0, t0, s1, t1], ...]}: the parts of the frames (s left-right, t up-down, 0..1) the view shows
                      now, the most wanted first. It replaces the list before. -> {"ready": [[id, s0, t0, s1, t1], ...]}: those in
                      hand already, and how far each reaches
  GET /ribbon/tile?id&level&x&y   a TILE-pixel tile at a level (the frame shrunk 2**level times), coloured as the section's picture is;
                      404 when its band is not in hand (ask for it with want)
  events              {"kind": "ribbon_ready", "id", "level", "ok", "part": [s0, t0, s1, t1]}: a band is in (ok false: it couldn't be read)

Of every frame read, a small copy at the coarsest level is kept too, all of it: the view of the whole brain is drawn from those (it asks
for nothing itself), at any place of the cut. A band is made from a finer one in hand, without reading its frame again, where that one
reaches far enough (zooming out a step).
  events              {"kind": "ribbon_stage", "id", "stage": "read" or "decode"}: what is being done for a band (the page says it when
                      it takes long). Bands that took over SLOW_S from being asked for go in SLOW_LOG, with what the time went on

The JPX's frames are read whole (Step 5's have no index of their parts) and decoded only as finely as asked: some tenths of a second
a section at 1/8 or 1/4, a second or two at full size.
"""
import os
import threading
import time
from collections import OrderedDict

import numpy as np

import cell_detect as cd

TILE = 256
COARSEST = 4
WORKERS = 3                                   # frames decoded at once
ROOMY = 8e9                                   # (at half and full size, up to 1 GB each: one at a time with less memory free than this)
MARGIN_UM = {0: 300.0, 1: 600.0, 2: 2000.0}   # kept to each side of the band asked for, so that the cut can move a little; coarser: all of it
                                              # (at full size above and below too; at the others it is as tall as the frame)
MEMORY = 6e9                                  # bytes of bands kept at most (or a quarter of what is free, if less)

SLOW_S = 8.0
SLOW_LOG = os.path.join(os.environ.get("LOCALAPPDATA", os.path.expanduser("~")), "JhouLab", "ribbon_timing.log")


class RibbonTiles:
    def __init__(self, tiles):
        self.tiles, self.sia, self.stack = tiles, tiles.sia, tiles.stack        # (tiles: the view's FrameTiles)
        self.W, self.H = tiles.W, tiles.H
        self.cond = threading.Condition()
        self.bands = OrderedDict()                           # (id, level) -> (first column, first row, picture), least recently used first
        self.wanted, self.busy, self.closed, self.threads = [], set(), False, 0
        self.since = {}                                      # (id, level) -> when it was first asked for (time.monotonic)
        self.last_done = 0.0                                 # when a band last came in
        self.local = threading.local()                       # .read: when the frame being worked on had been read
        import neuroinfo_stack as ns
        free = ns.available_memory()
        self.memory = min(MEMORY, free / 4) if free else MEMORY
        self.big = threading.Semaphore(WORKERS if free and free >= ROOMY else 1)
        self.cores = max(1, (os.cpu_count() or 4) // WORKERS)
        self.sia.view.routes[("POST", "/ribbon/want")] = self.want
        self.sia.view.routes[("GET", "/ribbon/tile")] = self.tile

    def close(self):
        with self.cond:
            self.closed, self.wanted = True, []
            self.bands.clear()
            self.cond.notify_all()

    def _size(self, level):
        return -(-self.W // 2 ** level), -(-self.H // 2 ** level)

    def _reach(self, key):
        """(under the lock) How far the band in hand reaches (s0, t0, s1, t1), or None."""
        band = self.bands.get(key)
        if band is None:
            return None
        (c, r, img), k = band, 2 ** key[1]
        return c * k / self.W, r * k / self.H, min(1.0, (c + img.shape[1]) * k / self.W), min(1.0, (r + img.shape[0]) * k / self.H)

    def _has(self, key, part):
        return self._covers(self._reach(key), part)

    @staticmethod
    def _covers(got, part):
        return got is not None and all(g <= p + 1e-9 for g, p in zip(got[:2], part[:2])) and all(g >= p - 1e-9 for g, p in zip(got[2:], part[2:]))

    def _finer(self, key, part):
        """(under the lock) A finer band in hand that this one can be made from: (its level, first column and row of the band to make,
        the finer pixels it is made of), or None. Only whole tiles of the band to make: the page keeps each as it first came."""
        sid, level = key
        for fine in range(level - 1, -1, -1):
            band = self.bands.get((sid, fine))
            if band is None:
                continue
            (c, r, img), k = band, 2 ** (level - fine)
            fw, fh = self._size(fine)
            step = TILE * k                                  # (a tile of the band to make, in the finer one's pixels)
            c0, r0, c1, r1 = -(-c // step) * step, -(-r // step) * step, c + img.shape[1], r + img.shape[0]
            c1, r1 = c1 if c1 >= fw else c1 // step * step, r1 if r1 >= fh else r1 // step * step
            if c1 <= c0 or r1 <= r0:
                continue
            full = 2 ** fine
            reach = c0 * full / self.W, r0 * full / self.H, min(1.0, c1 * full / self.W), min(1.0, r1 * full / self.H)
            if self._covers(reach, part):
                self.bands.move_to_end((sid, fine))
                return fine, c0 // k, r0 // k, img[r0 - r:r1 - r, c0 - c:c1 - c]
        return None

    def want(self, query, data):
        data = data or {}
        try:
            level = int(data["level"])
            items = [(str(i), tuple(min(1.0, max(0.0, float(q))) for q in part)) for i, *part in data["items"]]
        except (KeyError, TypeError, ValueError):
            return {"error": "bad request"}
        if not 0 <= level <= COARSEST:
            return {"error": "bad level"}
        items = [(i, p) for i, p in items if i.isdigit() and int(i) < len(self.tiles.boxes) and len(p) == 4 and p[2] > p[0] and p[3] > p[1]]
        ready = []
        with self.cond:
            if self.closed:
                return {"ready": []}
            self.wanted = []
            for i, part in items:
                if self._has((i, level), part):
                    self.bands.move_to_end((i, level))
                    ready.append([i, *self._reach((i, level))])
                else:
                    self.wanted.append((i, level, part))
            now = time.monotonic()                           # (page_ms: how long the page had lacked them when it asked)
            late = now - min(max(float(data.get("page_ms") or 0), 0), 6e5) / 1000
            self.since = {j[:2]: self.since.get(j[:2], late) for j in self.wanted} | {k: self.since[k] for k in self.busy if k in self.since}
            self.wanted.sort(key=lambda j: self._finer(j[:2], j[2]) is None)        # (first those that take no reading)
            while self.wanted and self.threads < WORKERS:
                self.threads += 1
                threading.Thread(target=self._work, daemon=True, name="ribbon-tiles").start()
            self.cond.notify_all()
        return {"ready": ready}

    def _work(self):
        while True:
            with self.cond:
                job = None
                while job is None:
                    if self.closed:
                        self.threads -= 1
                        return
                    job = next((w for w in self.wanted if w[:2] not in self.busy), None)
                    if job is None:
                        self.cond.wait()
                self.wanted.remove(job)
                sid, level, part = job
                if self._has((sid, level), part):
                    continue
                self.busy.add((sid, level))
                small = (sid, COARSEST) in self.bands          # (its small copy is in hand)
                finer = self._finer((sid, level), part)
                old = self.bands.get((sid, level))
            band = copy = None
            began, self.local.read = time.monotonic(), None
            try:
                if finer is not None:
                    band = finer[1], finer[2], self._shrunk(finer[3], finer[0], level)
                else:
                    band, copy = self._read(int(sid), level, part, not small, old)
            except Exception as e:                           # (that ribbon stays as it was)
                print(f"ribbon_tiles: frame {sid} at 1/{2 ** level}: {e}", flush=True)
            with self.cond:
                self.busy.discard((sid, level))
                asked, before, self.last_done = self.since.pop((sid, level), began), self.last_done, time.monotonic()
                if band is not None and not self.closed:
                    self._keep((sid, level), band)
                reach = self._reach((sid, level))
                self.cond.notify_all()
            if not self.closed:
                ok = band is not None and reach is not None
                self.sia.view._broadcast({"kind": "ribbon_ready", "id": sid, "level": level, "ok": ok, "part": reach if ok else None})
            # (since it was asked for, or since the one before came in: a long queue that moves is not slow)
            if self.last_done - max(asked, before) > SLOW_S:
                self._note_slow(sid, level, asked, began, self.local.read, time.monotonic())
            if copy is not None:                             # (after the band: nobody waits for this one)
                self._keep_copy(sid, copy)
            band = copy = finer = old = None                       # (not held while waiting for the next)

    def _stage(self, frame, stage):
        self.sia.view._broadcast({"kind": "ribbon_stage", "id": str(frame), "stage": stage})

    def _note_slow(self, sid, level, asked, began, read, done):
        line = (f"{time.strftime('%Y-%m-%d %H:%M:%S')}  frame {sid} at 1/{2 ** level}: {done - asked:.1f} s after it was wanted (waited "
                f"{began - asked:.1f}, " + (f"read {read - began:.1f}, decoded {done - read:.1f})" if read else f"worked {done - began:.1f})"))
        print("ribbon_tiles: slow: " + line, flush=True)
        try:
            os.makedirs(os.path.dirname(SLOW_LOG), exist_ok=True)
            with open(SLOW_LOG, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass

    def _keep(self, key, band):
        """(under the lock) Keep a band, the oldest going when there are too many. The small copies have half of the room at most, and
        what they use is taken from the others'."""
        self.bands.pop(key, None)
        self.bands[key] = band
        room = self.memory / 2
        for small in (True, False):
            keys = [k for k in self.bands if (k[1] == COARSEST) == small]
            total = sum(self.bands[k][2].nbytes for k in keys)
            for k in keys[:-1]:
                if total <= room:
                    break
                total -= self.bands.pop(k)[2].nbytes
            room = self.memory - total

    def _keep_copy(self, sid, copy):
        """Keep a frame's small copy: copy() makes it."""
        key = (sid, COARSEST)
        try:
            img = copy()
        except Exception as e:                               # (the whole view stays as it was there)
            print(f"ribbon_tiles: frame {sid}, small copy: {e}", flush=True)
            return
        with self.cond:
            if self.closed:
                return
            self._keep(key, (0, 0, img))
            reach = self._reach(key)
        self.sia.view._broadcast({"kind": "ribbon_ready", "id": sid, "level": COARSEST, "ok": True, "part": reach})

    @staticmethod
    def _shrunk(img, level, to=COARSEST):
        """A frame, or a part of whole tiles, at 1/2**level brought to a coarser level (each pixel the mean of those it covers)."""
        import cv2
        k = 2 ** (to - level)
        h, w = img.shape[:2]
        H, W = -(-h // k), -(-w // k)
        out = []
        for c in range(img.shape[2]):
            full = cv2.copyMakeBorder(np.ascontiguousarray(img[..., c]), 0, H * k - h, 0, W * k - w, cv2.BORDER_REPLICATE)
            out.append(cv2.resize(full, (W, H), interpolation=cv2.INTER_AREA))
        return np.stack(out, -1)

    def _read(self, frame, level, part, want_copy, old=None):
        """((first column, first row, the band's picture at 1/2**level), what makes the frame's small copy, or None). old: the band in
        hand that doesn't reach far enough: at full size (bands no taller than the view and a margin) only the rows it lacks are
        decoded, when the view has moved up or down."""
        import imagecodecs
        import neuroinfo_stack as ns
        w, h = self._size(level)
        a, t0, b, t1 = part
        px, margin = self.stack.pixel_um * 2 ** level, MARGIN_UM.get(level)
        c0, c1 = 0, w
        if margin is not None:
            c0 = max(0, int(a * self.W / 2 ** level - margin / px))
            c1 = min(w, int(b * self.W / 2 ** level + margin / px) + 1)
            c0, c1 = c0 // TILE * TILE, min(w, -(-c1 // TILE) * TILE)       # (whole tiles: the page keeps each as it first came)
        self._stage(frame, "read")
        stream, _ = cd.read_stream(self.stack.jpx_path, self.tiles.boxes[frame], 0)
        self.local.read = time.monotonic()
        self._stage(frame, "decode")
        if level >= 2:
            img = self._deep(ns.reduced_as_blocks(imagecodecs.jpeg2k_decode(stream, skipres=level, numthreads=self.cores), level))
            return (c0, 0, np.ascontiguousarray(img[:, c0:c1])), (lambda: self._shrunk(img, level)) if want_copy and level < COARSEST else None
        with self.big:
            if level == 0:
                mods = ns.rasterio_modules()                 # (decodes only the band)
                if mods is not None:
                    r0 = max(0, int(t0 * h - margin / px)) // TILE * TILE
                    r1 = min(h, -(-int(t1 * h + margin / px + 1) // TILE) * TILE)
                    rows = [(r0, r1)]
                    if old is not None:
                        oc, o0, img = old
                        o1 = o0 + img.shape[0]
                        if oc <= a * w and oc + img.shape[1] >= min(w, b * w) and o0 <= r1 and o1 >= r0:       # (it can be added to)
                            c0, c1 = oc, oc + img.shape[1]
                            r0, r1, rows = min(r0, o0), max(r1, o1), [(r, q) for r, q in ((r0, o0), (o1, r1)) if q > r]
                        else:
                            old = None
                    try:
                        with mods[0](stream) as mf, mf.open() as ds:
                            got = [(r, np.moveaxis(ds.read(window=mods[1](c0, r, c1 - c0, q - r)), 0, -1)) for r, q in rows]
                        if old is not None:
                            got.append((old[1], old[2]))
                        band = np.ascontiguousarray(np.concatenate([p for _, p in sorted(got, key=lambda g: g[0])]))
                        return (c0, r0, band), (lambda: np.ascontiguousarray(self._deep(ns.reduced_as_blocks(
                            imagecodecs.jpeg2k_decode(stream, skipres=COARSEST, numthreads=self.cores), COARSEST)))) if want_copy else None
                    except Exception as e:
                        print(f"ribbon_tiles: frame {frame} read whole instead ({e})", flush=True)
            img = self._deep(imagecodecs.jpeg2k_decode(stream, skipres=level, numthreads=self.cores))
            # (a little more than the band, as reduced_as_blocks looks at the pixels beside)
            e0 = max(0, c0 - 2)
            near = ns.reduced_as_blocks(np.ascontiguousarray(img[:, e0:c1 + 2]), level)
            small = self._shrunk(img, level) if want_copy else None      # (made here: img is too big to hold on to)
            return (c0, 0, np.ascontiguousarray(near[:, c0 - e0:c1 - e0])), (lambda: small) if want_copy else None

    @staticmethod
    def _deep(img):
        return img[..., None] if img.ndim == 2 else img

    def tile(self, query, data):
        import cv2
        try:
            sid, level, x, y = str(query["id"]), int(query["level"]), int(query["x"]), int(query["y"])
        except (KeyError, ValueError):
            return b"", "text/plain", 400
        with self.cond:
            band = self.bands.get((sid, level))
        if band is None or x < 0 or y < 0 or self.sia.colorize is None:
            return b"", "text/plain", 404
        c0, r0, img = band
        w, h = self._size(level)
        x0, x1, y0, y1 = x * TILE, min(w, (x + 1) * TILE), y * TILE, min(h, (y + 1) * TILE)
        if x1 <= x0 or y1 <= y0 or x0 < c0 or x1 > c0 + img.shape[1] or y0 < r0 or y1 > r0 + img.shape[0]:
            return b"", "text/plain", 404
        crop = img[y0 - r0:y1 - r0, x0 - c0:x1 - c0]
        out = np.dstack([np.clip(self.sia.colorize_of(int(sid))(crop) * 255, 0, 255), np.where(crop.max(axis=2) > 0, 255, 0)]).astype(np.uint8)
        ok, enc = cv2.imencode(".png", cv2.cvtColor(out, cv2.COLOR_RGBA2BGRA), [cv2.IMWRITE_PNG_COMPRESSION, 1])
        return enc.tobytes(), "image/png", 200

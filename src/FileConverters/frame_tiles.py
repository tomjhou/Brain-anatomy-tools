#!/usr/bin/env python3
"""
frame_tiles.py

The normal 2D view sharpens as you zoom: tiles of a section's JPX frame, all channels, coloured as its picture is
(the StackInAtlas's colorize). Only the start window's Step 6 has them (its 2D picture is the JPX frame itself).

  GET /frame/info               {"available", "w", "h", "tile"}: the frame's full size in pixels, the tile size
  GET /frame/tile?id&level&x&y  a TILE-pixel tile at level L (the full frame shrunk 2**L times), PNG; or 202 while the
                                frame is being read (it is then read): the page waits for the event below
  events                        {"kind": "frame_ready", "id"}: a frame is in; its waiting tiles can be asked again

A frame is read only when a tile of it is asked for, i.e. when the view is zoomed in past the section's picture:
levels 2 and up come from the frame at quarter size (a partial read: a fraction of the file), levels 0 and 1 from the
full frame (G3: 54 MB read, 1.1 GB decoded). The last QUARTER_KEEP quarter-size and FULL_KEEP full frames are kept;
reads go one at a time, the newest request first (scanning through sections does not queue up reads).
"""
import json
import math
import threading
import time
from collections import OrderedDict

import numpy as np

import cell_detect as cd

TILE = 512
QUARTER_SKIP = 2            # levels >= this come from the frame read at 1/2**QUARTER_SKIP
QUARTER_KEEP = 3
FULL_KEEP = 1
TILE_CACHE = 256


class FrameTiles:
    def __init__(self, sia, frame_boxes):
        self.sia = sia
        self.stack = sia.stack
        self.jpx = self.stack.jpx_path
        self.boxes = frame_boxes
        self.W, self.H = int(self.stack.canvas_w), int(self.stack.canvas_h)
        self.lock = threading.Lock()
        self.cache = {0: OrderedDict(), QUARTER_SKIP: OrderedDict()}     # skip -> {id: decoded frame}, oldest first
        self.loading = None                              # (id, skip) being read
        self.wanted = OrderedDict()                      # (id, skip) waiting to be read, newest last
        self.event = threading.Event()
        self.pngs = OrderedDict()
        self.closed = False
        threading.Thread(target=self._reader, daemon=True, name="frame-tiles").start()
        sia.view.routes[("GET", "/frame/info")] = self.info
        sia.view.routes[("GET", "/frame/tile")] = self.tile
        import ribbon_tiles                              # (the sagittal view's, from the same frames)
        self.ribbons = ribbon_tiles.RibbonTiles(self)

    def info(self, query, data):
        return {"available": True, "w": self.W, "h": self.H, "tile": TILE}

    # ---- reading frames (one at a time, newest request first) ---------------------------------------------------------
    def _frame(self, sid, skip):
        with self.lock:
            img = self.cache[skip].get(sid)
            if img is not None:
                self.cache[skip].move_to_end(sid)
                return img
            if self.loading != (sid, skip):
                self.wanted.pop((sid, skip), None)
                self.wanted[(sid, skip)] = time.time()
                self.event.set()
        return None

    def close(self):
        """The view is closed: the decoded frames go, and the reading thread ends."""
        self.closed = True
        self.ribbons.close()
        with self.lock:
            self.wanted.clear()
            for c in self.cache.values():
                c.clear()
            self.pngs.clear()
        self.event.set()

    def _reader(self):
        while not self.closed:
            self.event.wait()
            if self.closed:
                return
            with self.lock:
                if not self.wanted:
                    self.event.clear()
                    continue
                key, _t = self.wanted.popitem(last=True)         # (the newest: where the view is now)
                self.loading = key
            sid, skip = key
            img = None
            try:
                img = self._read(int(sid), skip)
            except Exception as e:                           # (a frame that cannot be read: its tiles say so)
                print(f"frame_tiles: frame {sid} at 1/{2 ** skip}: {e}", flush=True)
            with self.lock:
                self.loading = None
                if img is not None:
                    c = self.cache[skip]
                    c[sid] = img
                    while len(c) > (FULL_KEEP if skip == 0 else QUARTER_KEEP):
                        c.popitem(last=False)
            self.sia.view._broadcast({"kind": "frame_ready", "id": sid, "ok": img is not None})

    def _read(self, frame, skip):
        import imagecodecs
        import neuroinfo_stack as ns
        box = self.boxes[frame]
        if skip == 0:
            stream, _ = cd.read_stream(self.jpx, box, 0)          # (all of it: one large read)
            return cd.decode(stream, 0)
        f = ns._Frame(source=(self.jpx, box))                   # (only what the reduced picture needs)
        try:
            img = imagecodecs.jpeg2k_decode(f._stream(skip=skip), skipres=skip, numthreads=0)
        except Exception:
            img = imagecodecs.jpeg2k_decode(f._stream(skip=skip, truncate=False), skipres=skip, numthreads=0)
        return ns.reduced_as_blocks(img, skip)                  # (as decoded it sat (2**skip - 1) / 2 px right and down)

    # ---- tiles -----------------------------------------------------------------------------------------------------
    def tile(self, query, data):
        import cv2
        try:
            sid, L, x, y = str(query["id"]), int(query["level"]), int(query["x"]), int(query["y"])
        except (KeyError, ValueError):
            return b"", "text/plain", 400
        if not sid.isdigit() or int(sid) >= len(self.boxes) or not 0 <= L <= 12 or x < 0 or y < 0:
            return b"", "text/plain", 404
        key = (sid, L, x, y, str(query.get("g", "")))      # (g: the Channels window's levels they were coloured by)
        with self.lock:
            png = self.pngs.pop(key, None)
            if png is not None:
                self.pngs[key] = png
        if png is not None:
            return png, "image/png", 200
        if self.sia.colorize is None:
            return b"", "text/plain", 404
        skip = 0 if L < QUARTER_SKIP else QUARTER_SKIP
        with self.lock:
            if skip and sid in self.cache[0]:                 # (the full frame is in already: it serves these levels too)
                skip = 0
        img = self._frame(sid, skip)
        if img is None:
            return json.dumps({"loading": True}).encode(), "application/json", 202
        if img.ndim == 2:
            img = img[..., None]
        span = TILE * 2 ** L                                  # (full-size pixels per tile side)
        k = 2 ** skip                                         # (full-size pixels per pixel of the frame read)
        x0, y0 = x * span // k, y * span // k
        x1, y1 = min(img.shape[1], (x + 1) * span // k), min(img.shape[0], (y + 1) * span // k)
        if x1 <= x0 or y1 <= y0:
            return b"", "text/plain", 404
        crop = img[y0:y1, x0:x1]
        f = 2 ** (L - skip)                                   # (shrink from the frame read to this level)
        if f > 1:
            w, h = max(1, -(-(x1 - x0) // f)), max(1, -(-(y1 - y0) // f))
            crop = np.dstack([cv2.resize(np.ascontiguousarray(crop[..., c]), (w, h), interpolation=cv2.INTER_AREA)
                              for c in range(crop.shape[2])])
        rgb = np.clip(self.sia.colorize_of(int(sid))(crop) * 255, 0, 255).astype(np.uint8)
        alpha = np.where(crop.max(axis=2) > 0, 255, 0).astype(np.uint8)   # (outside the tissue: the frame's zeros)
        ok, enc = cv2.imencode(".png", cv2.cvtColor(np.dstack([rgb, alpha]), cv2.COLOR_RGBA2BGRA),
                               [cv2.IMWRITE_PNG_COMPRESSION, 1])
        png = enc.tobytes()
        with self.lock:
            self.pngs[key] = png
            while len(self.pngs) > TILE_CACHE:
                self.pngs.popitem(last=False)
        return png, "image/png", 200

#!/usr/bin/env python3
"""
detect_session.py

Cell detection for Step 6's page: the page's "Cell detection" panel talks to a DetectionSession through atlas_view3d's
routes; the finding itself is cell_detect's. Only the start window's Step 6 has one (it shows a JPX's own frames, which
is what is searched).

  POST /detect              {"op": "state"}                         -> the state (below)
                            {"op": "preview", "id", "params"}       preview: the section's cells with these settings
                            {"op": "run", "params"}                 every section, in the background
                            {"op": "cancel"}
                            {"op": "export", "file", "marker"}      the run's cells as NeuroInfo's _points.csv, beside the JPX
  GET  /detect/tile         ?id&gen&channel&level&x&y: a TILE-pixel tile of the previewed section's channel at level L
                            (the decoded frame shrunk 2**L times): the detail the 2D panel shows over the picture
  GET  /detect/results.json every finished section's cells (for a page opened or reloaded during or after a run)
  events                    {"kind": "detect", "state": ...} on every change; {"kind": "detect_cells", "id", "cells",
                            "preview"}: a section's cells, as [s, t, diameter um] (texture units) and atlas [x, y, z]

Preview: the section is read and decoded once per size (kept: about 1.1 GB at full size), its signal once per channel
and surroundings, its peaks and their pixels (cell_detect.prepare_basins) once per smallest-cell size, for thresholds
down to FLOOR_FRACTION of the one asked for; a threshold or size change then takes milliseconds (cells_at). A
threshold below that floor prepares again, once. The run reads, decodes and finds in three threads, a section in each, so it goes at the pace of
the slowest step rather than their sum (FINDERS sections are searched at once: that step is the slowest).
"""
import csv
import io
import math
import os
import queue
import threading
import time
from pathlib import Path

import numpy as np

import cell_detect as cd

TILE = 512                   # the 2D panel's detail tiles: pixels per side
TILE_CACHE = 256             # tiles kept here (PNG bytes, a few hundred KB each)
HIST_BINS = 128             # the black / white sliders' histogram: bars
# the lowest threshold allowed, for 16-bit pictures (scaled to the bit depth: 4 for 8 bits). Below it nearly all tissue
# counts (G3 section 131 in EGFP: half the tissue is 474 above its surroundings; at 1000, 60 000 speckle "cells" and 19
# M pixels to prepare; at 300, 83 M pixels, 40 s, 0.8 GB), while real cells take 3000 or more
MIN_THRESHOLD_16BIT = 1000
FLOOR_FRACTION = 0.4         # a preview prepares the cells of thresholds down to this fraction of the one asked for
FINDERS = 2                  # sections being searched at once in a run (each holds its decoded frame: 1.1 GB at full size for G3)
MIDLINE_UM = 5700.0          # NeuroInfo's _points.csv: atlas x above this is the left hemisphere (checked on G3's files)
# seconds per section by size (0 full, 1 half) for estimates before anything was measured (G3 over the lab's network drive)
# (both sizes read the whole frame: the read is the same; only decoding and finding are quicker at half size)
DEFAULT_TIMES = {0: {"read": 7.0, "decode": 7.5, "find": 11.5}, 1: {"read": 7.0, "decode": 2.8, "find": 3.5}}


class DetectionSession:
    @property
    def reg(self):
        """The registration now shown (the page's Load transforms can replace it)."""
        return self.sia.reg

    def _new_registration(self, reg):
        """Other transforms were loaded: the cells found so far are placed in the atlas by them (the page asks for them again)."""
        with self.lock:
            for sid, cells in self.results.items():
                n = self.sections[sid][1]
                u, v = cells["u"] + 0.5, cells["v"] + 0.5
                cells["atlas"] = reg.frame_to_atlas(n, np.column_stack([u, v])) if len(u) else np.zeros((0, 3))

    def __init__(self, sia, frame_boxes):
        self.sia = sia
        self.stack = sia.stack
        self.view = sia.view
        self.jpx = self.stack.jpx_path
        self.boxes = frame_boxes
        self.px = float(self.stack.pixel_um)
        self.W, self.H = int(self.stack.canvas_w), int(self.stack.canvas_h)
        # the sections in the 3D view that have a frame: id -> (section, registration number)
        self.sections = {}
        for sec in self.stack.sections:
            n = sia.section_number(sec)
            if sec.frame is not None and sec.frame >= 0 and n in self.reg.sections and sec.frame < len(frame_boxes):
                self.sections[str(sec.frame)] = (sec, n)
        self.order = sorted(self.sections, key=lambda i: self.sections[i][1])
        self.lock = threading.RLock()
        sia.registration_listeners.append(self._new_registration)
        self.times = {0: {}, 1: {}}            # measured seconds per section: read / decode / find
        # preview
        self.pv = {"id": None, "skip": None, "img": None, "key_sig": None, "sig": None, "key_pk": None, "peaks": None,
                   "cells": None, "busy": False, "error": "", "levels": None, "gen": 0, "dims": None, "display": {},
                   "basins": None, "stage": None, "stage_t": 0.0, "sig_gen": 0}
        self.tile_cache = {}                   # (gen, channel, level, x, y) -> PNG bytes, oldest first
        self.pv_request = None
        self.pv_event = threading.Event()
        threading.Thread(target=self._preview_worker, daemon=True, name="detect-preview").start()
        # run
        self.run = {"running": False, "done": 0, "total": 0, "cells": 0, "started": 0.0, "error": "", "params": None,
                    "finished": False, "eta": None}
        self.results = {}                      # id -> dict of arrays (cell_detect) + "atlas" (n x 3)
        self.cancel_flag = threading.Event()
        self.saved_to = ""
        self.export_folder = Path(self.jpx).parent         # (where exports go)
        sia.view.routes[("POST", "/detect")] = self.handle
        sia.view.routes[("GET", "/detect/tile")] = self.tile_png
        sia.view.routes[("GET", "/detect/results.json")] = self.results_json

    # ---- state ---------------------------------------------------------------------------------------------------
    def estimate(self, skip):
        """Seconds for every section at this size: the pipeline goes at its slowest step."""
        d = dict(DEFAULT_TIMES[skip])
        other = 1 - skip
        for k in ("decode", "find"):
            if k in self.times[skip]:
                d[k] = self.times[skip][k]
            elif k in self.times[other]:        # scale the other size's measurement (same computer)
                d[k] = DEFAULT_TIMES[skip][k] * self.times[other][k] / DEFAULT_TIMES[other][k]
        reads = [self.times[k]["read"] for k in (skip, other) if "read" in self.times[k]]
        if reads:                               # (the same whole frame at either size: the same drive's time)
            d["read"] = reads[0]
        n = len(self.order)
        pace = max(d["read"], d["decode"], d["find"] / FINDERS)
        return round(n * pace + d["read"] + d["decode"] + d["find"])

    def state(self):
        with self.lock:
            pv = self.pv
            run = dict(self.run)
            if run["running"] and run["done"]:
                per = (time.time() - run["started"]) / run["done"]
                run["eta"] = round(per * (run["total"] - run["done"]))
            return {
                "available": True,
                "sections": len(self.order),
                "channels": [{"name": c.name, "color": list(c.color)} for c in self.stack.channel_info] or
                            [{"name": f"channel {i + 1}", "color": [255, 255, 255]} for i in range(self.stack.channels)],
                "bits": int(getattr(self.stack, "bit_depth", 16) or 16),
                "frame": {"w": self.W, "h": self.H, "pixel_um": self.px},
                "sizes": [{"skip": k, "label": "Full size" if k == 0 else "Half size", "pixel_um": self.px * 2 ** k,
                           "estimate_s": self.estimate(k), "measured": bool(self.times[k])} for k in (0, 1)],
                "preview": {"id": pv["id"], "skip": pv["skip"], "busy": pv["busy"], "error": pv["error"],
                            "stage": pv["stage"] if pv["busy"] else None,       # (what it is doing, for how long so far)
                            "stage_s": round(time.time() - pv["stage_t"], 1) if pv["busy"] and pv["stage"] else 0,
                            "cells": None if pv["cells"] is None else int(len(pv["cells"]["u"])), "levels": pv["levels"],
                            "gen": pv["gen"], "dims": pv["dims"], "tile": TILE,
                            "sig_gen": pv["sig_gen"] if pv["sig"] is not None else 0,      # (the signal's tiles: show=signal)
                            "sig_channel": pv["key_sig"][0] if pv["key_sig"] else None},
                "run": run,
                "results": {"sections": len(self.results), "cells": int(sum(len(r["u"]) for r in self.results.values()))},
                "saved_to": self.saved_to,
                "times": {str(k): {s: round(v, 1) for s, v in t.items()} for k, t in self.times.items()},   # (seconds per step)
                "default_file": f"{Path(self.jpx).stem} cells_points.csv",
                "min_threshold": self.min_threshold(),
            }

    def _tell(self):
        self.view._broadcast({"kind": "detect", "state": self.state()})

    # ---- requests --------------------------------------------------------------------------------------------------
    def min_threshold(self):
        bits = int(getattr(self.stack, "bit_depth", 16) or 16)
        return max(1, round(MIN_THRESHOLD_16BIT * 2 ** (bits - 16)))

    def params_of(self, data):
        """The page's settings, the threshold no lower than min_threshold."""
        p = cd.Params.from_dict(data.get("params"))
        p.threshold = max(float(self.min_threshold()), p.threshold)
        return p

    def handle(self, query, data):
        op = data.get("op", "state")
        if op == "preview":
            sid = str(data.get("id"))
            if sid not in self.sections:
                return {"error": "this section has no frame in the JPX to search"}
            with self.lock:
                self.pv_request = (sid, self.params_of(data))
                self.pv.update(busy=True, error="")      # (said in this reply: the worker's own news may arrive before it)
            self.pv_event.set()
        elif op == "histogram":
            return self.histogram(data)
        elif op == "run":
            self.start_run(self.params_of(data))
        elif op == "cancel":
            self.cancel_flag.set()
        elif op == "export":
            try:
                self.export(data.get("file") or self.state()["default_file"], data.get("marker") or "Marker 1",
                            overwrite=bool(data.get("overwrite")))
            except FileExistsError as e:
                return dict(self.state(), exists=str(e))
            except (OSError, ValueError) as e:
                return dict(self.state(), error=f"Could not save: {e}")
        return self.state()

    # ---- preview (one worker thread: the newest request wins) ------------------------------------------------------
    def _preview_worker(self):
        while True:
            self.pv_event.wait()
            self.pv_event.clear()
            with self.lock:
                req, self.pv_request = self.pv_request, None
            if req is None:
                continue
            try:
                self._preview(*req)
            except MemoryError:
                with self.lock:
                    self.pv.update(busy=False, error="Not enough memory for this section at this size: try half size.", img=None, sig=None)
                self._tell()
            except Exception as e:
                with self.lock:
                    self.pv.update(busy=False, error=f"{type(e).__name__}: {e}")
                self._tell()

    def _stage(self, text):
        """The preview's present step, told to the page (the first preview of a section takes many seconds: it says why)."""
        with self.lock:
            self.pv.update(stage=text, stage_t=time.time())
        self._tell()

    def _superseded(self):
        return self.pv_request is not None

    def _preview(self, sid, p):
        sec, n = self.sections[sid]
        pv = self.pv
        with self.lock:
            pv.update(busy=True, error="", stage=None)
        self._tell()
        size = "full" if p.skip == 0 else "half"
        if pv["id"] != sid or pv["skip"] != p.skip or pv["img"] is None:
            with self.lock:
                pv.update(id=sid, skip=p.skip, img=None, sig=None, peaks=None, basins=None, cells=None, key_sig=None, key_pk=None, levels=None,
                          dims=None, display={})
                self.tile_cache.clear()
            self._stage("Reading the section's picture from the JPX (the whole frame: slow over a network drive)")
            t0 = time.time()
            stream, frame = cd.read_stream(self.jpx, self.boxes[sec.frame], p.skip)
            t1 = time.time()
            self._stage(f"Decoding the picture at {size} size")
            img = cd.decode(stream, p.skip, frame)
            del stream
            t2 = time.time()
            with self.lock:
                pv.update(img=img, gen=pv["gen"] + 1, dims=[int(img.shape[1]), int(img.shape[0])])
                self.times[p.skip].update(read=t1 - t0, decode=t2 - t1)
            self._tell()                       # (the page can show the section's tiles while its cells are found)
            if self._superseded():
                return
        img, px = pv["img"], self.px * 2 ** p.skip
        key_sig = (p.channel, p.background_um, p.smooth_um)
        tf = time.time()
        if pv["key_sig"] != key_sig:
            self._stage("Measuring each pixel against its surroundings (done again only when the channel, surroundings or "
                        "smoothing change)")
            ch = cd.channel_of(img, p.channel)
            sig = cd.signal_image(ch, px, p)
            tissue = ch[::8, ::8]
            tissue = tissue[tissue > 0]
            lv = [float(np.percentile(tissue, 1)), float(np.percentile(tissue, 99.9))] if tissue.size else [0.0, 65535.0]
            s_t = sig[::8, ::8]
            in_tissue = s_t[ch[::8, ::8] > 0]          # (the signal over the tissue, zeros too: what its picture shows)
            s_t = s_t[s_t > 0]
            with self.lock:
                pv.update(sig=sig, key_sig=key_sig, key_pk=None, peaks=None, basins=None, sig_gen=pv["sig_gen"] + 1,
                          levels={"display": lv, "signal_max": float(np.percentile(s_t, 99.99)) if s_t.size else 65535.0,
                                  "signal_white": max(1.0, float(np.percentile(in_tissue, 99.5))) if in_tissue.size else 65535.0})
            if self._superseded():
                return
        if pv["key_pk"] != p.min_um:
            self._stage("Finding the bright spots (done again only when the smallest cell size changes)")
            peaks = cd.find_peaks(pv["sig"], px, p.min_um)
            with self.lock:
                pv.update(peaks=peaks, key_pk=p.min_um, basins=None)
            if self._superseded():
                return
        B = pv.get("basins")
        if B is None or p.threshold < B.floor:            # (prepared once, for thresholds down to a floor below this one)
            self._stage("Preparing the cells for this brightness and lower ones (after this, brightness and diameter "
                        "changes show at once)")
            try:                                          # (stops as soon as a newer request is waiting: see _superseded)
                B = cd.prepare_basins(pv["sig"], px, p.min_um, max(self.min_threshold(), p.threshold * FLOOR_FRACTION), pv["peaks"],
                                      should_stop=self._superseded)
            except cd.Stopped:
                return
            with self.lock:
                pv["basins"] = B
            if self._superseded():
                return
        cells = cd.cells_at(B, px, p, scale=2 ** p.skip)     # (milliseconds: any threshold or size above the floor)
        if self._superseded():                            # (outdated already: a low threshold's many cells are not sent)
            return
        with self.lock:
            if not self.times[p.skip].get("find") or key_sig != pv.get("timed_key"):
                self.times[p.skip]["find"] = time.time() - tf + 4.0     # (+ the run's channel means and atlas positions)
                pv["timed_key"] = key_sig
            pv.update(cells=cells, busy=False, stage=None)
        self.view._broadcast({"kind": "detect_cells", "id": sid, "preview": True, "cells": self._cells_message(cells, n),
                              "params": {"channel": p.channel, "threshold": p.threshold, "min_um": p.min_um, "max_um": p.max_um}})
        self._tell()

    def _cells_message(self, cells, n):
        """[[s, t, diameter um], ...] in the section's texture units, and their atlas positions (rounded)."""
        u, v = cells["u"] + 0.5, cells["v"] + 0.5
        st = np.column_stack([u / self.W, v / self.H, cells["diameter_um"]])
        atlas = self.reg.frame_to_atlas(n, np.column_stack([u, v])) if len(u) else np.zeros((0, 3))
        return {"st": np.round(st, 6).tolist(), "atlas": np.round(atlas, 1).tolist()}

    def tile_png(self, query, data):
        """One tile of the previewed section's channel, as an RGBA PNG (transparent outside the tissue): TILE x TILE pixels
        at level L (the decoded frame shrunk 2**L times; edge tiles smaller), tile (x, y) counted from the top left. The
        page asks only for tiles it does not have, and keeps them; tiles made here are kept too (TILE_CACHE). `gen` names
        the decoded frame: a tile of an older one is refused."""
        import cv2
        with self.lock:
            pv = dict(self.pv)
        try:
            gen, channel, L, x, y = (int(query.get(k, -1)) for k in ("gen", "channel", "level", "x", "y"))
        except ValueError:
            return b"", "text/plain", 400
        if pv["img"] is None or pv["id"] != query.get("id") or gen != pv["gen"] or not 0 <= L <= 12 or x < 0 or y < 0:
            return b"", "text/plain", 404
        # show=signal: the brightness above the surroundings (what the threshold is compared with), as the preview has it
        # for its channel and settings; `sg` names that signal (a tile of an older one is refused)
        signal = query.get("show") == "signal"
        if signal and (pv["sig"] is None or not pv["key_sig"] or pv["key_sig"][0] != channel
                       or str(pv["sig_gen"]) != query.get("sg")):
            return b"", "text/plain", 404
        # lo, hi: the page's own black and white levels (the histogram's sliders); without them, the automatic ones
        try:
            own = (float(query["lo"]), float(query["hi"])) if "lo" in query and "hi" in query else None
        except ValueError:
            own = None
        key = (gen, channel, L, x, y) + (("signal", pv["sig_gen"]) if signal else ()) + (own or ())
        with self.lock:
            png = self.tile_cache.pop(key, None)
            if png is not None:
                self.tile_cache[key] = png                     # (most recently used last)
        if png is None:
            img = cd.channel_of(pv["img"], channel)
            h, w = img.shape
            f = 2 ** L
            x0, y0 = x * TILE * f, y * TILE * f
            x1, y1 = min(w, x0 + TILE * f), min(h, y0 + TILE * f)
            if x1 <= x0 or y1 <= y0:
                return b"", "text/plain", 404
            crop = img[y0:y1, x0:x1]
            size = (max(1, -(-(x1 - x0) // f)), max(1, -(-(y1 - y0) // f)))
            if f > 1:
                crop = cv2.resize(crop, size, interpolation=cv2.INTER_AREA)
            if signal:                  # (grey: black at or below the surroundings, white at signal_white above them)
                shown = pv["sig"][y0:y1, x0:x1]
                if f > 1:
                    shown = cv2.resize(shown, size, interpolation=cv2.INTER_AREA)
                lo, hi = 0.0, (pv["levels"] or {}).get("signal_white", 65535.0)
                color = (255, 255, 255)
            else:
                shown = crop
                lo, hi = self._display_levels(channel, img)
                color = self.stack.channel_info[channel].color if channel < len(self.stack.channel_info) else (255, 255, 255)
            if own:
                lo, hi = own
            g = np.clip((shown.astype(np.float32) - lo) * (255.0 / max(1.0, hi - lo)), 0, 255).astype(np.uint16)
            rgba = np.dstack([(g * c // 255).astype(np.uint8) for c in color] + [np.where(crop > 0, 255, 0).astype(np.uint8)])
            ok, enc = cv2.imencode(".png", cv2.cvtColor(rgba, cv2.COLOR_RGBA2BGRA), [cv2.IMWRITE_PNG_COMPRESSION, 1])
            png = enc.tobytes()
            with self.lock:
                if pv["gen"] == self.pv["gen"]:
                    self.tile_cache[key] = png
                    while len(self.tile_cache) > TILE_CACHE:
                        self.tile_cache.pop(next(iter(self.tile_cache)))
        return png, "image/png", 200

    def histogram(self, data):
        """The previewed section's brightness histogram over its tissue, for the page's black / white sliders:
        {"range": [x0, x1], "counts": [HIST_BINS], "auto": [black, white]} (auto: the levels used without the page's own).
        show "signal": the brightness above the surroundings (as the preview has it for this channel) instead of the
        channel itself. {"error"} if the section, frame or signal asked for is not the one held now."""
        with self.lock:
            pv = dict(self.pv)
        try:
            gen, channel = int(data.get("gen", -1)), int(data.get("channel", -1))
        except (TypeError, ValueError):
            return {"error": "bad request"}
        if pv["img"] is None or pv["id"] != str(data.get("id")) or gen != pv["gen"]:
            return {"error": "not this section"}
        img = cd.channel_of(pv["img"], channel)
        mask = img[::4, ::4] > 0
        if data.get("show") == "signal":
            if pv["sig"] is None or not pv["key_sig"] or pv["key_sig"][0] != channel:
                return {"error": "not measured yet"}
            vals = pv["sig"][::4, ::4][mask]
            auto = [0.0, float((pv["levels"] or {}).get("signal_white", 65535.0))]
        else:
            vals = img[::4, ::4][mask]
            auto = list(self._display_levels(channel, img))
        if not vals.size:
            return {"range": [0.0, 1.0], "counts": [0] * HIST_BINS, "auto": auto}
        x0 = min(float(vals.min()), auto[0])
        x1 = max(float(np.percentile(vals, 99.99)), auto[1]) * 1.25          # (room to set white above the automatic one)
        x1 = max(x1, x0 + 1.0)
        counts, _ = np.histogram(vals, bins=HIST_BINS, range=(x0, x1))
        return {"range": [x0, x1], "counts": counts.tolist(), "auto": auto}

    def _display_levels(self, channel, img):
        """The channel's brightness range on screen (1st .. 99.9th percentile of the tissue), once per decoded frame."""
        with self.lock:
            got = self.pv["display"].get(channel)
        if got is None:
            tissue = img[::8, ::8]
            tissue = tissue[tissue > 0]
            got = (float(np.percentile(tissue, 1)), float(np.percentile(tissue, 99.9))) if tissue.size else (0.0, 65535.0)
            with self.lock:
                self.pv["display"][channel] = got
        return got

    def results_json(self, query, data):
        import json
        with self.lock:
            items = list(self.results.items())
        body = {"sections": {sid: self._cells_message(r, self.sections[sid][1]) for sid, r in items}}
        return json.dumps(body).encode(), "application/json", 200

    # ---- the run -----------------------------------------------------------------------------------------------------
    def start_run(self, p):
        with self.lock:
            if self.run["running"]:
                return
            self.cancel_flag.clear()
            self.results = {}
            self.saved_to = ""
            self.run = {"running": True, "done": 0, "total": len(self.order), "cells": 0, "started": time.time(),
                        "error": "", "params": p.as_dict(), "finished": False, "eta": None}
        self.view._broadcast({"kind": "detect_clear"})
        threading.Thread(target=self._run, args=(p,), daemon=True, name="detect-run").start()
        self._tell()

    def _run(self, p):
        q_read, q_dec = queue.Queue(maxsize=1), queue.Queue(maxsize=1)
        stop = object()
        timing = {"read": [], "decode": [], "find": []}

        def reader():
            for sid in self.order:
                if self.cancel_flag.is_set():
                    break
                sec, _n = self.sections[sid]
                t = time.time()
                try:
                    item = (sid, cd.read_stream(self.jpx, self.boxes[sec.frame], p.skip), None)
                except Exception as e:
                    item = (sid, None, e)
                timing["read"].append(time.time() - t)
                q_read.put(item)
            q_read.put(stop)

        def decoder():
            while True:
                item = q_read.get()
                if item is stop or self.cancel_flag.is_set():
                    break
                sid, got, err = item
                img = None
                if err is None:
                    t = time.time()
                    try:
                        img = cd.decode(got[0], p.skip, got[1])
                    except Exception as e:
                        err = e
                    timing["decode"].append(time.time() - t)
                q_dec.put((sid, img, err))
            for _ in range(FINDERS):
                q_dec.put(stop)

        px = self.px * 2 ** p.skip
        errors = []

        def finder():
            while True:
                item = q_dec.get()
                if item is stop:
                    break
                if self.cancel_flag.is_set():
                    continue                              # (let the other threads finish their item and stop)
                sid, img, err = item
                sec, n = self.sections[sid]
                if err is None:
                    try:
                        t = time.time()
                        sig = cd.signal_image(cd.channel_of(img, p.channel), px, p)
                        cells = cd.find_cells(sig, px, p, img=img, scale=2 ** p.skip)
                        del sig
                        u, v = cells["u"] + 0.5, cells["v"] + 0.5
                        cells["atlas"] = self.reg.frame_to_atlas(n, np.column_stack([u, v])) if len(u) else np.zeros((0, 3))
                        timing["find"].append(time.time() - t)
                        with self.lock:
                            self.results[sid] = cells
                        self.view._broadcast({"kind": "detect_cells", "id": sid, "preview": False,
                                              "cells": self._cells_message(cells, n)})
                    except MemoryError:
                        err = MemoryError("not enough memory")
                    except Exception as e:
                        err = e
                del img
                with self.lock:
                    if err is not None:
                        errors.append(f"section {sec.label or n}: {err}")
                    self.run["done"] += 1
                    self.run["cells"] = int(sum(len(r["u"]) for r in self.results.values()))
                    self.run["error"] = (f"{len(errors)} section(s) failed; first: {errors[0]}" if errors else "")
                self._tell()

        # read -> decode -> find: one thread each for reading and decoding (the decoder uses every core itself), FINDERS
        # for finding (it uses one core for much of its work); each passes on one section at a time
        finders = [threading.Thread(target=finder, daemon=True, name=f"detect-find-{i}") for i in range(FINDERS)]
        threading.Thread(target=reader, daemon=True, name="detect-read").start()
        threading.Thread(target=decoder, daemon=True, name="detect-decode").start()
        for f in finders:
            f.start()
        for f in finders:
            f.join()
        with self.lock:
            for k in ("read", "decode", "find"):
                if timing[k]:
                    self.times[p.skip][k] = float(np.median(timing[k]))
            self.run.update(running=False, finished=not self.cancel_flag.is_set(), eta=None)
        self._tell()

    # ---- export: NeuroInfo's _points.csv -------------------------------------------------------------------------------
    def export(self, file_name, marker, overwrite=False):
        name = os.path.basename(str(file_name).strip())
        if not name:
            raise ValueError("no file name")
        if not name.lower().endswith(".csv"):
            name += ".csv"
        path = Path(self.export_folder) / name
        if path.exists() and not overwrite:
            raise FileExistsError(str(path))
        with self.lock:
            items = [(sid, self.results[sid]) for sid in self.order if sid in self.results]
        if not items:
            raise ValueError("no cells found yet: run the detection on all sections first")
        text = points_csv(items, self.sections, self.reg, self.stack, marker)
        tmp = path.with_name(path.name + ".partial")
        with open(tmp, "w", encoding="latin-1", errors="replace", newline="") as f:
            f.write(text)
        os.replace(tmp, path)
        with self.lock:
            self.saved_to = str(path)


def points_csv(items, sections, reg, stack, marker):
    """NeuroInfo's _points.csv text (two header rows; experiment um, strength, every channel's value, atlas um, region)."""
    import atlas_slice
    names = [c.name for c in stack.channel_info] or [f"{i + 1}" for i in range(stack.channels)]
    atlas = None
    try:
        atlas = atlas_slice.atlas()
    except Exception:
        pass
    ids = ontology_ids()
    out = io.StringIO()
    w = csv.writer(out, lineterminator="\r\n")
    nch = len(names)
    w.writerow(["Marker", "Experiment", "", "", "", "Channels"] + [""] * (nch - 1) + ["Atlas", "", "", "Region", "", "", ""])
    w.writerow(["", "x", "y", "z", "strength"] + [f"channel {c}" for c in names] + ["x", "y", "z", "name", "acronym", "id", "hemisphere"])
    g = lambda x: f"{x:.6g}"
    px = float(stack.pixel_um)
    for sid, r in items:
        _sec, n = sections[sid]
        z = reg.section_z(n)
        A = r["atlas"]
        labels = _labels_at(atlas, A) if atlas is not None else np.zeros(len(A), int)
        for i in range(len(r["u"])):
            u, v = r["u"][i] + 0.5, r["v"][i] + 0.5
            lab = int(labels[i])
            nm = atlas.names.get(lab) if atlas is not None and lab else None
            if nm:
                acr, full = nm["substructure"]
                if acr in ("", "unassigned") or acr.endswith("-unassigned"):     # (the ABC's "no finer region": its structure)
                    acr, full = nm["structure"]
                if acr.endswith("-unassigned"):                                   # (VL-unassigned: the lateral ventricle, VL)
                    acr, full = acr[:-len("-unassigned")], full.removesuffix("-unassigned")
            else:
                acr, full = "", "Outside"
            chans = [str(int(round(c))) for c in r["channels"][i]] if "channels" in r else [""] * nch
            w.writerow([marker, g(px * u), g(-px * v), g(z), g(float(r["strength"][i]))] + chans +
                       [g(A[i, 0]), g(A[i, 1]), g(A[i, 2]), full, acr, str(ids.get(acr, 0) if acr else 0),
                        "left" if A[i, 0] > MIDLINE_UM else "right"])
    return out.getvalue()


def _labels_at(atlas, A):
    idx = np.floor(np.asarray(A)[:, ::-1] / 25.0).astype(np.int64)            # -> [AP, DV, ML] voxels
    inside = np.all((idx >= 0) & (idx < atlas.shape), axis=1)
    out = np.zeros(len(A), np.int64)
    i = idx[inside]
    out[inside] = atlas.labels[i[:, 0], i[:, 1], i[:, 2]]
    return out


_ONTOLOGY = None


def ontology_ids():
    """{acronym: Allen structure id} from an Allen ontology CSV (as NeuroInfo's atlases have: ontology*.csv beside the
    atlas the CCF browser was last given), or {} (the id column is then 0)."""
    global _ONTOLOGY
    if _ONTOLOGY is not None:
        return _ONTOLOGY
    import json
    found = {}
    here = Path(__file__).resolve().parent.parent
    candidates = []
    try:
        settings = json.loads((here / "cache_local" / "ccf_browser_settings.json").read_text())
        for key in ("atlas_path", "alt_atlas_path"):
            if settings.get(key):
                candidates += sorted(Path(settings[key]).parent.glob("*ontology*.csv"))
    except (OSError, ValueError):
        pass
    for path in candidates:
        try:
            with open(path, encoding="utf-8-sig", newline="") as f:
                for row in csv.DictReader(f):
                    if row.get("acronym") and str(row.get("id", "")).isdigit():
                        found.setdefault(row["acronym"], int(row["id"]))
            if found:
                break
        except (OSError, ValueError):
            continue
    _ONTOLOGY = found
    return found

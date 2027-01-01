#!/usr/bin/env python3
"""
detect_session.py

Cell detection for Step 6's page: the page's "Cell detection" panel talks to a DetectionSession through atlas_view3d's
routes; the finding itself is cell_detect's. It searches the JPX's own frames, so Step 6 has one where it shows them: opened
from the start window, or from Step 4 on a stack exported and not changed since (atlas_step5._with_folder). There,
frames_stale() (set by the host) names the sections Step 4 has changed since: they are not searched until exported again.

  POST /detect              {"op": "state"}                         -> the state (below)
                            {"op": "preview", "id", "params"}       preview: the section's cells with these settings
                            {"op": "run", "params"}                 every section, in the background
                            {"op": "cancel"}
                            {"op": "keep"}                          the preview's cells (its section, its settings) kept as a
                                                                    run's: exported, and not found again by a run with them
                            {"op": "export_ask", "kind"}            a Save dialog in the Section Assembler's window (ask_save,
                                                                    set by the host): {"chosen": path} or {"cancelled": true}
                            {"op": "export", "path", "skip"}        every marker's kept cells (but those in skip: the markers
                                                                    hidden on the page) as NeuroInfo's _points.csv, beside the
                                                                    JPX (the marker's name in the first column)
                            {"op": "export_xml", "file"}            ... as a NeuroInfo data file: <name>.xml (a <marker> each:
                                                                    its name, colour, symbol), <name>_transforms, <name>_points.csv
                            {"op": "marker_add", "params"}          a new marker (with these settings), selected ("restore": the one left gets back
                                                    the settings its cells were found with)
                            {"op": "settings", "marker", "params"}  a marker's settings changed in C without a preview
                              (this and preview: "by_hand": the user changed them, "before": from these; see tuned_unused)
                            {"op": "marker_select", "id"}           the marker that preview, Keep and the run work for
                            {"op": "marker_edit", "id", "name" | "color" | "symbol"}
                            {"op": "marker_delete", "id"}           it and its kept cells (not the last one, nor while it runs)
                            {"op": "import", "file", "groups"}      a loaded _points.csv's cells as markers (import_cells);
                                    "replace_all": every marker there goes first; "folder": the file is the transforms
                                    folder's own (state's folder_cells), handled from now on (and the cells count as saved)
                            {"op": "folder_cells_skip"}             the transforms folder's own cells are not loaded (kept mine)
                            GET /detect/folder_cells.csv            the transforms folder's own _points.csv (folder_cells)
                            {"op": "cell_edit", "kind", ...}        kept cells edited by hand in the 2D view (cell_edit):
                                                                    "move" / "delete" some of a section's, "add" points by
                                                                    hand (D's Add), "undo", "redo"
  GET  /detect/tile         ?id&gen&channel&level&x&y: a TILE-pixel tile of the previewed section's channel at level L
                            (the decoded frame shrunk 2**L times): the detail the 2D panel shows over the picture
  GET  /detect/results.json every finished section's cells (for a page opened or reloaded during or after a run)
  events                    {"kind": "detect", "state": ...} on every change; {"kind": "detect_cells", "id", "cells",
                            "preview", "marker"}: a section's cells, as [s, t, diameter um] (texture units) and atlas
                            [x, y, z]; {"kind": "detect_clear", "marker", "keep"}: a run starts (its marker's others go)

Markers: the kept cells are a marker's (NeuroInfo's word: one kind of cell, e.g. one channel's, or later one size or shape
on the same channel). Each has its own detection settings (as last shown in C: remembered per JPX, and written beside an
export for the file to bring back: marker_settings), a name, a colour (2D, 3D
and the export) and a NeuroInfo symbol; one is selected (active), and Keep and the run fill it, leaving the others be.

Preview: the section is read and decoded once per size (kept: about 1.1 GB at full size), its signal once per channel
and surroundings, its peaks and their pixels (cell_detect.prepare_basins) once, for a 5 um smallest cell (cd.BASE_MIN_UM: a larger one
regroups them to its own peaks in about 2 s, cd.regroup; a smaller one is its own base), for thresholds
down to the one that FLOOR_TISSUE_PCT % of the tissue's pixels pass (lower than any real cell's), or to the one asked
for if lower still; a threshold or size change then takes milliseconds (cells_at). A threshold below that floor prepares
again. The run finds the cells of several sections at once, each in a helper process (detect_pool: as many as the cores and the free
memory allow, pool_size). Where those can't be used it reads, decodes and finds in threads, a section in each, so it goes at the pace
of the slowest step rather than their sum (FINDERS sections are searched at once: that step is the slowest).
"""
import copy
import csv
import io
import json
import math
import os
import queue
import threading
import time
from dataclasses import replace
from pathlib import Path

import numpy as np

import cell_detect as cd
import marker_settings

from collections import OrderedDict

TILE = 512                   # the 2D panel's detail tiles: pixels per side
# a filled gap is drawn (show=fill) where the filling added this share of the level or more: faint at the first, full at the second.
# (Ordinary tissue's own grain is lifted a little everywhere)
FILL_SHOWN = (0.25, 0.45)
OUTLINES_MAX = 8192          # the most pixels a side that cells are outlined for at once (outlines)
OUTSIDE_STEP = 8             # the black outside a section is looked for in 1 of this many pixels each way (_outside)
TILE_CACHE = 256             # tiles kept here (PNG bytes, a few hundred KB each)
HIST_BINS = 128             # the black / white sliders' histogram: bars
# how low a threshold is usually useful, for 16-bit pictures (scaled to the bit depth the pictures use: 4 for 8 bits, 62 for a
# 12-bit camera's values held in 16 bits, as Leica's are: see min_threshold). Below it nearly all tissue
# counts (G3 section 131 in EGFP: half the tissue is 474 above its surroundings; at 1000, 60 000 speckle "cells" and 19
# M pixels to prepare; at 300, 83 M pixels, 40 s, 0.8 GB), while real cells take 3000 or more
MIN_THRESHOLD_16BIT = 1000
# Where the surroundings fit the tissue closely (dark gaps filled: Params.fill_um) far less of it is over 1000, and real cells can be
# under it. So the page's limits are shares of the section's tissue: FLOOR_TISSUE_PCT, or with lower ones allowed LOW_TISSUE_PCT (or
# the 1000, if lower). This is only the least that any request is held to, scaled as the 1000 is
HARD_MIN_16BIT = 50
LOW_TISSUE_PCT = 25.0
PEAK_SLACK = 1.1             # a frame's brightest value may overshoot its bits' top by this much (lossy coding): 4104 is 12 bits
# a preview prepares the cells of every threshold down to the one this % of the tissue's pixels pass (measured on the
# signal: 5 % kept ~80-100 MB per full-size section and took ~15 s on Sox83A, 2026-12-06; 10 % (the 90th percentile) since
# then, for the dense FoxP1 of cortex), or the one asked for if lower
FLOOR_TISSUE_PCT = 10.0
# sections whose decoded frame (and its signal, peaks, basins) are kept after moving on: as many as memory allows, keeping
# free two more frames plus this share of the computer's memory (at least the minimum); see _trim_frames
FRAME_CACHE_RESERVE = 0.10
FRAME_CACHE_RESERVE_MIN = 4.0e9
FRAME_CACHE_UNKNOWN = 4       # (the most kept when free memory cannot be told)
CELL_CACHE_MAX = 64           # (section, settings) -> cells: a section shown again with the same settings has them at once
FINDERS = 2                  # sections being searched at once in a run without helper processes (each holds its decoded frame: 1.1 GB at full size for G3)
HELPER_THREADS = 2           # cores for each helper process of a run (most of its work is on one: pool_size)
HELPER_FRAMES = 3.0          # the most memory one takes: this many decoded frames, and HELPER_BASE bytes (measured on G3: 4.3 GB with a
HELPER_BASE = 1.5e9          # 1.1 GB frame, 1.9 GB with a quarter of it)
POOL_SPEEDUP = 0.11          # how much faster a run goes with helpers than FINDERS threads: 1 + this for each helper over one (measured: 8: 1.7, 10: 2.0)
REMEMBER_DELAY_S = 1.0       # the markers' settings are written this long after the last change
MIDLINE_UM = 5700.0          # NeuroInfo's _points.csv: atlas x above this is the left hemisphere (checked on G3's files)
# seconds per section by size (0 full, 1 half) for estimates before anything was measured (G3 over the lab's network drive)
# (both sizes read the whole frame: the read is the same; only decoding and finding are quicker at half size)
DEFAULT_TIMES = {0: {"read": 7.0, "decode": 7.5, "find": 11.5}, 1: {"read": 7.0, "decode": 2.8, "find": 3.5}}
# markers: the NeuroInfo symbols offered (the names its own data files use) and the colours new markers take in turn
MARKER_SYMBOLS = ("Cross", "OpenCircle", "Dot", "Plus", "OpenUpTriangle", "OpenDownTriangle", "OpenSquare", "OpenStar",
                  "FilledStar", "FilledSquare", "FilledDownTriangle", "Flower", "SnowFlake")
MARKER_COLORS = ("#7CF29C", "#FF6B6B", "#4DABF7", "#FFA94D", "#DA77F2", "#FFD43B", "#66D9E8", "#F783AC")


class DetectionSession:
    @property
    def reg(self):
        """The registration now shown (the page's Load transforms can replace it)."""
        return self.sia.reg

    def _new_registration(self, reg):
        """Other transforms were loaded: the cells found so far are placed in the atlas by them (the page asks for them again).
        The folder's own cells are offered again, also if it was shown before, unless they are the ones here."""
        folder, points = self._folder_points()
        with self.lock:
            self._folder_cells_seen = None
            self.folder_cells_done = None
            if points is not None and self.saved_to and _norm(points) == _norm(self.saved_to) and not self.unsaved:
                self._folder_cells_handled()
            for sid, cells in ((sid, c) for res in self.results.values() for sid, c in res.items()):
                n = self.sections[sid][1]
                u, v = cells["u"] + 0.5, cells["v"] + 0.5
                cells["atlas"] = reg.frame_to_atlas(n, np.column_stack([u, v])) if len(u) else np.zeros((0, 3))

    def reg_now(self):
        """A copy of the registration as it is now: Step 6's edits change it in place, from another thread. (Not to be called
        with self.lock held: an edit holds sia's lock and may then ask for this one.)"""
        with self.sia._lock:
            return copy.deepcopy(self.reg)

    def _places(self):
        """(lock held) {section number: its matrix} of every section with kept cells: where the registration puts them now."""
        return {self.sections[sid][1]: self.reg.matrix(self.sections[sid][1]).copy()
                for res in self.results.values() for sid, r in res.items() if len(r["u"])}

    def moved_since_saved(self):
        """(lock held) Numbers of the sections with cells that Step 6 moved since the cells were exported: that file's atlas
        positions and regions are the old ones. Empty when the cells changed too, or are not exported (what Save wrote, or the
        folder's own cells: Save as writes them again with the transforms moved)."""
        if not self.saved_to or self.saved_kind != "export" or self.saved_places is None:
            return []
        return sorted(n for n, M in self._places().items()
                      if n not in self.saved_places or not np.allclose(M, self.saved_places[n], rtol=0, atol=1e-6))

    def sections_moved(self):
        """(sia.edit, after an edit) The page is told when the saved file starts or stops being out of date by it."""
        with self.lock:
            moved = self.moved_since_saved()
            if moved == self._moved_told:
                return
            self._moved_told = moved
        self._tell()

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
        self.closed = False                    # (the view was closed: close())
        sia.registration_listeners.append(self._new_registration)
        self.pace = {}                         # size (skip) -> seconds per section of the last run with helper processes
        self.times = {0: {}, 1: {}}            # measured seconds per section: read / decode / find
        # preview
        self.pv = {"id": None, "skip": None, "img": None, "key_sig": None, "sig": None, "key_pk": None, "peaks": None,
                   "cells": None, "busy": False, "error": "", "levels": None, "gen": 0, "dims": None, "display": {},
                   "basins": None, "basins0": None, "key_pm": None, "peaks_m": None,
                   "stage": None, "stage_t": 0.0, "sig_gen": 0}
        self.tile_cache = {}                   # (id, gen, channel, level, x, y, ...) -> PNG bytes, oldest first
        self.gen_count = 0                     # numbers each decoded frame and signal (pv gen, sig_gen)
        self.peak_seen = None                  # the brightest value in the frames decoded so far (min_threshold)
        self.seq = 0                           # each state told is numbered: the page drops one older than it has
        self.boot = f"{time.time():.3f}"        # (and which session numbered it: a restarted one counts from 1 again)
        self.pv_request = None
        self.pv_event = threading.Event()
        threading.Thread(target=self._preview_worker, daemon=True, name="detect-preview").start()
        # run
        self.run = {"running": False, "done": 0, "total": 0, "cells": 0, "started": 0.0, "error": "", "params": None,
                    "finished": False, "eta": None}
        # the markers, in order: {"id", "name", "color", "symbol", "params": its settings (None until it has some)}
        self.markers = [{"id": "m1", "name": "Marker 1", "color": MARKER_COLORS[0], "symbol": MARKER_SYMBOLS[0], "params": None}]
        self.active = "m1"
        self.marker_count = 1
        self.results = {"m1": {}}              # marker id -> section id -> dict of arrays (cell_detect) + "atlas" (n x 3)
        # kept cells moved or deleted by hand (cell_edit): what Undo and Redo put back, newest last
        self.cell_undo, self.cell_redo = [], []
        self.result_params = {"m1": {}}        # marker id -> section id -> the settings its cells were found with
        self.tuned = {}                        # marker id -> its settings before the user changed them in C, until a run or Keep uses them
        # (as they were when this JPX was last in Step 6, without cells: marker_settings)
        known, last = marker_settings.remembered(self.jpx, self._channel_names())
        for k, m in enumerate(known):
            mid = f"m{k + 1}"
            if k == 0:
                self.markers.clear()
            self.markers.append({"id": mid, "name": m["name"], "params": m["params"],
                                 "color": m["color"] if _is_color(m["color"]) else MARKER_COLORS[k % len(MARKER_COLORS)],
                                 "symbol": m["symbol"] if m["symbol"] in MARKER_SYMBOLS else MARKER_SYMBOLS[k % len(MARKER_SYMBOLS)]})
            self.results[mid], self.result_params[mid] = {}, {}
            self.active, self.marker_count = f"m{last + 1}", k + 1
        self._remembered = marker_settings.snapshot(self.markers, self.active, self._channel_names())     # (as written)
        self._remember_timer = None
        self._folder_sha = None                # (the transforms folder's own _points.csv as the page was given it: path, SHA-256)
        self.frames = OrderedDict()            # (id, skip) -> a previewed section's pv fields, oldest first (FRAME_CACHE_*)
        self.cell_cache = OrderedDict()        # (id, settings key) -> cells, oldest first (CELL_CACHE_MAX)
        self.cancel_flag = threading.Event()
        self.saved_to = ""
        # Saved: in a set that opens again with its transforms (<name>_transforms and <name>_points.csv: Save as, or an export of
        # every marker for NeuroInfo). saved_to is the last file they were written to or loaded from, as they are ("" once changed)
        self.saved_kind = ""               # (what saved_to is: "export", "save" or "load")
        self.unsaved = False               # (the cells differ from the set's: the page's "not saved")
        self.unexported_before_run = False # (as unexported, but for what a run under way found)
        self.homes = {}                    # (the sets' _points.csv loaded or written here: normalized path -> its cells on no section)
        # (cells found or changed here since the last export to .csv/.xml, or the last load of a file: closing would lose them.
        # A .csv loaded leaves it as it was, its cells being in that file)
        self.saved_places = None        # (where the sections were when saved_to was written or loaded: moved_since_saved)
        self._moved_told = []
        self.unexported = False            # (cells found or changed since: closing would lose them. Those of a loaded .csv are in it)
        self.change_gen = 0              # (counts the changes: an export under way checks it)
        self.export_folder = Path(self.jpx).parent         # (where the Save dialog starts: the JPX's, then the last one chosen)
        self.last_export = {}                              # "csv" / "xml" -> the name last exported as (offered again)
        # the _points.csv that came with the transforms folder shown (transform_chooser.points_file_of): the page loads it
        # with them (state's folder_cells), once per folder; the folder whose cells were loaded or turned down
        self.folder_cells_done = None
        self._folder_cells_seen = None                     # (folder, folder_cells' answer): looked at once per folder
        # the host's Save dialog (atlas_step5's Step 6 window): ask_save(title, folder, name, filetypes, ext) -> path or None,
        # called on a server thread, waits for the answer
        self.ask_save = None
        # (Step 4 open: the sections changed there since the export, so their frames are not what Step 4 has now)
        self.frames_stale = None                           # () -> {"all": bool, "sections": [numbers]}, or None
        sia.view.routes[("POST", "/detect")] = self.handle
        sia.view.routes[("GET", "/detect/tile")] = self.tile_png
        sia.view.routes[("GET", "/detect/outlines")] = self.outlines
        sia.view.routes[("GET", "/detect/small")] = self.small_png
        self.small_gain = {}                   # channel -> the full picture's levels over the small one's, for small_png
        sia.view.routes[("GET", "/detect/results.json")] = self.results_json
        sia.view.routes[("GET", "/detect/folder_cells.csv")] = self.folder_cells_csv

    def close(self):
        """The view is closed (Step 6 opened from Step 4 is closed and opened again often): a run stops, what is kept in
        memory (decoded frames: a GB or so) goes, and the preview's thread ends."""
        self.closed = True
        self.cancel_flag.set()
        self._remember_now()
        with self.lock:
            self.frames.clear()
            self.cell_cache.clear()
            self.tile_cache.clear()
            self.pv.update(img=None, sig=None, peaks=None, basins=None, basins0=None, peaks_m=None, cells=None)
        self.pv_event.set()

    # ---- settings kept for the next time (marker_settings) -----------------------------------------------------------
    def _channel_names(self):
        return [c.name for c in self.stack.channel_info] or [f"channel {i + 1}" for i in range(int(self.stack.channels))]

    def _remember(self):
        """The markers' settings written for this JPX, a second after the last change (a dragged threshold sends many)."""
        with self.lock:
            if self._remember_timer is not None:
                self._remember_timer.cancel()
            self._remember_timer = threading.Timer(REMEMBER_DELAY_S, self._remember_now)
            self._remember_timer.daemon = True
            self._remember_timer.start()

    def _remember_now(self):
        with self.lock:
            if self._remember_timer is not None:
                self._remember_timer.cancel()
                self._remember_timer = None
            snap = marker_settings.snapshot(self.markers, self.active, self._channel_names())
            if snap == self._remembered:
                return
            self._remembered = snap
            marker_settings.remember(self.jpx, snap)

    def stale(self):
        """{"all", "sections"}: what Step 4 changed since the frames were exported (nothing when it is not open)."""
        try:
            return self.frames_stale() if self.frames_stale is not None else {"all": False, "sections": []}
        except Exception:
            return {"all": False, "sections": []}

    def stale_error(self, sid=None):
        """Why a section (or, without one, the run) can't be searched now: changed in Step 4 since the export; else ""."""
        st = self.stale()
        if st["all"]:
            return "Sections were reordered or deleted in Step 4 since the export: export again (Step 5) to find cells."
        if sid is None and st["sections"]:
            n = st["sections"]
            return (f"Step 4 changed section{'s' if len(n) > 1 else ''} {', '.join(map(str, n[:12]))}"
                    f"{' and more' if len(n) > 12 else ''} since the export: export again (Step 5) to find cells.")
        if sid is not None and sid in self.sections and self.sections[sid][1] in st["sections"]:
            return (f"Step 4 changed section {self.sections[sid][1]} since the export: export again (Step 5) to find "
                    "its cells.")
        return ""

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
        helpers = self.pool_size(skip)
        if self.pace.get(skip):                 # (measured by a run)
            pace = self.pace[skip]
        elif helpers > 1:
            pace = max(d["read"], d["find"] / FINDERS / (1 + POOL_SPEEDUP * (helpers - 1)))
        return round(n * pace + d["read"] + d["decode"] + d["find"])

    def state(self):
        with self.lock:
            # (numbered: a request's reply, made before the work, can reach the page after the worker's own later news,
            # e.g. a threshold change finished in milliseconds; the page keeps the newest)
            self.seq += 1
            pv = self.pv
            run = dict(self.run)
            if run["running"] and run["done"] > run.get("reused", 0):
                per = (time.time() - run["started"]) / (run["done"] - run.get("reused", 0))
                run["eta"] = round(per * (run["total"] - run["done"]))
            return {
                "seq": self.seq, "boot": self.boot,
                "available": True,
                "stale": self.stale(),
                "sections": len(self.order),
                "channels": [{"name": c.name, "color": list(c.color)} for c in self.stack.channel_info] or
                            [{"name": f"channel {i + 1}", "color": [255, 255, 255]} for i in range(self.stack.channels)],
                "bits": int(getattr(self.stack, "bit_depth", 16) or 16),
                "frame": {"w": self.W, "h": self.H, "pixel_um": self.px},
                # (each section's z, as a _points.csv's Experiment z gives it: the page places loaded cells on sections)
                "section_z": {sid: self.reg.section_z(n) for sid, (_sec, n) in self.sections.items()},
                "z0": float(self.reg.z0_um), "z_spacing": float(self.reg.z_spacing_um or 0.0),
                "sizes": [{"skip": k, "label": "Full size" if k == 0 else "Half size", "pixel_um": self.px * 2 ** k,
                           "estimate_s": self.estimate(k), "measured": bool(self.times[k])} for k in (0, 1)],
                "preview": {"id": pv["id"], "skip": pv["skip"], "busy": pv["busy"], "error": pv["error"],
                            "stage": pv["stage"] if pv["busy"] else None,       # (what it is doing, for how long so far)
                            "stage_s": round(time.time() - pv["stage_t"], 1) if pv["busy"] and pv["stage"] else 0,
                            "cells": None if pv["cells"] is None else int(len(pv["cells"]["u"])), "levels": pv["levels"],
                            "dim": len((pv["cells"] or {}).get("dim") or ()),      # (left out for their peak: Params.min_peak)
                            "gen": pv["gen"], "dims": pv["dims"], "tile": TILE,
                            "sig_gen": pv["sig_gen"] if pv["sig"] is not None else 0,      # (the signal's tiles: show=signal)
                            "filled": bool(pv["sig"] is not None and pv.get("filled")),    # (the filled gaps' tiles: show=fill)
                            "bgen": pv.get("bgen", 0) if pv["basins"] is not None else 0,  # (the over-threshold tiles: show=over)
                            "basins_um": pv.get("basins_um") if pv["basins"] is not None else None,
                            "sig_channel": pv["key_sig"][0] if pv["key_sig"] else None},
                "run": run,
                # the selected marker's kept cells (C's Keep and run); every marker's below
                "results": self._marker_results(self.active),
                "cell_undo": len(self.cell_undo), "cell_redo": len(self.cell_redo),
                "cell_next": [self._cell_step(self.cell_undo), self._cell_step(self.cell_redo)],
                "markers": [dict(m, **self._marker_results(m["id"])) for m in self.markers],
                "active": self.active,
                "symbols": list(MARKER_SYMBOLS),
                "kept": bool(pv["id"] is not None and pv.get("cells_p") and pv["cells"] is not None
                             and self.result_params[self.active].get(pv["id"]) == pv["cells_p"]),  # (the preview's are kept)
                "cached_sections": [k[0] for k in self.frames if k[1] == pv["skip"]],
                "saved_to": self.saved_to,
                "saved_moved": self.moved_since_saved(),    # (sections moved since: their atlas places in that file are old)
                "saved_kind": self.saved_kind,              # ("export", "save", or "load": the file they were loaded from)
                "unsaved": self._unsaved_now(),             # (not in a set that opens again: Save as)
                "folder_cells": self.folder_cells(),
                "times": {str(k): {s: round(v, 1) for s, v in t.items()} for k, t in self.times.items()},   # (seconds per step)
                "default_file": f"{Path(self.jpx).stem} cells_points.csv",
                "min_threshold": self.min_threshold(), "hard_min": self.hard_min(),
                "pic_bits": self.pic_bits(),                # (the bits min_threshold was scaled to: the allow-lower box's tip)
                "floor_pct": FLOOR_TISSUE_PCT,              # (the threshold slider stops at levels.prepare_floor, unless allowed lower)
                "min_known": self.peak_seen is not None,    # (until a frame is decoded the floor may still drop: 12-bit)
                "peak_seen": self.peak_seen,
            }

    FOLDER_CELLS_MAX = 600 * 2 ** 20        # (larger: not loaded by itself; the browser could not hold the text)

    def _folder_points(self):
        folder = getattr(self.sia, "transforms_folder", None)
        if folder is None:
            return None, None
        import transform_chooser
        try:
            return Path(folder), transform_chooser.points_file_of(folder)
        except OSError:
            return Path(folder), None

    def folder_cells(self):
        """The cells that came with the transforms folder shown (its <name>_points.csv), while not handled yet:
        {"name", "path", "size", "too_big"}, or None."""
        folder = getattr(self.sia, "transforms_folder", None)
        key = os.path.normcase(str(folder)) if folder is not None else None
        if key is None or key == self.folder_cells_done:
            return None
        if self._folder_cells_seen is None or self._folder_cells_seen[0] != key:    # (looked at once per folder: a network
            _, points = self._folder_points()                                       # drive, and the state is asked often)
            found = None
            if points is not None:
                try:
                    size = points.stat().st_size
                    found = {"name": points.name, "path": str(points), "size": size, "too_big": size > self.FOLDER_CELLS_MAX}
                except OSError:
                    pass
            self._folder_cells_seen = (key, found)
        return self._folder_cells_seen[1]

    def _folder_cells_handled(self):
        folder, _ = self._folder_points()
        self.folder_cells_done = os.path.normcase(str(folder)) if folder is not None else None

    def folder_cells_csv(self, query, data):
        """(GET) The transforms folder's own _points.csv, as text (latin-1, as the exports write it)."""
        _, points = self._folder_points()
        if points is None:
            return b"", "text/plain", 404
        try:
            if points.stat().st_size > self.FOLDER_CELLS_MAX:
                return b"too large", "text/plain", 413
            text = points.read_bytes()
            self._folder_sha = (str(points), marker_settings.sha(text))
            return text, "text/csv; charset=latin-1", 200
        except OSError as e:
            return str(e).encode(), "text/plain", 500

    def _marker_results(self, mid):
        """(lock held) A marker's kept cells: {"sections", "cells", "by_params"}."""
        res = self.results[mid]
        return {"sections": len(res), "cells": int(sum(len(r["u"]) for r in res.values())),
                "by_params": self._results_by_params(mid)}

    def _results_by_params(self, mid):
        """[{"params", "sections", "cells"}]: the settings a marker's kept cells were found with (more than one: mixed)."""
        groups = {}
        for sid in self.results[mid]:
            q = self.result_params[mid].get(sid) or {}
            if q.get("manual") or q.get("edited"):    # (points placed by hand, or edited: a run finds it again)
                continue
            g = groups.setdefault(_pkey(q), [q, 0, 0])
            g[1] += 1
            g[2] += len(self.results[mid][sid]["u"])
        return [{"params": q, "sections": k, "cells": int(c)} for q, k, c in groups.values()]

    # ---- markers ----------------------------------------------------------------------------------------------------
    def _marker(self, mid):
        return next((m for m in self.markers if m["id"] == mid), None)

    def _restore_params(self, mid):
        """(lock held) A marker's settings put back to those most of its sections' cells were found with (if any were found):
        a preview with other settings, e.g. another channel, had changed them."""
        found = self._found_with(mid)
        if found:
            self._marker(mid)["params"] = dict(found[0][0])

    def _found_with(self, mid):
        """(lock held) [(settings, sections)] a marker's cells were found with, the most used first: here, or (loaded) as their file
        said (file_params). None for points placed by hand, or a file without settings."""
        groups, loaded = {}, self._marker(mid).get("file_params")
        for q in self.result_params[mid].values():
            q = loaded if "imported" in q else q
            if q and "channel" in q:
                q = cd.Params.from_dict(q).as_dict()
                groups.setdefault(_pkey(q), [q, 0])[1] += 1
        return sorted(((q, k) for q, k in groups.values()), key=lambda g: -g[1])

    def _changed_by_hand(self, m, data):
        """(lock held, before the marker has its new settings) The user changed them in C: what they were is noted."""
        if data.get("by_hand"):
            self.tuned.setdefault(m["id"], m["params"] or cd.Params.from_dict(data.get("before")).as_dict())

    def tuned_unused(self):
        """The markers whose settings the user changed without finding cells with them since, in a run or by Keep (closing asks: the
        run is easily forgotten): [(name, how many cells it has, from before)]. Not if they were put back, or if its cells were found
        with such settings; another channel alone doesn't count (that is often only a look at it)."""
        key = lambda q: _pkey({k: v for k, v in q.items() if k != "channel"})        # noqa: E731
        with self.lock:
            out = []
            for m in self.markers:
                before, now = self.tuned.get(m["id"]), m["params"]
                if before is None or not now or key(now) == key(before):
                    continue
                if any(_pkey(q) == _pkey(now) for q, _ in self._found_with(m["id"])):
                    continue
                out.append((m["name"], int(sum(len(r["u"]) for r in self.results[m["id"]].values()))))
            return out

    def _new_marker(self, name, params=None):
        """(lock held) A marker added at the end, in the next colour and symbol not used yet; its id."""
        self.marker_count += 1
        mid = f"m{self.marker_count}"
        colors = [c for c in MARKER_COLORS if c not in {m["color"] for m in self.markers}] or list(MARKER_COLORS)
        symbols = [x for x in MARKER_SYMBOLS if x not in {m["symbol"] for m in self.markers}] or list(MARKER_SYMBOLS)
        self.markers.append({"id": mid, "name": name, "color": colors[0], "symbol": symbols[0], "params": params})
        self.results[mid], self.result_params[mid] = {}, {}
        return mid

    def import_cells(self, data):
        """A loaded _points.csv's cells (the page has put each on its section) as markers, one per marker name in the file:
        groups [{"name", "replace", "sections": {id: {"x", "y" (experiment um), "strength", "channels" (or none)}}}].
        A marker of that name with no cells, or "replace", takes them (its own cells go); else a new marker, its name made
        unique. Their atlas places come from the registration now shown; no size is known (0); their settings are
        {"imported": file}, so a run or Keep finds them again. A marker never used (no cells, no settings) gives way.
        Returns an error text, or ""."""
        src = os.path.basename(str(data.get("file") or "")) or "a .csv"
        nch = len(self.stack.channel_info) or int(self.stack.channels)
        with self.lock:
            if self.run["running"]:
                return "A run is going: wait for it to finish (or stop it), then load the file again."
            groups = [g for g in data.get("groups") or [] if any(sid in self.sections for sid in g.get("sections") or {})]
            if not groups:
                return "No cells of this file are on this JPX's sections."
            names = [" ".join(str(g.get("name") or "").split()) or os.path.splitext(src)[0] for g in groups]
            settings, look = self._settings_of_file(src, data)
            looks = [look(name) for name in names]
            # (the names as they were typed, if the file's export said: the .csv's own are latin-1, cut at a comma)
            names = [k["name"] if k else name for name, k in zip(names, looks)]
            if data.get("replace_all"):              # (the file's cells instead of every marker's there)
                # (a marker of a name in the file stays for its cells, and an empty one for its settings; the others go)
                self.markers = [m for m in self.markers if m["name"] in names or (not self.results[m["id"]] and m["params"])]
                self.results = {m["id"]: {} for m in self.markers}
                self.result_params = {m["id"]: {} for m in self.markers}
                self.cell_undo, self.cell_redo = [], []
                self.unexported = self.unsaved = False
            # (a marker never used gives way first, so the file's take the first colours and symbols; a name of the file's
            # that is one of them gets a marker again, below)
            for m in [m for m in self.markers if not self.results[m["id"]] and m["params"] is None]:
                self.markers.remove(m)
                del self.results[m["id"]], self.result_params[m["id"]]
            first = None
            for g, name, kept in zip(groups, names, looks):
                found = settings(name)               # (what its cells were found with, if the file's export said)
                m = self._marker_named(name)
                if m is not None and (g.get("replace") or not self.results[m["id"]]):
                    mid = m["id"]
                else:
                    if m is not None:
                        k = 2
                        while self._marker_named(f"{name} ({k})"):
                            k += 1
                        name = f"{name} ({k})"
                    mid = self._new_marker(name)
                    m = self._marker(mid)
                    if kept and _is_color(str(kept["color"])) and kept["symbol"] in MARKER_SYMBOLS:
                        m["color"], m["symbol"] = kept["color"], kept["symbol"]
                res = {}
                for sid, c in (g.get("sections") or {}).items():
                    if sid not in self.sections:
                        continue
                    x, y = np.asarray(c.get("x") or [], float), np.asarray(c.get("y") or [], float)
                    k = len(x)
                    u, v = x / self.px - 0.5, -y / self.px - 0.5          # (as the exports write them: px (u + 0.5))
                    st = np.asarray(c.get("strength") or [], float)
                    cells = {"u": u, "v": v, "diameter_um": np.zeros(k), "area_um2": np.zeros(k),
                             "strength": st if len(st) == k else np.zeros(k)}
                    ch = c.get("channels")
                    if ch is not None and len(ch) == k and k and len(ch[0]) == nch:
                        cells["channels"] = np.asarray(ch, float)
                    n = self.sections[sid][1]
                    cells["atlas"] = self.reg.frame_to_atlas(n, np.column_stack([u + 0.5, v + 0.5])) if k else np.zeros((0, 3))
                    res[sid] = cells
                self.results[mid] = res
                self._forget_cell_edits(mid)
                self.result_params[mid] = {sid: {"imported": src} for sid in res}
                m["imported"], m["file_params"] = src, found
                if found:
                    m["params"] = dict(found)
                self.tuned.pop(mid, None)
                first = first or mid
            if self._marker(self.active) is None:
                self.active = first
            self.saved_to = ""
            self.unsaved = True                      # (in their .csv, but not in the set)
            self.change_gen += 1
            if data.get("folder"):                   # (the folder's own: loaded as saved, and not offered again)
                self._folder_cells_handled()
                _, points = self._folder_points()
                self.saved_to, self.saved_kind, self.unsaved = str(points or ""), "load", False
                if points is not None:
                    self.homes[_norm(points)] = int(data.get("off") or 0)
                # (the folder's own places, not those of edits put back since it was read)
                own = getattr(getattr(self.sia, "editor", None), "original", None)
                self.saved_places = {n: s.matrix() for n, s in own.items()} if own else self._places()
        return ""

    def _settings_of_file(self, name, data):
        """(lock held) marker_settings.of_file for the _points.csv being loaded: the page sends its SHA-256 (the transforms folder's own
        was given to it here)."""
        folder = getattr(self.sia, "transforms_folder", None)
        folders = [Path(self.jpx).parent, self.export_folder] + ([Path(folder).parent] if folder is not None else [])
        digest = str(data.get("sha256") or "")
        if data.get("folder") and self._folder_sha is not None:
            folders, digest = [Path(self._folder_sha[0]).parent], self._folder_sha[1]
        return marker_settings.of_file(name, digest, folders, self._channel_names()) if digest else (lambda name: None, lambda name: None)

    def _cells_changed(self):
        """(lock held) Cells were found, edited, or went: no file holds them as they are now."""
        self.saved_to = ""
        self.unsaved = self.unexported = True
        if self.run["running"]:
            self.unexported_before_run = True        # (another marker's, edited meanwhile)
        self.change_gen += 1             # (a save or export under way leaves them unsaved)

    def _count(self, but=None):
        """(lock held) How many cells are kept, all markers' (but one's)."""
        return int(sum(len(r["u"]) for mid, res in self.results.items() if mid != but for r in res.values()))

    def _unsaved_now(self):
        """(lock held) Whether Save as would change anything about the cells (none left: only if a set has them)."""
        return bool(self.unsaved and (self._count() or any(os.path.isfile(p) for p in self.homes)))

    def cells_at_risk(self):
        """What closing would lose: (how many kept cells, whether they are changes at all: all deleted since saved counts too).
        While a run is going its marker's are left out: the run is asked about on its own."""
        with self.lock:
            running = self.run["running"]
            if not (self.unexported_before_run if running else self.unexported):
                return 0, False
            n = self._count(self.run.get("marker") if running else None)
            return n, bool(n or (not running and self._unsaved_now()))

    # ---- Save as: the cells beside their transforms (atlas_edit.RegistrationEditor.save) ------------------------------
    def save_check(self, points):
        """What saving the cells as `points` (a set's <name>_points.csv) would do: {"action": "write", "remove" (none are kept now:
        the file of a set loaded or saved here goes), "keep" (none are kept, and the file's were never loaded here) or "",
        "exists" (something is replaced or removed), "error", "note", "writes" (in words)}."""
        points = Path(points)
        with self.lock:
            n, home = self._count(), _norm(points) in self.homes
            off = self.homes.get(_norm(points), 0)
        out = {"action": "write" if n else "", "exists": False, "error": "", "note": "",
               "writes": f"{points.name} ({n:,} cell{'s' * (n != 1)}, with their detection settings)" if n else ""}
        stem = points.name[:-len("_points.csv")]
        xml, summary = points.with_name(stem + ".xml"), points.with_name(stem + "_summary.csv")
        foreign = _foreign_neuroinfo(xml, points.with_name(stem + "_transforms"))
        notes = []
        if points.is_file():
            if not n and not home:
                out["action"] = "keep"
                notes.append(f"{points.name} there has cells that are not loaded here: it stays as it is.")
            elif foreign and not marker_settings.beside(points).is_file():
                out["error"] = f"{points.name} there is NeuroInfo's own: it is never written over. Choose another name."
                return out
            else:
                out["exists"] = True
                if not n:
                    out["action"] = "remove"
                    notes.append(f"You have no cells now: the {_count_in(points)} saved there are removed.")
                elif not home:
                    notes.append(f"The {_count_in(points)} in {points.name} there, not loaded here, are replaced by yours.")
                elif off:
                    notes.append(f"{off:,} of the cells there are on no section of this JPX: those are not saved again.")
        if out["action"] in ("write", "remove") and not foreign:
            old = [p.name for p in (xml, summary) if p.is_file()]
            if old:
                notes.append(f"{' and '.join(old)} stay{'s' * (len(old) == 1)} as exported: export again to update "
                             f"{'it' if len(old) == 1 else 'them'}.")
        out["note"] = " ".join(notes)
        return out

    def save_prepare(self, points, reg):
        """The cells as they are now, at their places by `reg`, ready to be written as `points` (save_write); None: nothing to do.
        Raises before anything is written: the file is NeuroInfo's own, or open in another program."""
        points, check = Path(points), self.save_check(points)
        if check["error"]:
            raise ValueError(check["error"])
        if check["action"] in ("write", "remove"):
            _check_not_open([points])
        with self.lock:
            job = {"points": points, "action": check["action"], "gen": self.change_gen, "groups": [], "text": "",
                   "places": {n: reg.matrix(n).copy() for n in reg.sections}}
        if check["action"] == "write":
            job["groups"], job["gen"] = self._export_groups(reg)
            job["text"] = points_csv(job["groups"], self.sections, reg, self.stack)
        return job

    def save_write(self, job):
        """Writes (or removes) what save_prepare made ready, its transforms folder being written already."""
        points = job["points"]
        if job["action"] == "write":
            self._write_settings(points, job["text"], job["groups"], always=True)
            _write_replacing(points, job["text"])
        elif job["action"] == "remove":
            points.unlink(missing_ok=True)
            marker_settings.beside(points).unlink(missing_ok=True)
        self._in_set(points, job["gen"], job["places"], "save", wrote=job["action"] != "keep")

    def _in_set(self, points, gen, places, kind, path=None, wrote=True):
        """(after the files are written) The cells are in the set of `points`, as they were at change `gen`."""
        folder, _ = self._folder_points()
        with self.lock:
            if wrote:
                self.homes[_norm(points)] = 0
            if self.change_gen == gen:
                self.unsaved = self.unexported = self.unexported_before_run = False     # (a run's next section sets them again)
                # (an export stays the file named in D, for its note that sections moved since: Save did not change it)
                if kind == "export" or not self.saved_to or self.saved_kind != "export":
                    self.saved_to, self.saved_kind, self.saved_places = str(path or points) if self._count() else "", kind, places
            self._moved_told = self.moved_since_saved()
            if wrote and folder is not None and _norm(folder) == _norm(points.with_name(points.name[:-len("_points.csv")] + "_transforms")):
                self._folder_cells_handled()           # (the shown folder's own cells now: not offered back)
        self._tell()

    # ---- kept cells edited by hand (the 2D view, while C or D is open) ------------------------------------------------
    def _forget_cell_edits(self, mid, sid=None):
        """(lock held) A marker's (or one of its sections') cells were replaced: its hand edits can't be undone any more."""
        keep = lambda e: not (e["mid"] == mid and (sid is None or e["sid"] == sid))
        self.cell_undo = [e for e in self.cell_undo if keep(e)]
        self.cell_redo = [e for e in self.cell_redo if keep(e)]

    def _place_cells(self, cells, sid):
        """(lock held) Atlas places again from u, v (after a move)."""
        u, v = cells["u"] + 0.5, cells["v"] + 0.5
        cells["atlas"] = self.reg.frame_to_atlas(self.sections[sid][1], np.column_stack([u, v])) if len(u) else np.zeros((0, 3))

    def _apply_cell_edit(self, e, forward):
        """(lock held) One hand edit done (forward) or undone. delete: the rows at idx (ascending) go, kept in e["rows"];
        undone, they go back where they were. add: e["rows"] (points placed by hand) put in at idx, the end; undone, they
        go. move: u, v of the cells at idx set to e["new"] (forward) or e["old"]."""
        cells, idx = self.results[e["mid"]][e["sid"]], np.asarray(e["idx"], int)
        if e["kind"] == "delete" or e["kind"] == "add":
            if (e["kind"] == "delete") == forward:
                rows = _delete_rows(cells, idx)
                if e["kind"] == "delete":
                    e["rows"] = rows
            else:
                _insert_rows(cells, idx, e["rows"])
        else:
            uv = np.asarray(e["new" if forward else "old"], float)
            cells["u"][idx], cells["v"][idx] = uv[:, 0], uv[:, 1]
            cells["atlas"] = np.asarray(cells["atlas"], float)
            u, v = cells["u"][idx] + 0.5, cells["v"][idx] + 0.5
            if len(idx):
                cells["atlas"][idx] = self.reg.frame_to_atlas(self.sections[e["sid"]][1], np.column_stack([u, v]))

    def cell_edit(self, data):
        """Kept cells edited by hand: {"kind": "move", "marker", "id", "count", "idx": [...], "s": [...], "t": [...]} (their
        new places, texture units), {"kind": "delete", "marker", "id", "count", "idx"}, {"kind": "add", "marker", "id",
        "count", "s", "t"} (points placed by hand: _add_points), {"kind": "undo"}, {"kind": "redo"}.
        count: how many cells the page has for the section (not what is here: refused, the page is out of date). A moved
        cell keeps its brightness and size as found. Returns an error text, or ""."""
        kind = data.get("kind")
        with self.lock:
            if self.run["running"]:
                return "A run is going: wait for it to finish (or stop it) to edit cells."
            if kind in ("undo", "redo"):
                src, dst = (self.cell_undo, self.cell_redo) if kind == "undo" else (self.cell_redo, self.cell_undo)
                if not src:
                    return ""
                e = src.pop()
                if e["sid"] not in self.results.get(e["mid"], {}):      # (its cells went since: nothing to undo there)
                    return ""
                self._apply_cell_edit(e, forward=kind == "redo")
                dst.append(e)
            else:
                mid, sid = str(data.get("marker")), str(data.get("id"))
                if kind == "add":
                    e = self._add_points(mid, sid, data)
                    if isinstance(e, str):
                        return e
                else:
                    cells = self.results.get(mid, {}).get(sid)
                    if cells is None:
                        return "These cells are not kept any more."
                    k = len(cells["u"])
                    if int(data.get("count", -1)) != k:
                        return "The cells changed meanwhile: try again."
                    idx = [int(i) for i in data.get("idx") or []]
                    if not idx or min(idx) < 0 or max(idx) >= k or len(set(idx)) != len(idx):
                        return "No such cells."
                    order = np.argsort(idx)
                    idx_sorted = [idx[i] for i in order]
                    e = {"mid": mid, "sid": sid, "kind": kind, "idx": idx_sorted}
                    if kind == "move":
                        s_, t_ = np.asarray(data.get("s"), float), np.asarray(data.get("t"), float)
                        if len(s_) != len(idx) or len(t_) != len(idx) or not (np.isfinite(s_).all() and np.isfinite(t_).all()):
                            return "No places for the cells."
                        s_, t_ = s_[order], t_[order]
                        e["old"] = np.column_stack([cells["u"][idx_sorted], cells["v"][idx_sorted]])
                        e["new"] = np.column_stack([s_ * self.W - 0.5, t_ * self.H - 0.5])
                    elif kind != "delete":
                        return "Not a cell edit."
                self._apply_cell_edit(e, forward=True)
                self.cell_undo.append(e)
                self.cell_redo = []
            self._cells_changed()
            mid, sid = e["mid"], e["sid"]
            # (edited by hand: a run finds this section again, rather than keeping it as found with the same settings)
            q = self.result_params[mid].get(sid)
            if isinstance(q, dict) and not q.get("manual") and not q.get("edited"):
                self.result_params[mid][sid] = dict(q, edited=True)
            msg = self._cells_message(self.results[mid][sid], self.sections[sid][1])
        self.view._broadcast({"kind": "detect_cells", "id": sid, "preview": False, "marker": mid, "cells": msg,
                              "edit": e["kind"] if kind not in ("undo", "redo") else kind})
        return ""

    @staticmethod
    def _cell_step(steps):
        """What the cells' Undo (or Redo) would do now: {"id": its section, "what": in words}, or None."""
        if not steps:
            return None
        e = steps[-1]
        n = len(e["idx"])
        return {"id": e["sid"], "on": True, "what": f"{'point placed' if e['kind'] == 'add' and n == 1 else 'points placed' if e['kind'] == 'add' else 'move of' if e['kind'] == 'move' else 'delete of'}"
                                        + ("" if e["kind"] == "add" else f" {n} cell{'s' * (n != 1)}")}

    def _add_points(self, mid, sid, data):
        """(lock held) cell_edit "add": points placed by hand (s, t: texture units) put in a marker's cells on a section
        (made if it has none): no size, strength 0, no channel values. A run or Keep on that marker erases them with the
        rest. Returns the edit, for cell_edit to do (undoable like the others), or an error text."""
        if self._marker(mid) is None:
            return "No such marker."
        if sid not in self.sections:
            return "No such section."
        s_, t_ = np.asarray(data.get("s") or [], float), np.asarray(data.get("t") or [], float)
        if not len(s_) or len(s_) != len(t_) or not (np.isfinite(s_).all() and np.isfinite(t_).all()):
            return "No places for the points."
        if (s_ < 0).any() or (s_ > 1).any() or (t_ < 0).any() or (t_ > 1).any():
            return "A point must be on the section."
        cells = self.results[mid].get(sid)
        k = 0 if cells is None else len(cells["u"])
        if int(data.get("count", -1)) != k:
            return "The cells changed meanwhile: try again."
        if cells is None:
            self.results[mid][sid] = _no_cells()
            self.result_params[mid][sid] = {"manual": True}
        u, v = s_ * self.W - 0.5, t_ * self.H - 0.5
        rows = {"u": u, "v": v, "diameter_um": np.zeros(len(u)), "area_um2": np.zeros(len(u)), "strength": np.zeros(len(u)),
                "atlas": self.reg.frame_to_atlas(self.sections[sid][1], np.column_stack([u + 0.5, v + 0.5]))}
        return {"mid": mid, "sid": sid, "kind": "add", "idx": list(range(k, k + len(u))), "rows": rows}

    def _marker_named(self, name):
        return next((m for m in self.markers if m["name"] == name), None)

    def marker_op(self, op, data):
        """marker_add / _select / _edit / _delete. Returns an error text, or ""."""
        with self.lock:
            if op == "marker_add":
                used = {m["name"] for m in self.markers}
                k = len(self.markers) + 1
                while f"Marker {k}" in used:
                    k += 1
                params = data.get("params")
                if data.get("restore"):               # (the marker left keeps the settings its cells were found with, not the new one's)
                    self._restore_params(self.active)
                mid = self._new_marker(f"Marker {k}", cd.Params.from_dict(params).as_dict() if params else None)
                if params and self.active in self.tuned:          # (the settings just tuned are the new marker's now)
                    self.tuned[mid] = self.tuned.pop(self.active)
                if data.get("select", True):          # (D's + New marker: for points by hand; C's marker stays as it was)
                    self.active = mid
                return ""
            m = self._marker(str(data.get("id")))
            if m is None:
                return "No such marker."
            has_cells = any(len(r["u"]) for r in self.results[m["id"]].values())
            if op == "marker_select":
                self.active = m["id"]
                return ""
            elif op == "marker_edit":
                if "name" in data:
                    name = " ".join(str(data["name"]).split())
                    if not name:
                        return "A marker needs a name."
                    if any(o["name"] == name for o in self.markers if o is not m):
                        return f"Another marker is called {name} already."
                    if has_cells and name != m["name"]:
                        self._cells_changed()        # (the file has them under the old one)
                    m["name"] = name
                if "color" in data:
                    c = str(data["color"]).strip()
                    if not _is_color(c):
                        return "A colour is #RRGGBB."
                    m["color"] = c.upper()
                if "symbol" in data:
                    if data["symbol"] not in MARKER_SYMBOLS:
                        return "Not a NeuroInfo symbol offered here."
                    m["symbol"] = data["symbol"]
            elif op == "marker_delete":
                if len(self.markers) < 2:
                    return "The last marker stays (its cells can be found again over them)."
                if self.run["running"] and self.run.get("marker") == m["id"]:
                    return "This marker's run is going: stop it first."
                self.markers.remove(m)
                del self.results[m["id"]], self.result_params[m["id"]]
                self._forget_cell_edits(m["id"])
                if has_cells:
                    self._cells_changed()
                if self.active == m["id"]:
                    self.active = self.markers[0]["id"]
            self.saved_to = ""
        return ""

    def _tell(self):
        self.view._broadcast({"kind": "detect", "state": self.state()})

    # ---- requests --------------------------------------------------------------------------------------------------
    def min_threshold(self):
        """The lowest threshold usually useful: MIN_THRESHOLD_16BIT scaled to the bits the pictures use. A JPX's own bit depth says
        16 for a 12-bit camera's values (Leica: up to 4095) held in 16 bits, and 1000 was then a quarter of their range; so once
        a frame has been decoded, the bits its brightest value needs count instead (4095 -> 12 bits -> 62; with PEAK_SLACK, as
        the JPX's lossy coding overshoots a little: sox-98H's 12-bit frames peak at 4104). (A 16-bit stack whose
        first frames are dim gets a lower floor until a brighter one comes: the floor only rises after that.)"""
        return max(1, round(MIN_THRESHOLD_16BIT * 2 ** (self.pic_bits() - 16)))

    def hard_min(self):
        """The least a threshold can be (HARD_MIN_16BIT, scaled likewise)."""
        return max(1, round(HARD_MIN_16BIT * 2 ** (self.pic_bits() - 16)))

    def pic_bits(self):
        """The bits the pictures use: the JPX's bit depth, or once a frame is decoded the bits its brightest value needs
        (see min_threshold)."""
        bits = int(getattr(self.stack, "bit_depth", 16) or 16)
        if self.peak_seen is not None and bits > 8:
            bits = min(bits, max(8, int(self.peak_seen / PEAK_SLACK).bit_length()))
        return bits

    def params_of(self, data, clamp=True):
        """The page's settings, the threshold no lower than hard_min (a preview's is held to it only once its frame is
        decoded: before that the floor is the 16-bit one, which a 12-bit stack's lower threshold must not be raised to)."""
        p = cd.Params.from_dict(data.get("params"))
        if clamp:
            p.threshold = max(float(self.hard_min()), p.threshold)
        return p

    def handle(self, query, data):
        op = data.get("op", "state")
        if op == "preview":
            sid = str(data.get("id"))
            if sid not in self.sections:
                return {"error": "this section has no frame in the JPX to search"}
            err = self.stale_error(sid)
            if err:
                return dict(self.state(), error=err)
            with self.lock:
                self._changed_by_hand(self._marker(self.active), data)
                self.pv_request = (sid, self.params_of(data, clamp=False))
                self._marker(self.active)["params"] = self.pv_request[1].as_dict()    # (the marker's settings now)
                self.pv.update(busy=True, error="")      # (said in this reply: the worker's own news may arrive before it)
            self.pv_event.set()
            self._remember()
        elif op == "settings":
            with self.lock:
                m = self._marker(str(data.get("marker")))
                if m is not None:
                    self._changed_by_hand(m, data)
                    m["params"] = self.params_of(data, clamp=False).as_dict()
            self._remember()
        elif op == "histogram":
            return self.histogram(data)
        elif op == "value":
            return self.value_at(data)
        elif op == "run":
            err = self.stale_error()
            if err:
                return dict(self.state(), error=err)
            self.start_run(self.params_of(data))
            self._remember()
        elif op == "cancel":
            self.cancel_flag.set()
        elif op == "keep":
            err = self.keep()
            if err:
                return dict(self.state(), error=err)
        elif op == "import":
            err = self.import_cells(data)
            self._remember()
            self._tell()
            if err:
                return dict(self.state(), error=err)
        elif op == "folder_cells_skip":
            with self.lock:
                self._folder_cells_handled()
        elif op == "cell_edit":
            err = self.cell_edit(data)
            self._tell()
            if err:
                return dict(self.state(), error=err)
        elif op.startswith("marker_"):
            err = self.marker_op(op, data)
            self._remember()
            self._tell()
            if err:
                return dict(self.state(), error=err)
        elif op == "export_ask":
            xml = data.get("kind") == "xml"
            if self.ask_save is None:
                return dict(self.state(), error="No Save dialog here: export from the Step 6 opened in the start window.")
            stem = Path(self.jpx).stem
            name = self.last_export.get("xml" if xml else "csv") or (f"{stem} cells.xml" if xml else f"{stem} cells_points.csv")
            path = self.ask_save("Export for NeuroInfo (.xml + .csv)" if xml else "Export .csv only", str(self.export_folder),
                                 name, [("NeuroInfo data file", "*.xml")] if xml else [("Points (.csv)", "*.csv")],
                                 ".xml" if xml else ".csv")
            return dict(self.state(), chosen=str(path)) if path else dict(self.state(), cancelled=True)
        elif op in ("export", "export_xml"):
            try:
                f = self.export if op == "export" else self.export_neuroinfo
                path = Path(str(data.get("path") or ""))
                if not data.get("path"):
                    return dict(self.state(), error="No file chosen.")
                # (the Save dialog asked already about writing over the chosen file itself)
                overwrite = bool(data.get("overwrite")) or (bool(data.get("confirmed")) and path.exists())
                f(path.name, overwrite=overwrite, skip=data.get("skip") or (), folder=path.parent,
                  summary=bool(data.get("summary")), **({"aside": bool(data.get("aside"))} if op == "export_xml" else {}))
                self.export_folder = path.parent
                self.last_export["csv" if op == "export" else "xml"] = path.name
            except FileExistsError as e:
                return dict(self.state(), exists=str(e))
            except (OSError, ValueError) as e:
                return dict(self.state(), error=f"Could not save: {e}")
        return self.state()

    # ---- preview (one worker thread: the newest request wins) ------------------------------------------------------
    def _preview_worker(self):
        while not self.closed:
            self.pv_event.wait()
            self.pv_event.clear()
            if self.closed:
                return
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

    def _cached_cells(self, sid, p):
        """Cells found before for this section with exactly these settings (kept, or an earlier preview's), or None."""
        q = p.as_dict()
        with self.lock:
            for mid, res in self.results.items():
                if sid in res and self.result_params[mid].get(sid) == q:
                    return res[sid]
            got = self.cell_cache.get((sid, _pkey(q)))
            if got is not None:
                self.cell_cache.move_to_end((sid, _pkey(q)))
            return got

    def _stash_frame(self):
        """The section previewed until now is kept (FRAME_KEYS of pv) for a return to it, as memory allows."""
        pv = self.pv
        if pv["id"] is None or pv["img"] is None:
            return
        with self.lock:
            self.frames[(pv["id"], pv["skip"])] = {k: pv.get(k) for k in FRAME_KEYS}
            self.frames.move_to_end((pv["id"], pv["skip"]))
        self._trim_frames(_frame_bytes(pv))

    def _trim_frames(self, incoming):
        """Drops the oldest kept frames while free memory is short of what the next frame (about `incoming` bytes) and its
        work need (two frames) plus the reserve: FRAME_CACHE_RESERVE of the computer's memory, at least
        FRAME_CACHE_RESERVE_MIN (192 GB: 19 GB). No other limit: memory decides how many. If memory cannot be told,
        FRAME_CACHE_UNKNOWN sections at most."""
        import neuroinfo_stack as ns
        total = ns.total_memory()
        reserve = max(FRAME_CACHE_RESERVE_MIN, FRAME_CACHE_RESERVE * total) if total else FRAME_CACHE_RESERVE_MIN
        while True:
            with self.lock:
                if not self.frames:
                    return
                avail = ns.available_memory()
                if avail is None:
                    if len(self.frames) <= FRAME_CACHE_UNKNOWN:
                        return
                elif avail >= 2 * incoming + reserve:
                    return
                self.frames.popitem(last=False)         # (its arrays are freed at once: nothing else holds them)

    def clear_frames(self):
        with self.lock:
            self.frames.clear()

    def _preview(self, sid, p):
        sec, n = self.sections[sid]
        pv = self.pv
        with self.lock:
            pv.update(busy=True, error="", stage=None)
        self._tell()
        # cells found before with these settings: shown at once (the picture's detail follows when it is decoded)
        q = cd.Params.from_dict(p.as_dict())
        if self.peak_seen is not None:
            q.threshold = max(float(self.hard_min()), q.threshold)
        early = self._cached_cells(sid, q)
        if early is not None:
            self.view._broadcast({"kind": "detect_cells", "id": sid, "preview": True, "cells": self._cells_message(early, n),
                                  "params": {"channel": q.channel, "threshold": q.threshold, "min_um": q.min_um, "max_um": q.max_um,
                                             "mode": q.mode, "min_peak": q.min_peak}})
        size = "full" if p.skip == 0 else "half"
        if pv["id"] != sid or pv["skip"] != p.skip or pv["img"] is None:
            self._stash_frame()
            with self.lock:
                kept = self.frames.pop((sid, p.skip), None)
            if kept is not None:                        # (a section seen lately: nothing to read or decode)
                with self.lock:
                    pv.update(kept, id=sid, skip=p.skip, cells=None, cells_p=None)
                self._tell()
        if pv["id"] != sid or pv["skip"] != p.skip or pv["img"] is None:
            with self.lock:
                pv.update(id=sid, skip=p.skip, img=None, sig=None, filled=None, peaks=None, basins=None, basins0=None, peaks_m=None, key_pm=None,
                          cells=None, cells_p=None, key_sig=None, key_pk=None, levels=None, dims=None, display={})
            self._trim_frames(_frame_bytes(pv) or (self.W * self.H * 2 * max(1, self.stack.channels) >> 2 * p.skip))
            self._stage("Reading the section's picture from the JPX (the whole frame: slow over a network drive)")
            t0 = time.time()
            stream, frame = cd.read_stream(self.jpx, self.boxes[sec.frame], p.skip)
            t1 = time.time()
            self._stage(f"Decoding the picture at {size} size")
            img = cd.decode(stream, p.skip, frame)
            del stream
            t2 = time.time()
            peak = int(img[::4, ::4].max()) if img.size else 0       # (a sample: 12 vs 16 bits shows in any)
            with self.lock:
                self.peak_seen = peak if self.peak_seen is None else max(self.peak_seen, peak)
                self.gen_count += 1                # (never reused: a kept section brings its own gen back)
                pv.update(img=img, gen=self.gen_count, dims=[int(img.shape[1]), int(img.shape[0])])
                self.times[p.skip].update(read=t1 - t0, decode=t2 - t1)
            self._tell()                       # (the page can show the section's tiles while its cells are found)
            if self._superseded():
                return
        img, px = pv["img"], self.px * 2 ** p.skip
        p.threshold = max(float(self.hard_min()), p.threshold)     # (the floor known now: a frame has been decoded)
        key_sig = (p.channel, p.background_um, p.smooth_um, p.fill_um)
        tf = time.time()
        if pv["key_sig"] != key_sig:
            self._stage("Measuring each pixel against its surroundings (done again only when the channel, surroundings, "
                        "gaps filled or smoothing change)")
            ch = cd.channel_of(img, p.channel)
            filled = {}
            sig = cd.signal_image(ch, px, p, filled)
            tissue = ch[::8, ::8]
            tissue = tissue[tissue > 0]
            lv = [float(np.percentile(tissue, 1)), float(np.percentile(tissue, 99.9))] if tissue.size else [0.0, 65535.0]
            s_t = sig[::8, ::8]
            in_tissue = s_t[ch[::8, ::8] > 0]          # (the signal over the tissue, zeros too: what its picture shows)
            s_t = s_t[s_t > 0]
            with self.lock:
                self.gen_count += 1
                pv.update(sig=sig, filled=filled or None, key_sig=key_sig, key_pk=None, peaks=None, basins=None, basins0=None, key_pm=None, peaks_m=None,
                          sig_gen=self.gen_count,
                          levels={"display": lv, "signal_max": float(np.percentile(s_t, 99.99)) if s_t.size else 65535.0,
                                  "prepare_floor": float(np.percentile(in_tissue, 100 - FLOOR_TISSUE_PCT)) if in_tissue.size else 0.0,
                                  "low_floor": float(np.percentile(in_tissue, 100 - LOW_TISSUE_PCT)) if in_tissue.size else 0.0,
                                  "signal_white": max(1.0, float(np.percentile(in_tissue, 99.5))) if in_tissue.size else 65535.0})
            if self._superseded():
                return
        # the basins: prepared once with the peaks of a cd.BASE_MIN_UM smallest cell (basins0), and for a larger smallest
        # cell regrouped to its own peaks (peaks_m: about 2 s), never prepared again for it (cd.regroup)
        base = cd.base_um(p.min_um)
        if pv["key_pk"] != base:
            self._stage("Finding the bright spots (done again only when the channel, surroundings, gaps filled or smoothing change)")
            peaks = cd.find_peaks(pv["sig"], px, base)
            with self.lock:
                pv.update(peaks=peaks, key_pk=base, basins=None, basins0=None)
            if self._superseded():
                return
        if p.min_um > base and pv["key_pm"] != p.min_um:
            self._stage("Finding the bright spots for this smallest cell size (a few seconds)")
            peaks_m = cd.find_peaks(pv["sig"], px, p.min_um)
            with self.lock:
                pv.update(peaks_m=peaks_m, key_pm=p.min_um, basins=None)
            if self._superseded():
                return
        B = pv.get("basins0")
        # (prepared once, for every threshold down to the floor: FLOOR_TISSUE_PCT % of the tissue, or this one if lower)
        floor = max(float(self.hard_min()), min(p.threshold, (pv["levels"] or {}).get("prepare_floor", p.threshold)))
        if B is None or p.threshold < B.floor:
            self._stage("Preparing the cells for this brightness and lower ones (after this, brightness and diameter "
                        "changes show at once)")
            try:                                          # (stops as soon as a newer request is waiting: see _superseded)
                B = cd.prepare_basins(pv["sig"], px, base, floor, pv["peaks"],
                                      should_stop=self._superseded)
            except cd.Stopped:
                return
            with self.lock:
                pv.update(basins0=B, basins=None)
            if self._superseded():
                return
        if pv["basins"] is None or pv.get("basins_src") is not B or pv.get("basins_um") != p.min_um:
            Bm = B if p.min_um <= base else cd.regroup(B, pv["peaks_m"], px, p.min_um)
            with self.lock:
                self.gen_count += 1
                pv.update(basins=Bm, basins_um=p.min_um, basins_src=B, bgen=self.gen_count)
        B = pv["basins"]
        # (milliseconds: any threshold or size above the floor. Those too dim at their brightest (min_peak) are shown in grey)
        cells = cd.cells_at(B, px, replace(p, min_peak=0.0), scale=2 ** p.skip)
        if p.min_peak > 0:
            ok, rows = cells["strength"] >= p.min_peak, _per_cell(cells)
            dim = {k: cells[k][~ok] for k in rows}
            cells = {k: cells[k][ok] for k in rows}
            cells["dim"] = self._st(dim)
        if self._superseded():                            # (outdated already: a low threshold's many cells are not sent)
            return
        with self.lock:
            if not self.times[p.skip].get("find") or key_sig != pv.get("timed_key"):
                self.times[p.skip]["find"] = time.time() - tf + 4.0     # (+ the run's channel means and atlas positions)
                pv["timed_key"] = key_sig
            pv.update(cells=cells, cells_p=p.as_dict(), busy=False, stage=None)
            self.cell_cache[(sid, _pkey(p.as_dict()))] = cells
            self.cell_cache.move_to_end((sid, _pkey(p.as_dict())))
            while len(self.cell_cache) > CELL_CACHE_MAX:
                self.cell_cache.popitem(last=False)
        self.view._broadcast({"kind": "detect_cells", "id": sid, "preview": True, "cells": self._cells_message(cells, n),
                              "params": {"channel": p.channel, "threshold": p.threshold, "min_um": p.min_um, "max_um": p.max_um,
                                         "mode": p.mode, "min_peak": p.min_peak}})
        self._tell()

    def _st(self, cells):
        """[[s, t, diameter um, strength, mean signal (if known)], ...] in the section's texture units."""
        st = np.column_stack([(cells["u"] + 0.5) / self.W, (cells["v"] + 0.5) / self.H, cells["diameter_um"], cells["strength"]] +
                             ([cells["mean_signal"]] if "mean_signal" in cells else []))
        return np.round(st, 6).tolist()

    def _cells_message(self, cells, n):
        """st: the cells (_st); atlas: their atlas positions; dim: a preview's cells left out for their peak (Params.min_peak), as st."""
        u, v = cells["u"] + 0.5, cells["v"] + 0.5
        atlas = self.reg.frame_to_atlas(n, np.column_stack([u, v])) if len(u) else np.zeros((0, 3))
        out = {"st": self._st(cells), "atlas": np.round(atlas, 1).tolist()}
        if cells.get("dim"):
            out["dim"] = cells["dim"]
        return out

    def _outside(self, pv):
        """The black outside the section's outline, 1 of every OUTSIDE_STEP pixels of the decoded frame (bool): black in
        every channel, over more than about 40 um, and reaching the frame's edge. A black spot within the tissue (a vessel a
        subtracted channel lost) is not it. Kept for the frame last asked for."""
        got = getattr(self, "_outside_cache", None)
        if got is not None and got[0] == pv["gen"]:
            return got[1]
        some = pv["img"][::OUTSIDE_STEP, ::OUTSIDE_STEP]
        out = _outside_mask(some, self.px * 2 ** (pv["skip"] or 0) * OUTSIDE_STEP)
        self._outside_cache = (pv["gen"], out)
        return out

    def _small(self, sid, channel):
        """(the section's small picture (every channel), its levels for this channel as _display_levels takes them), or None:
        only a picture of the JPX's own frame, whose channels are the ones searched."""
        sec = self.sections[sid][0] if sid in self.sections else None
        if sec is None or sec.frame not in getattr(self.sia, "frame_previews", ()):
            return None
        got = self.sia.previews.get(sec.frame)
        if got is None:
            return None
        img = got[0]
        if not 0 <= channel < (1 if img.ndim == 2 else img.shape[2]):
            return None
        v = cd.channel_of(img, channel)
        v = v[v > 0]
        return img, (float(np.percentile(v, 1)), float(np.percentile(v, 99.9))) if v.size else (0.0, 65535.0)

    def small_png(self, query, data):
        """A section's small picture in one channel (RGBA PNG, transparent outside the tissue), made at once from the picture
        held for the page: shown until the section is read and its tiles come, so that another channel, or all of them, are
        not taken for the one searched. lo, hi: as the tiles'; without them, the small picture's own, corrected by what the
        last section read showed (small_gain: averaging dims the brightest spots)."""
        import cv2
        try:
            sid, channel = str(query.get("id")), int(query.get("channel", -1))
            own = (float(query["lo"]), float(query["hi"])) if "lo" in query and "hi" in query else None
        except ValueError:
            return b"", "text/plain", 400
        got = self._small(sid, channel)
        if got is None:
            return b"", "text/plain", 404
        img, (lo, hi) = got
        if own:
            lo, hi = own
        else:
            a, b = self.small_gain.get(channel, (1.0, 1.0))
            lo, hi = lo * a, hi * b
        g = np.clip((cd.channel_of(img, channel).astype(np.float32) - lo) * (255.0 / max(1.0, hi - lo)), 0, 255).astype(np.uint16)
        color = self.stack.channel_info[channel].color if channel < len(self.stack.channel_info) else (255, 255, 255)
        alpha = np.where(_outside_mask(img, self.W * self.px / img.shape[1]), 0, 255).astype(np.uint8)
        rgba = np.dstack([(g * c // 255).astype(np.uint8) for c in color] + [alpha])
        ok, enc = cv2.imencode(".png", cv2.cvtColor(rgba, cv2.COLOR_RGBA2BGRA), [cv2.IMWRITE_PNG_COMPRESSION, 1])
        return enc.tobytes(), "image/png", 200

    def tile_png(self, query, data):
        """One tile of the previewed section's channel, as an RGBA PNG (transparent outside the tissue, and only there: the
        small picture of the section is under the tiles, and showed through black spots within it): TILE x TILE pixels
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
        if query.get("show") == "over":
            return self._over_tile(pv, query, channel, L, x, y)
        # show=fill: the dark gaps filled for that signal, at the brightness they were filled to, see-through elsewhere
        signal, fill = query.get("show") == "signal", query.get("show") == "fill"
        if (signal or fill) and (pv["sig"] is None or not pv["key_sig"] or pv["key_sig"][0] != channel
                       or str(pv["sig_gen"]) != query.get("sg") or fill and not pv.get("filled")):
            return b"", "text/plain", 404
        # lo, hi: the page's own black and white levels (the histogram's sliders); without them, the automatic ones
        try:
            own = (float(query["lo"]), float(query["hi"])) if "lo" in query and "hi" in query else None
        except ValueError:
            own = None
        key = (pv["id"], gen, channel, L, x, y) + ((query["show"], pv["sig_gen"]) if signal or fill else ()) + (own or ())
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
            if fill:
                g_ = cd.FILL_STEP
                part = np.s_[y0 // g_:-(-y1 // g_), x0 // g_:-(-x1 // g_)]
                how = cv2.INTER_AREA if f > g_ else cv2.INTER_LINEAR
                shown, share = (cv2.resize(pv["filled"][k][part].astype(np.float32), size, interpolation=how) for k in ("level", "share"))
            if own:
                lo, hi = own
            g = np.clip((shown.astype(np.float32) - lo) * (255.0 / max(1.0, hi - lo)), 0, 255).astype(np.uint16)
            o = self._outside(pv)
            ys = np.minimum((y0 + (np.arange(size[1]) + 0.5) * f).astype(int), h - 1) // OUTSIDE_STEP
            xs = np.minimum((x0 + (np.arange(size[0]) + 0.5) * f).astype(int), w - 1) // OUTSIDE_STEP
            alpha = np.where((crop > 0) | ~o[np.ix_(ys, xs)], 255, 0).astype(np.uint8)
            if fill:
                a, b = FILL_SHOWN
                alpha = (np.clip((share / 255 - a) / (b - a), 0, 1) * alpha).astype(np.uint8)
            rgba = np.dstack([(g * c // 255).astype(np.uint8) for c in color] + [alpha])
            ok, enc = cv2.imencode(".png", cv2.cvtColor(rgba, cv2.COLOR_RGBA2BGRA), [cv2.IMWRITE_PNG_COMPRESSION, 1])
            png = enc.tobytes()
            with self.lock:
                if pv["gen"] == self.pv["gen"]:
                    self.tile_cache[key] = png
                    while len(self.tile_cache) > TILE_CACHE:
                        self.tile_cache.pop(next(iter(self.tile_cache)))
        return png, "image/png", 200

    def _pieces(self, pv, thr, mode, min_um, max_um):
        """The previewed section's pixels over threshold thr (row order: linear indices in the decoded frame) and, for
        each, its piece (a cell candidate: as cells_at makes them, per `mode`); by piece, whether it passed the size
        limits, and its brightest pixel. The last one asked for is kept (the over-threshold tiles of one view all ask the same)."""
        key = (pv["id"], pv.get("bgen"), thr, mode, min_um, max_um)
        got = getattr(self, "_pieces_cache", None)
        if got is not None and got[0] == key:
            return got[1]
        B = pv["basins"]
        m = B.pix_v > thr
        if mode != "cytoplasmic" and B.unit_group is not None:
            comp, n = cd._units_at(B, thr)
            lab = comp[B.unit_pix[m]]
        else:
            lab, n = B.pix_b[m].astype(np.int64), len(B.peak_x)
        cnt = np.bincount(lab, minlength=n)
        px = self.px * 2 ** (pv["skip"] or 0)
        ok = (cnt >= math.pi * (min_um / px / 2) ** 2) & (cnt <= math.pi * (max_um / px / 2) ** 2)
        lin = B.pix_y[m].astype(np.int64) * B.shape[1] + B.pix_x[m]
        peak = np.zeros(n, B.pix_v.dtype)
        np.maximum.at(peak, lab, B.pix_v[m])
        out = (lin, lab, ok, peak)
        self._pieces_cache = (key, out)
        return out

    def outlines(self, query, data):
        """The preview's cells outlined along their pixels' edges, in the part x0..x1, y0..y1 of the decoded frame (at most
        OUTLINES_MAX pixels a side), for the preview's basins (bg = their bgen) and the page's settings, as the over-threshold
        tiles': {"cells": {"v": [x, y0, y1, ...], "h": [y, x0, x1, ...]}, "dim": the same for those under the minimum peak}."""
        with self.lock:
            pv = dict(self.pv)
        try:
            bg, x0, y0, x1, y1 = (int(query[k]) for k in ("bg", "x0", "y0", "x1", "y1"))
            thr, least = int(math.floor(float(query["thr"]))), float(query.get("peak", 0))
            min_um, max_um, mode = float(query["min"]), float(query["max"]), query.get("mode", "nuclear")
        except (KeyError, TypeError, ValueError):
            return b"", "text/plain", 400
        B = pv["basins"]
        if B is None or pv["id"] != query.get("id") or bg != pv.get("bgen") or pv.get("basins_um") != min_um or thr < B.floor:
            return b"", "text/plain", 404
        h, w = B.shape
        x0, y0, x1, y1 = max(0, x0), max(0, y0), min(w, x1), min(h, y1)
        if not (0 < x1 - x0 <= OUTLINES_MAX and 0 < y1 - y0 <= OUTLINES_MAX):
            return b"", "text/plain", 400
        lin, lab, ok, peak = self._pieces(pv, thr, mode, min_um, max_um)
        # (each pixel's cell, with a pixel more on every side: an edge is where it changes; -1: none)
        a, b = np.searchsorted(lin, max(0, y0 - 1) * w), np.searchsorted(lin, min(h, y1 + 1) * w)
        py, px = np.divmod(lin[a:b], w)
        in_ = (px >= x0 - 1) & (px <= x1) & ok[lab[a:b]]
        L = np.full((y1 - y0 + 2, x1 - x0 + 2), -1, np.int64)
        L[py[in_] - y0 + 1, px[in_] - x0 + 1] = lab[a:b][in_]
        kind = np.where(L < 0, 0, np.where(peak[L] >= least, 2, 1))                    # (2: a cell; 1: under the minimum peak)
        out = {}
        for name, k in (("cells", 2), ("dim", 1)):
            out[name] = {}
            for way, lb, kd, e0, r0 in (("v", L[1:-1], kind[1:-1], x0, y0), ("h", L[:, 1:-1].T, kind[:, 1:-1].T, y0, x0)):
                # edge[r, e]: between pixels e - 1 and e of row r (a column, for "h"), as runs along r
                edge = (lb[:, 1:] != lb[:, :-1]) & (np.maximum(kd[:, 1:], kd[:, :-1]) == k)
                pad = np.zeros((1, edge.shape[1]), np.int8)
                step = np.diff(np.concatenate([pad, edge.astype(np.int8), pad]), axis=0).T
                e, begin = np.nonzero(step == 1)
                end = np.nonzero(step == -1)[1]
                out[name][way] = np.column_stack([e + e0, begin + r0, end + r0]).ravel().tolist()
        return out

    def _over_tile(self, pv, query, channel, L, x, y):
        """show=over: a see-through tile of the pixels over the threshold (pale red), each piece outlined (deeper red;
        a cell candidate split in two shows its seam), for the preview's current basins (bg = their bgen) and the page's
        threshold, mode and sizes. Zoomed out (level > 0): the share of each shown pixel over the threshold, no outlines."""
        import cv2
        try:
            bg, thr = int(query.get("bg", -1)), int(math.floor(float(query["thr"])))
            min_um, max_um, mode = float(query["min"]), float(query["max"]), query.get("mode", "nuclear")
        except (KeyError, TypeError, ValueError):
            return b"", "text/plain", 400
        B = pv["basins"]
        if B is None or bg != pv.get("bgen") or pv.get("basins_um") != min_um or thr < B.floor:
            return b"", "text/plain", 404
        key = ("over", pv["id"], pv["gen"], bg, thr, mode, min_um, max_um, L, x, y)
        with self.lock:
            png = self.tile_cache.pop(key, None)
            if png is not None:
                self.tile_cache[key] = png
                return png, "image/png", 200
        h, w = B.shape
        f = 2 ** L
        x0, y0 = x * TILE * f, y * TILE * f
        x1, y1 = min(w, x0 + TILE * f), min(h, y0 + TILE * f)
        if x1 <= x0 or y1 <= y0:
            return b"", "text/plain", 404
        lin, lab, _ok, _peak = self._pieces(pv, thr, mode, min_um, max_um)
        a, b = np.searchsorted(lin, y0 * w), np.searchsorted(lin, y1 * w)
        py, px_ = np.divmod(lin[a:b], w)
        inx = (px_ >= x0) & (px_ < x1)
        py, px_, lb = py[inx] - y0, px_[inx] - x0, lab[a:b][inx]
        tw, th = -(-(x1 - x0) // f), -(-(y1 - y0) // f)
        rgba = np.zeros((th, tw, 4), np.uint8)
        if f == 1:
            labels = np.full((th, tw), -1, np.int64)
            labels[py, px_] = lb
            on = labels >= 0
            edge = np.zeros_like(on)                # (a piece's own pixel next to one not of it: its outline)
            edge[1:] |= on[1:] & (labels[1:] != labels[:-1]); edge[:-1] |= on[:-1] & (labels[:-1] != labels[1:])
            edge[:, 1:] |= on[:, 1:] & (labels[:, 1:] != labels[:, :-1]); edge[:, :-1] |= on[:, :-1] & (labels[:, :-1] != labels[:, 1:])
            rgba[on] = (255, 70, 70, 80)
            rgba[edge] = (255, 40, 40, 210)
        else:
            share = np.bincount((py // f) * tw + px_ // f, minlength=tw * th).reshape(th, tw) / float(f * f)
            rgba[..., 0], rgba[..., 1], rgba[..., 2] = 255, 70, 70
            rgba[..., 3] = np.clip(share * 110, 0, 110).astype(np.uint8)
        ok_, enc = cv2.imencode(".png", cv2.cvtColor(rgba, cv2.COLOR_RGBA2BGRA), [cv2.IMWRITE_PNG_COMPRESSION, 1])
        png = enc.tobytes()
        with self.lock:
            if pv["gen"] == self.pv["gen"]:
                self.tile_cache[key] = png
                while len(self.tile_cache) > TILE_CACHE:
                    self.tile_cache.pop(next(iter(self.tile_cache)))
        return png, "image/png", 200

    def value_at(self, data):
        """The previewed section's value at one point, for the 2D status line: {id, gen, channel, s, t (texture units),
        show: picture | signal} -> {"value"}: the channel there, or its brightness above the surroundings (as the preview
        measured it). {"error"} if the section, frame or signal is not the one held now, or the point is outside it."""
        with self.lock:
            pv = dict(self.pv)
        try:
            gen, channel, s, t = int(data.get("gen", -1)), int(data.get("channel", -1)), float(data["s"]), float(data["t"])
        except (KeyError, TypeError, ValueError):
            return {"error": "bad request"}
        if pv["img"] is None or pv["id"] != str(data.get("id")) or gen != pv["gen"]:
            return {"error": "not this section"}
        k = 2 ** (pv["skip"] or 0)                    # (full-size frame pixels -> the decoded ones)
        x, y = int(round((s * self.W) / k - 0.5)), int(round((t * self.H) / k - 0.5))
        img = pv["img"]
        if not (0 <= y < img.shape[0] and 0 <= x < img.shape[1]):
            return {"error": "outside"}
        if data.get("show") == "signal":
            if pv["sig"] is None or not pv["key_sig"] or pv["key_sig"][0] != channel:
                return {"error": "not measured yet"}
            return {"value": int(pv["sig"][y, x])}
        return {"value": int(cd.channel_of(img, channel)[y, x])}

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
                sid = self.pv["id"]
            small = self._small(sid, channel)
            if small is not None and min(small[1]) > 0:
                self.small_gain[channel] = (got[0] / small[1][0], got[1] / small[1][1])
        return got

    def results_json(self, query, data):
        import json
        with self.lock:
            items = {mid: list(res.items()) for mid, res in self.results.items()}
        body = {"markers": {mid: {sid: self._cells_message(r, self.sections[sid][1]) for sid, r in its}
                            for mid, its in items.items()}}
        return json.dumps(body).encode(), "application/json", 200

    # ---- keep: the preview's cells as a run's -------------------------------------------------------------------------
    def keep(self):
        """The previewed section's cells, as shown (its settings), kept as a run would keep them: with every channel's
        mean and atlas positions. Returns an error text, or ""."""
        with self.lock:
            pv = dict(self.pv)
            if self.run["running"]:
                return "A run is going: wait for it to finish (or stop it)."
        if pv["busy"] or pv["cells"] is None or not pv.get("cells_p") or pv["basins"] is None or pv["img"] is None:
            return "The preview is not ready: wait for its cells."
        sid, n = pv["id"], self.sections[pv["id"]][1]
        p = cd.Params.from_dict(pv["cells_p"])
        cells = cd.cells_at(pv["basins"], self.px * 2 ** p.skip, p, img=pv["img"], scale=2 ** p.skip)
        u, v = cells["u"] + 0.5, cells["v"] + 0.5
        cells["atlas"] = self.reg.frame_to_atlas(n, np.column_stack([u, v])) if len(u) else np.zeros((0, 3))
        with self.lock:
            mid = self.active
            self.results[mid][sid] = cells
            self._forget_cell_edits(mid, sid)
            self.result_params[mid][sid] = p.as_dict()
            self.tuned.pop(mid, None)
            self._cells_changed()
        self.view._broadcast({"kind": "detect_cells", "id": sid, "preview": False, "marker": mid,
                              "cells": self._cells_message(cells, n)})
        self._tell()
        return ""

    # ---- the run -----------------------------------------------------------------------------------------------------
    def start_run(self, p):
        """The selected marker's every section not yet found with exactly these settings (kept ones are, and stay); its
        others' cells go (the other markers' stay as they are)."""
        q = p.as_dict()
        with self.lock:
            if self.run["running"]:
                return
            self.cancel_flag.clear()
            mid = self.active
            self._marker(mid)["params"] = q
            self.tuned.pop(mid, None)
            res, rq = self.results[mid], self.result_params[mid]
            # (a run erases the marker's cells, hand-placed points and hand edits too (user, 2026-12-07): only sections found
            # with exactly these settings and not edited by hand since are kept, as finding them again gives the same cells)
            keep = [sid for sid in self.order if sid in res and rq.get(sid) == q]
            self.results[mid] = {sid: res[sid] for sid in keep}
            self.result_params[mid] = {sid: q for sid in keep}
            for sid in set(res) - set(keep):
                self._forget_cell_edits(mid, sid)
            todo = [sid for sid in self.order if sid not in keep]
            self.unexported_before_run = self.unexported
            self._cells_changed()
            self.run = {"running": True, "done": len(keep), "total": len(self.order), "reused": len(keep),
                        "cells": int(sum(len(r["u"]) for r in self.results[mid].values())), "started": time.time(),
                        "error": "", "params": q, "finished": False, "eta": None, "marker": mid}
        self.clear_frames()                    # (the run needs the memory: a few frames at once)
        self.view._broadcast({"kind": "detect_clear", "marker": mid, "keep": keep})
        threading.Thread(target=self._run, args=(p, todo, mid), daemon=True, name="detect-run").start()
        self._tell()

    def pool_size(self, skip, n=None):
        """How many helper processes a run of n sections may use: HELPER_THREADS cores each, and what fits in the free memory, leaving
        the preview's reserve (_trim_frames). 1 or less: none."""
        import sys
        import neuroinfo_stack as ns
        if getattr(sys, "frozen", False):
            return 0
        k = min((os.cpu_count() or 1) // HELPER_THREADS, len(self.order) if n is None else n)
        avail, total = ns.available_memory(), ns.total_memory()
        if avail is None:
            return min(k, 2)
        st = self.stack
        frame = st.canvas_w * st.canvas_h * max(1, int(st.channels)) * (2 if st.bit_depth > 8 else 1) / 4 ** skip
        reserve = max(FRAME_CACHE_RESERVE_MIN, FRAME_CACHE_RESERVE * total) if total else FRAME_CACHE_RESERVE_MIN
        with self.lock:                         # (the preview's decoded frames go when a run starts: clear_frames)
            kept = sum(f["img"].nbytes for f in self.frames.values() if f.get("img") is not None)
        return min(k, int((avail + kept - reserve) // (HELPER_FRAMES * frame + HELPER_BASE)))

    def _run(self, p, todo, mid):
        """(worker) The run: in helper processes, and what they could not do (or all, without them) in this one."""
        errors, failed = [], False
        try:
            left = self._run_helpers(p, todo, mid, errors)
            if left and not self.cancel_flag.is_set():
                self._run_here(p, left, mid, errors)
        except Exception as e:                  # (never left as running: the page would wait for it for good)
            failed = True
            with self.lock:
                self.run["error"] = f"The run stopped: {type(e).__name__}: {e}"
            raise
        finally:
            with self.lock:
                self.run.update(running=False, finished=not failed and not self.cancel_flag.is_set(), eta=None)
            self._tell()

    def _run_helpers(self, p, todo, mid, errors):
        """The sections' cells found in helper processes (detect_pool). Returns the sections still to do: all of them if there can be no
        helpers, those under way if the helpers die, and those a helper had too little memory for."""
        workers = self.pool_size(p.skip, len(todo))
        if workers < 2:
            return todo
        try:
            import detect_pool
            pool = detect_pool.FindPool(workers, HELPER_THREADS)
        except Exception as e:
            print(f"Finding cells in this process ({type(e).__name__}: {e})", flush=True)
            return todo
        from concurrent.futures import FIRST_COMPLETED, wait
        from concurrent.futures.process import BrokenProcessPool
        started, going, rest, left, done = time.time(), {}, list(todo), [], 0
        try:
            while (rest or going) and not self.cancel_flag.is_set():
                # (one more than there are helpers: read already when one of them is free)
                if rest and len(going) <= workers:
                    sid = rest.pop(0)
                    try:
                        stream, _ = cd.read_stream(self.jpx, self.boxes[self.sections[sid][0].frame], p.skip)
                        going[pool.submit(stream, p.as_dict(), self.px)] = sid
                        del stream
                    except BrokenProcessPool:
                        left.append(sid)
                        raise
                    except Exception as e:
                        self._section_done(mid, sid, errors, e)
                    ready = wait(going, timeout=0).done if going else ()
                else:
                    ready = wait(going, timeout=0.2, return_when=FIRST_COMPLETED).done
                for f in ready:
                    sid = going.pop(f)
                    try:
                        cells = f.result()[0]
                    except BrokenProcessPool:
                        left.append(sid)
                        raise
                    except MemoryError:
                        left.append(sid)                  # (again by itself, with more memory free)
                        continue
                    except Exception as e:
                        self._section_done(mid, sid, errors, e)
                        continue
                    done += 1
                    try:
                        self._section_found(p, mid, sid, cells)
                        self._section_done(mid, sid, errors)
                    except Exception as e:
                        self._section_done(mid, sid, errors, e)
            if done >= workers and not left and not self.cancel_flag.is_set():
                self.pace[p.skip] = (time.time() - started) / done
        except BrokenProcessPool as e:
            if not self.cancel_flag.is_set():
                print(f"A helper process ended ({e}): the other sections are searched in this process", flush=True)
            left += list(going.values()) + rest
        finally:
            pool.close(cancel=self.cancel_flag.is_set() or bool(left))
        return sorted(left, key=todo.index)

    def _section_found(self, p, mid, sid, cells):
        """A section's cells from the run: placed in the atlas, kept, and told to the page."""
        n = self.sections[sid][1]
        u, v = cells["u"] + 0.5, cells["v"] + 0.5
        cells["atlas"] = self.reg.frame_to_atlas(n, np.column_stack([u, v])) if len(u) else np.zeros((0, 3))
        with self.lock:
            if mid in self.results:               # (not if the marker was deleted meanwhile)
                self.results[mid][sid] = cells
                self.unsaved = self.unexported = True      # (also after a save while it runs)
                self.change_gen += 1
                self._forget_cell_edits(mid, sid)
                self.result_params[mid][sid] = p.as_dict()
        self.view._broadcast({"kind": "detect_cells", "id": sid, "preview": False, "marker": mid,
                              "cells": self._cells_message(cells, n)})

    def _section_done(self, mid, sid, errors, err=None):
        sec, n = self.sections[sid]
        with self.lock:
            if err is not None:
                errors.append(f"section {n} ({sec.name}): {err}")
            self.run["done"] += 1
            self.run["cells"] = int(sum(len(r["u"]) for r in self.results.get(mid, {}).values()))
            self.run["error"] = (f"{len(errors)} section(s) failed; first: {errors[0]}" if errors else "")
        self._tell()

    def _run_here(self, p, todo, mid, errors):
        """The run in this process's threads: where helper processes can't be used, or failed."""
        q_read, q_dec = queue.Queue(maxsize=1), queue.Queue(maxsize=1)
        stop = object()
        timing = {"read": [], "decode": [], "find": []}

        def reader():
            for sid in todo:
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

        def finder():
            while True:
                item = q_dec.get()
                if item is stop:
                    break
                if self.cancel_flag.is_set():
                    continue                              # (let the other threads finish their item and stop)
                sid, img, err = item
                if err is None:
                    try:
                        t = time.time()
                        sig = cd.signal_image(cd.channel_of(img, p.channel), px, p)
                        cells = cd.find_cells(sig, px, p, img=img, scale=2 ** p.skip)
                        del sig
                        timing["find"].append(time.time() - t)
                        self._section_found(p, mid, sid, cells)
                    except MemoryError:
                        err = MemoryError("not enough memory")
                    except Exception as e:
                        err = e
                del img
                self._section_done(mid, sid, errors, err)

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

    # ---- export: NeuroInfo's _points.csv -------------------------------------------------------------------------------
    def _export_groups(self, reg, skip=()):
        """[(marker, [(section id, cells), ...])] for every marker with kept cells (but those in skip: hidden on the page),
        in the markers' order. Their atlas places are those of `reg`: the sections may have been moved since the cells were found."""
        skip = set(skip)
        with self.lock:
            groups = [(dict(m, found=self._found_with(m["id"])), [(sid, self.results[m["id"]][sid]) for sid in self.order if sid in self.results[m["id"]]])
                      for m in self.markers if m["id"] not in skip]
            # (copies, as they are now, so that a cell edited while the files are written can't change them half-way; and
            # the change count then: export_done)
            groups = [(m, [(sid, {k: (a.copy() if isinstance(a, np.ndarray) else a) for k, a in r.items()}) for sid, r in items])
                      for m, items in groups]
            for _m, items in groups:
                for sid, r in items:
                    uv = np.column_stack([np.asarray(r["u"]) + 0.5, np.asarray(r["v"]) + 0.5])
                    r["atlas"] = reg.frame_to_atlas(self.sections[sid][1], uv) if len(uv) else np.zeros((0, 3))
            gen = self.change_gen
        groups = [g for g in groups if g[1]]
        if not groups:
            raise ValueError("no cells to export: no shown marker has kept cells")
        return groups, gen

    def _write_settings(self, csv_path, csv_text, groups, always=False):
        """The settings the exported cells were found with, beside their _points.csv (and here, by its contents): loading it brings them
        back. None known: no such file, and an older export's under this name goes."""
        path = marker_settings.beside(csv_path)
        d = marker_settings.doc(Path(csv_path).name, marker_settings.sha(csv_text.encode("latin-1", "replace")),
                                [(m, m["found"], sum(len(r["u"]) for _sid, r in items)) for m, items in groups], self._channel_names(), always)
        if d is None:
            path.unlink(missing_ok=True)
            return
        _write_replacing(path, json.dumps(d, indent=1))
        marker_settings.remember_export(d)

    def _export_done(self, path, gen, reg):
        """(after the files are written) The file D names. A .csv alone, or only some of the markers, doesn't count as saved."""
        with self.lock:
            if self.change_gen == gen:
                self.saved_to, self.saved_kind = str(path), "export"
                self.saved_places = {n: reg.matrix(n).copy() for n in reg.sections}
            self._moved_told = self.moved_since_saved()

    def export(self, file_name, overwrite=False, skip=(), folder=None, summary=False):
        """The cells as a _points.csv; summary: and <stem>_summary.csv beside it (cells per region: summary_csv)."""
        name = os.path.basename(str(file_name).strip())
        if not name:
            raise ValueError("no file name")
        if not name.lower().endswith(".csv"):
            name += ".csv"
        path = Path(folder or self.export_folder) / name
        sum_path = path.with_name(name[:-4].removesuffix("_points") + "_summary.csv") if summary else None
        if not overwrite:
            there = [p for p in (path, sum_path, marker_settings.beside(path)) if p is not None and p.exists()]
            if there:
                raise FileExistsError("\n".join(str(p) for p in there))
        _check_not_open([p for p in (path, sum_path) if p is not None])
        reg = self.reg_now()                 # (one state of the sections for the whole export)
        groups, gen = self._export_groups(reg, skip)
        text = points_csv(groups, self.sections, reg, self.stack)
        if sum_path is not None:
            _write_replacing(sum_path, summary_csv(groups, self.sections, reg, self.stack))
        self._write_settings(path, text, groups)
        _write_replacing(path, text)
        self._export_done(path, gen, reg)

    def export_neuroinfo(self, file_name, overwrite=False, skip=(), folder=None, summary=False, aside=False):
        """A NeuroInfo data file of the run's cells, as NeuroInfo's own detection saves them, beside the JPX:
        '<name>.xml' (the JPX named in its images, a marker of points each: experiment um, d = strength), '<name>_transforms'
        (the transforms now shown, named after the JPX, as NeuroInfo keeps them beside a data file) and '<name>_points.csv';
        summary: and '<name>_summary.csv' (cells per region, as NeuroInfo's Map Experiment to Atlas: summary_csv).
        With every marker it is a whole set, as Save as writes, so the cells and the transforms count as saved. aside: the cells
        only are put away, before another folder's replace them (the transforms shown aren't this set's). Returns the XML's path."""
        name = os.path.basename(str(file_name).strip())
        for ext in (".xml", ".csv"):
            if name.lower().endswith(ext):
                name = name[:-len(ext)]
        name = name.removesuffix("_points")
        if not name:
            raise ValueError("no file name")
        folder = Path(folder or self.export_folder)
        xml_path, tf_folder, csv_path = folder / f"{name}.xml", folder / f"{name}_transforms", folder / f"{name}_points.csv"
        sum_path = folder / f"{name}_summary.csv" if summary else None
        # NeuroInfo's own files are never written over (as Step 6's Save): a name that is a NeuroInfo data file's, or whose
        # _transforms folder holds transforms not written here, is refused even with overwrite
        foreign = _foreign_neuroinfo(xml_path, tf_folder)
        if foreign:
            raise ValueError(f"{foreign} is NeuroInfo's own, not an export from here: it is never written over. Choose another name.")
        if not overwrite:                    # (says each one there already, one per line: the page lists them)
            there = [p for p in (xml_path, tf_folder, csv_path, sum_path, marker_settings.beside(csv_path)) if p is not None and p.exists()]
            if there:
                raise FileExistsError("\n".join(str(p) for p in there))
        jpx = Path(self.jpx)
        # (nothing is written while one of them is open in another program: NeuroInfo has its data file open)
        _check_not_open([p for p in (xml_path, csv_path, sum_path) if p is not None] + [tf_folder / f"{jpx.stem}s{n:08d}.txt" for n in self.reg.sections])
        editor = getattr(self.sia, "editor", None)
        snap = editor.snapshot_now() if editor is not None else None
        reg = snap["reg"] if snap is not None else self.reg_now()      # (one state of the sections for all the files)
        with self.lock:
            whole = not any(len(r["u"]) for mid in set(skip) & set(self.results) for r in self.results[mid].values())
        groups, gen = self._export_groups(reg, skip)
        xml = neuroinfo_xml(groups, self.sections, reg, self.stack, jpx.name, len(self.boxes))
        csv_text = points_csv(groups, self.sections, reg, self.stack)
        sum_text = summary_csv(groups, self.sections, reg, self.stack) if sum_path is not None else None
        import atlas_alignment as aa
        import atlas_edit as ae
        aa.write_transforms(reg, tf_folder, stack_name=jpx.stem)
        # (the anchors as Step 6 has them now, so that Step 6 opening this folder shows them; none: no file, and one an
        # earlier export left there goes)
        anchors_file = tf_folder / ae.ANCHOR_FILE
        if editor is not None and editor.anchors:
            anchors_file.write_text(editor.anchor_doc(jpx.stem), encoding="utf-8")
        elif anchors_file.is_file():
            anchors_file.unlink()
        ae._add_saved_folder(tf_folder)       # (ours from now on: a later export under this name may write over it)
        self._write_settings(csv_path, csv_text, groups, always=True)
        for path, text in ((sum_path, sum_text), (csv_path, csv_text), (xml_path, xml)):   # (the XML last: NeuroInfo opens it)
            if path is not None:
                _write_replacing(path, text)
        if whole:
            self._in_set(csv_path, gen, {n: reg.matrix(n).copy() for n in reg.sections}, "export", path=xml_path)
            if snap is not None and not aside:
                editor.mark_saved(tf_folder, snap)
        else:
            self._export_done(xml_path, gen, reg)
        return xml_path


EXPORT_MARK = "Cells found by the Section Assembler (Step 6, cell detection)"      # (our XMLs' description)


def _is_color(c):
    return len(c) == 7 and c[0] == "#" and all(ch in "0123456789abcdefABCDEF" for ch in c[1:])


def _open_elsewhere_message(path):
    return (f"{Path(path).name} is open in another program (NeuroInfo keeps a data file open while it is loaded), so it "
            "can't be written over. Close it there, then export again.")


def _check_not_open(paths):
    """Raises OSError saying so if one of these files (those there already) is open in another program. Windows: a file
    another program has open can't be renamed (nor replaced), so each is renamed and back again; a sharing lock that still
    lets it be renamed shows when it is opened for writing."""
    for p in map(Path, paths):
        if not p.is_file():
            continue
        probe = p.with_name(p.name + ".probe")
        try:
            os.rename(p, probe)
        except OSError:
            raise OSError(_open_elsewhere_message(p)) from None
        try:
            os.rename(probe, p)
        except OSError as e:
            raise OSError(f"{p.name} was renamed to {probe.name} to test it, and could not be renamed back ({e}): "
                          "rename it back by hand.") from None
        try:
            with open(p, "r+b"):
                pass
        except PermissionError:
            raise OSError(_open_elsewhere_message(p)) from None


def _norm(path):
    return os.path.normcase(os.path.abspath(str(path)))


def _count_in(points):
    """'1,234 cells', those of a _points.csv."""
    import transform_chooser
    try:
        n = sum(transform_chooser.count_points(points).values())
    except OSError:
        return "cells"
    return f"{n:,} cell{'s' * (n != 1)}"


def _write_replacing(path, text):
    """The text written beside the file first, then in its place (a failed write never leaves half a file); the partial
    file goes if it can't be put in place."""
    path = Path(path)
    tmp = path.with_name(path.name + ".partial")
    try:
        with open(tmp, "w", encoding="latin-1", errors="replace", newline="") as f:
            f.write(text)
        os.replace(tmp, path)
    except OSError as e:
        try:
            tmp.unlink()
        except OSError:
            pass
        if isinstance(e, PermissionError) and path.exists():
            raise OSError(_open_elsewhere_message(path)) from None
        raise


def _foreign_neuroinfo(xml_path, tf_folder):
    """The name of what an export under this name would write over that NeuroInfo made (not this program), or "": an
    .xml without our description, or a _transforms folder with transform files that Step 6 did not write (atlas_edit
    is_ours: its saves and these exports are remembered)."""
    import atlas_alignment as aa
    import atlas_edit as ae
    if xml_path.exists():
        try:
            with open(xml_path, "r", encoding="latin-1", errors="replace") as f:
                head = f.read(4096)
        except OSError:
            head = ""
        if EXPORT_MARK not in head:
            return xml_path.name
    if tf_folder.is_dir() and not ae.is_ours(tf_folder) and any(aa.FILE_RE.match(p.name) for p in tf_folder.iterdir()):
        return tf_folder.name
    return ""


FRAME_KEYS = ("img", "sig", "filled", "key_sig", "key_pk", "peaks", "basins", "basins0", "basins_um", "basins_src", "key_pm", "peaks_m", "levels", "dims", "display", "gen", "sig_gen", "timed_key")


# ---- a section's cells as rows: hand edits, and the points placed by hand kept through a run or Keep ------------------
def _per_cell(cells):
    """The keys of a section's cells that hold one row per cell."""
    k = len(cells["u"])
    return [key for key, a in cells.items() if isinstance(a, np.ndarray) and a.ndim >= 1 and len(a) == k]


def _no_cells():
    return {"u": np.zeros(0), "v": np.zeros(0), "diameter_um": np.zeros(0), "area_um2": np.zeros(0),
            "strength": np.zeros(0), "atlas": np.zeros((0, 3))}


def _blank(key, n, like):
    """n rows for a key the rows put in don't have: no channel values (NaN; the exports leave them out), else 0 / False."""
    like = np.asarray(like)
    if key == "channels":
        return np.full((n,) + like.shape[1:], np.nan)
    return np.zeros((n,) + like.shape[1:], like.dtype)


def _delete_rows(cells, idx):
    """The rows at idx taken out of cells; returned, {key: rows}."""
    rows = {}
    for key in _per_cell(cells):
        rows[key] = cells[key][idx].copy()
        cells[key] = np.delete(cells[key], idx, axis=0)
    return rows


def _outside_mask(img, px_um):
    """Where a picture (every channel; px_um a pixel) is the black outside the section's outline: see DetectionSession._outside."""
    import cv2
    dark = ((img if img.ndim == 2 else img.max(axis=2)) == 0).astype(np.uint8)
    k = max(3, int(round(40.0 / px_um)) | 1)
    disk = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k, k))
    _n, lab = cv2.connectedComponents(cv2.erode(dark, disk, borderType=cv2.BORDER_REPLICATE))
    edge = np.unique(np.concatenate([lab[0], lab[-1], lab[:, 0], lab[:, -1]]))
    out = np.isin(lab, edge[edge > 0]).astype(np.uint8)
    out = cv2.dilate(cv2.dilate(out, disk), disk) & dark             # (into its corners, where the disk does not fit)
    return cv2.dilate(out, np.ones((3, 3), np.uint8)) > 0            # (the pixels between two samples at its edge)


def _insert_rows(cells, idx, rows):
    """rows ({key: rows}) put back into cells at idx (ascending: each at its own place). A key only one side has is
    filled in on the other (_blank)."""
    k, n = len(cells["u"]), len(idx)
    for key in dict.fromkeys(_per_cell(cells) + list(rows)):
        a = cells[key] if key in cells else _blank(key, k, rows[key])
        r = rows[key] if key in rows else _blank(key, n, a)
        if key == "channels":
            a = a.astype(float)
        for j, i in enumerate(idx):
            a = np.insert(a, i, r[j], axis=0)
        cells[key] = a


def _pkey(q):
    """Settings (Params.as_dict) as a key: equal settings, equal keys."""
    return tuple(sorted((k, v if isinstance(v, str) else float(v)) for k, v in (q or {}).items()))   # (imported: the file)


def _frame_bytes(pv):
    """Memory a previewed section holds: its decoded frame, signal, peaks and basins."""
    total = 0
    for k in ("img", "sig"):
        a = pv.get(k)
        total += getattr(a, "nbytes", 0) if a is not None else 0
    total += sum(a.nbytes for a in (pv.get("filled") or {}).values())
    for k in ("peaks", "peaks_m"):
        total += sum(a.nbytes for a in pv.get(k) or ())
    B0, B = pv.get("basins0"), pv.get("basins")
    if B0 is not None:
        total += sum(getattr(B0, f).nbytes for f in ("peak_x", "peak_y", "peak_s", "pix_b", "pix_x", "pix_y", "pix_v"))
    if B is not None and B is not B0:                   # (a regrouped one shares B0's pixels: only its own groups count)
        total += sum(getattr(B, f).nbytes for f in ("peak_x", "peak_y", "peak_s", "pix_b"))
    return total


def neuroinfo_xml(groups, sections, reg, stack, jpx_name, slices):
    """NeuroInfo's data file text, as its own cell detection writes it (G12's files: ISO-8859-1, CRLF, the header copied
    as NeuroInfo writes it, an all-black thumbnail; a <marker> per marker (its symbol, colour, name), points 'x y z d':
    experiment um, x = px u, y = -px v, z = the section's depth, d = strength; NeuroInfo's own detections keep no section
    number either). groups: [(marker {"name", "color", "symbol"}, [(section id, cells), ...])]."""
    esc = lambda s: (str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;"))
    px = float(stack.pixel_um)
    L = ['<?xml version="1.0" encoding="ISO-8859-1"?>',
         '<mbf version="4.0" xmlns="https://www.mbfbioscience.com/filespecification"',
         ' xmlns:nl="https://www.mbfbioscience.com/filespecification"',
         ' appname="NeuroInfo" appversion="2024.1.1" apprrid="SCR_016788" insrrid="SCR_004314">',
         f'<description><![CDATA[{EXPORT_MARK}]]></description>',
         '<descriptionname><![CDATA[]]></descriptionname>',
         '<descriptionstudy><![CDATA[]]></descriptionstudy>',
         '<descriptionanimal><![CDATA[]]></descriptionanimal>',
         '<descriptionnotes><![CDATA[]]></descriptionnotes>',
         '<filefacts>',
         '  <sectionmanager currentsection="" sectioninterval="0" startingsection="0"/>',
         '</filefacts>',
         '<registration>',
         '    <coordinate-space name="Default Atlas" type = "Source"/>>',       # (sic: NeuroInfo's own)
         '    <coordinate-space name="Default Experiment" type = "Target"/>>',
         '    <calibration></calibration>',
         '</registration>',
         '<property name="TimePointManager"><n>2</n><s>-1</s><s>-1</s><n>0</n></property>',
         '<images>',
         '  <image>',
         f'    <filename>{esc(jpx_name)}</filename>',
         '    <channels merge="no">',
         '      <channel id="red" source="none"/>',
         '      <channel id="green" source="none"/>',
         '      <channel id="blue" source="none"/>',
         '    </channels>',
         f'    <scale x="{px:.6f}" y="{px:.6f}"/>',
         f'    <coord x="0.000000" y="0.000000" z="{float(reg.z0_um):.6f}"/>',
         f'    <zspacing z="{float(reg.z_spacing_um):.6f}" slices="{int(slices)}"/>',
         '  </image>',
         '</images>',
         '<thumbnail cols="64" rows="64">']
    L += ['  <thumbnail-line>0x' + '0' * 384 + '</thumbnail-line>'] * 64
    L += ['</thumbnail>']
    for m, items in groups:
        L += [f'<marker type="{esc(m["symbol"])}" color="{esc(m["color"].upper())}" name="{esc(m["name"])}" varicosity="false">']
        for sid, r in items:
            z = reg.section_z(sections[sid][1])
            u, v, d = np.asarray(r["u"]) + 0.5, np.asarray(r["v"]) + 0.5, np.asarray(r["strength"], float)
            L += [f'  <point x="{px * a:.2f}" y="{-px * b:.2f}" z="{z:.2f}" d="{s:.2f}"/>' for a, b, s in zip(u, v, d)]
        L += ['</marker>']
    L += ['</mbf>', '']
    return "\r\n".join(L)


def points_csv(groups, sections, reg, stack):
    """NeuroInfo's _points.csv text (two header rows; then a row per cell: its marker's name, experiment um, strength,
    every channel's value, atlas um, region). groups: [(marker {"name", ...}, [(section id, cells), ...])]."""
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
    for sid, r, marker in ((sid, r, m["name"]) for m, items in groups for sid, r in items):
        _sec, n = sections[sid]
        z = reg.section_z(n)
        A = r["atlas"]
        labels = _labels_at(atlas, A) if atlas is not None else np.zeros(len(A), int)
        for i in range(len(r["u"])):
            u, v = r["u"][i] + 0.5, r["v"][i] + 0.5
            acr, full = _region_of(atlas, int(labels[i]))
            chans = ([str(int(round(c))) if np.isfinite(c) else "" for c in r["channels"][i]] if "channels" in r
                     else [""] * nch)
            w.writerow([marker, g(px * u), g(-px * v), g(z), g(float(r["strength"][i]))] + chans +
                       [g(A[i, 0]), g(A[i, 1]), g(A[i, 2]), full, acr, str(ids.get(acr, 0) if acr else 0),
                        "left" if A[i, 0] > MIDLINE_UM else "right"])
    return out.getvalue()


def _region_of(atlas, lab):
    """(acronym, name) of an atlas label as the _points.csv lists it: its substructure, or its structure where the ABC has
    no finer region; ("", "Outside") outside the brain."""
    nm = atlas.names.get(lab) if atlas is not None and lab else None
    if not nm:
        return "", "Outside"
    acr, full = nm["substructure"]
    if acr in ("", "unassigned") or acr.endswith("-unassigned"):     # (the ABC's "no finer region": its structure)
        acr, full = nm["structure"]
    if acr.endswith("-unassigned"):                                   # (VL-unassigned: the lateral ventricle, VL)
        acr, full = acr[:-len("-unassigned")], full.removesuffix("-unassigned")
    return acr, full


def summary_csv(groups, sections, reg, stack):
    """NeuroInfo's _summary.csv text, as its Map Experiment to Atlas writes it (checked on G3's files): two header rows
    (Region; Experiment; a block per marker, then Total: count, strength, every channel), then a row per region and
    hemisphere (left first; section "all"): Outside, then every region of the ontology that the atlas has or is an
    ancestor of one it has, in the ontology's graph order. A region counts its own cells and those of every region under
    it; strength and channels are means over them (0 with none). Commas in names become "/" (as NeuroInfo's). Without an
    ontology (ontology_rows), only the regions with cells, as the _points.csv names them."""
    import atlas_slice
    names = [c.name for c in stack.channel_info] or [f"{i + 1}" for i in range(stack.channels)]
    nch = len(names)
    try:
        atlas = atlas_slice.atlas()
    except Exception:
        atlas = None
    rows = ontology_rows()
    by_acr = {}
    for o in rows:
        by_acr.setdefault(o["acronym"], o["id"])
    parent = {o["id"]: o["parent"] for o in rows}

    def chain(sid):                    # (the region and every region above it)
        out, seen = [], set()
        while sid is not None and sid not in seen:
            seen.add(sid)
            out.append(sid)
            sid = parent.get(sid)
        return out

    # the regions listed: those the atlas has (as the _points.csv names them), with their ancestors
    listed = set()
    if atlas is not None and rows:
        for lab in atlas.names:
            acr, _full = _region_of(atlas, lab)
            if acr in by_acr:
                listed.update(chain(by_acr[acr]))
    G = len(groups)
    # sums[(key, hemisphere)] = per group [count, strength sum, channel sums...]; key = ontology id, "Outside", or an acronym
    sums, extra = {}, {}
    def add(key, hemi, g, s, ch):
        a = sums.setdefault((key, hemi), np.zeros((G, 2 + nch)))
        a[g, 0] += 1
        a[g, 1] += s
        if ch is not None and np.isfinite(ch).all():       # (a point placed by hand has no channel values)
            a[g, 2:] += ch
    for g, (m, items) in enumerate(groups):
        for sid, r in items:
            A = r["atlas"]
            labels = _labels_at(atlas, A) if atlas is not None else np.zeros(len(A), int)
            chans = np.asarray(r["channels"], float) if "channels" in r else None
            for i in range(len(r["u"])):
                acr, full = _region_of(atlas, int(labels[i]))
                hemi = "left" if A[i, 0] > MIDLINE_UM else "right"
                ch = chans[i] if chans is not None and chans.ndim == 2 and chans.shape[1] == nch else None
                s = float(r["strength"][i])
                if not acr:
                    add("Outside", hemi, g, s, ch)
                elif acr in by_acr:
                    for k in chain(by_acr[acr]):
                        add(k, hemi, g, s, ch)
                        listed.add(k)
                else:                                     # (a region the ontology doesn't have: listed by itself, and under root)
                    add(acr, hemi, g, s, ch)
                    extra[acr] = full
                    if rows:
                        add(rows[0]["id"], hemi, g, s, ch)

    out = io.StringIO()
    w = csv.writer(out, lineterminator="\r\n")
    block = 2 + nch
    head = ["Region", "", "", "", "Experiment"]
    for m, _items in groups:
        head += [m["name"]] + [""] * (block - 1)
    w.writerow(head + ["Total"] + [""] * (block - 1))
    cols = ["count", "strength"] + [f"channel {c}" for c in names]
    w.writerow(["name", "acronym", "id", "hemisphere", "section"] + cols * (G + 1))
    g6 = lambda x: f"{x:.6g}"

    def values(key, hemi):
        a = sums.get((key, hemi))
        if a is None:
            a = np.zeros((G, block))
        tot = a.sum(axis=0)
        out_ = []
        for v in list(a) + [tot]:
            n = int(v[0])
            out_ += [str(n)] + ([g6(x / n) for x in v[1:]] if n else ["0"] * (block - 1))
        return out_
    clean = lambda s: str(s).replace(",", "/")
    regions = [("Outside", "", 0, "Outside")]
    regions += [(o["name"], o["acronym"], o["id"], o["id"]) for o in rows if o["id"] in listed]
    regions += [(full, acr, 0, acr) for acr, full in sorted(extra.items())]
    for name, acr, sid, key in regions:
        for hemi in ("left", "right"):
            w.writerow([clean(name), acr, str(sid), hemi, "all"] + values(key, hemi))
    return out.getvalue()


def _labels_at(atlas, A):
    idx = np.floor(np.asarray(A)[:, ::-1] / 25.0).astype(np.int64)            # -> [AP, DV, ML] voxels
    inside = np.all((idx >= 0) & (idx < atlas.shape), axis=1)
    out = np.zeros(len(A), np.int64)
    i = idx[inside]
    out[inside] = atlas.labels[i[:, 0], i[:, 1], i[:, 2]]
    return out


_ONTOLOGY = None
_ONTOLOGY_ROWS = None


def ontology_ids():
    """{acronym: Allen structure id} from an Allen ontology CSV (as NeuroInfo's atlases have: ontology*.csv beside the
    atlas the CCF browser was last given), or {} (the id column is then 0)."""
    global _ONTOLOGY
    if _ONTOLOGY is None:
        found = {}
        for o in ontology_rows():
            found.setdefault(o["acronym"], o["id"])
        _ONTOLOGY = found
    return _ONTOLOGY


def ontology_rows():
    """The Allen ontology CSV's structures (ontology_ids says which file), in its graph order: [{id, name, acronym, parent
    (id or None)}], or [] without one."""
    global _ONTOLOGY_ROWS
    if _ONTOLOGY_ROWS is not None:
        return _ONTOLOGY_ROWS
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
            got = []
            with open(path, encoding="utf-8-sig", newline="") as f:
                for row in csv.DictReader(f):
                    if row.get("acronym") and str(row.get("id", "")).isdigit():
                        par = str(row.get("parent_structure_id") or "").strip()
                        order = str(row.get("graph_order") or "").strip()
                        got.append({"id": int(row["id"]), "name": row.get("name", "").strip(), "acronym": row["acronym"].strip(),
                                    "parent": int(par) if par.isdigit() else None,
                                    "order": int(order) if order.lstrip("-").isdigit() else len(got)})
            if got:
                found = sorted(got, key=lambda o: o["order"])
                break
        except (OSError, ValueError):
            continue
    _ONTOLOGY_ROWS = found if isinstance(found, list) else []
    return _ONTOLOGY_ROWS

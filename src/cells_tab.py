"""The Cells tab of the Analysis panel: finds cells in a channel (with Cellpose, or simply by brightness), shows their outlines over the
image, and lets the user correct them. The cells themselves, and their file, are in cells.py."""
import importlib.util
import os
import queue
import threading
import time
import tkinter as tk
from tkinter import ttk, filedialog

import numpy as np

import cellpose_engine
import cells as cl
import keep_awake
from cellpose_engine import Stopped
from color_button import ColorButton
from tooltip import Tooltip

TILE = 2048                  # a large area is searched in squares of this many image pixels, each with a margin around it
METHODS = {"cellpose": "Cellpose", "simple": "Simple (bright, filled cells)"}
PLACES = {"view": "What is on screen", "shape": "Inside the selected shape", "all": "The whole image"}
PLANES = {"all": "All planes, linked", "one": "This plane only"}
DETAILS = {"best": "Best (full resolution)", "fast": "Fast (half resolution)"}
FINDS = {-2: "Far fewer", -1: "Fewer", 0: "Normal", 1: "More", 2: "Far more"}
DETAIL_UM = {"best": 0.3, "fast": 0.6}       # the largest pixel searched in: finer images are shrunk to it, by a whole number
SURE, DOUBTFUL, CHOSEN = "#ffff00", "#ff9020", "#ffffff"
MANY = 1500                  # more outlines than this on screen (in all channels' panels) are drawn as dots: Tk is slow with so many
MOVING = 1000                # dots drawn (in all panels) while the view moves
IDLE_CLOSE_S = 600           # Cellpose gives back the graphics card's memory after this long unused


class Pixels:
    """Parts of an image's planes, for a background thread, whatever kind of file they are in."""

    def __init__(self, entry, read_plane):
        self.entry, self.read_plane, self.planes, self.crops = entry, read_plane, {}, {}

    def _plane(self, z, c):
        a = self.planes.get((z, c))
        if a is None:
            a = self.read_plane(self.entry, z, c)
            if not isinstance(a, np.memmap):          # (decoded whole, hundreds of MB: only one plane's channels are kept)
                for k in [k for k, b in self.planes.items() if k[0] != z and not isinstance(b, np.memmap)]:
                    del self.planes[k]
            self.planes[(z, c)] = a
        return a

    def hold(self, z, c, x0, y0, x1, y1):
        """This part will be read in many pieces: kept in memory if the file has to be decoded whole for any of it."""
        if not self.entry.vsi:
            a = self._plane(z, c)
            if not isinstance(a, np.memmap):
                self.crops[(z, c)] = (x0, y0, a[y0:y1, x0:x1].copy())
                self.planes.pop((z, c), None)

    def box(self, z, c, x0, y0, x1, y1):
        if (z, c) in self.crops:
            ox, oy, a = self.crops[(z, c)]
            return a[y0 - oy:y1 - oy, x0 - ox:x1 - ox]
        if self.entry.vsi:
            import vsi_reader
            return vsi_reader.read(*self.entry.vsi, c, z, (x0, y0, x1 - x0, y1 - y0))
        return np.array(self._plane(z, c)[y0:y1, x0:x1])


class Search:
    """One search for cells, in a thread of its own. say(kind, value) reports to the tab: ("text", words), then one of ("done", found),
    ("error", words)."""

    def __init__(self, entry, pixels, detect, ch, planes, box, wanted, params, say):
        self.entry, self.pixels, self.detect, self.ch, self.planes = entry, pixels, detect, ch, list(planes)
        self.box, self.wanted, self.params, self.say = box, wanted, params, say
        self.stop = threading.Event()
        self.covered, self.found = [], []            # (squares searched so far, and what was in them)
        self.searched_mpx = self.seconds = 0.0
        self.thread = threading.Thread(target=self._run, daemon=True)

    def _tiles(self):
        x0, y0, x1, y1 = self.box
        nx, ny = max(1, round((x1 - x0) / TILE)), max(1, round((y1 - y0) / TILE))
        xs, ys = np.linspace(x0, x1, nx + 1).astype(int), np.linspace(y0, y1, ny + 1).astype(int)
        return [(xs[i], ys[j], xs[i + 1], ys[j + 1]) for j in range(ny) for i in range(nx) if self.wanted(xs[i], ys[j], xs[i + 1], ys[j + 1])]

    def _run(self):
        try:
            with keep_awake.keep_awake("finding cells"):
                self._search()
            self.say("done", self)
        except Stopped:
            self.say("done", self)
        except Exception as e:
            import traceback
            traceback.print_exc()
            self.say("error", str(e) or type(e).__name__)
        finally:
            self.pixels.planes.clear()               # (nothing holds the files open afterwards)
            self.pixels.crops.clear()

    def _search(self):
        e, p, n = self.entry, self.params, len(self.planes)
        tiles = self._tiles()
        margin = int(np.ceil(1.2 * p["max_um"] / p["px_um"]))
        grown = lambda t: (max(0, t[0] - margin), max(0, t[1] - margin), min(e.width, t[2] + margin), min(e.height, t[3] + margin))
        if len(tiles) > 1:
            for k, z in enumerate(self.planes):
                self.say("text", f"Reading plane {k + 1} of {n}...")
                if self.stop.is_set():
                    raise Stopped()
                self.pixels.hold(z, self.ch, *grown(self.box))
        slack = 0.25 * p["min_um"] / p["px_um"]      # (a cell on the line between two squares is outlined a little differently in each:
        started = None                               # looked for in both, and one of the two dropped after; see cells.add_detected)
        for i, t in enumerate(tiles):
            gx0, gy0, gx1, gy1 = grown(t)

            def note(done, i=i):
                nonlocal started
                if self.stop.is_set():
                    raise Stopped()
                part = (i + done / n) / len(tiles)
                started = started or (time.monotonic(), part)      # (counted from the first plane: starting Cellpose takes a while)
                left = ""
                if part - started[1] > 0.02:
                    s = (time.monotonic() - started[0]) / (part - started[1]) * (1 - part)
                    left = f", {s / 60:.0f} min left" if s >= 90 else f", {s:.0f} s left"
                self.say("text", f"Finding cells: {100 * part:.0f}%{left}")
            if self.stop.is_set():
                raise Stopped()
            stack = np.stack([self.pixels.box(z, self.ch, gx0, gy0, gx1, gy1) for z in self.planes])
            t0 = time.monotonic()
            got = self.detect(stack, p["px_um"], p["scale"], p["min_um"], p["max_um"], p["more"], note)
            if i:                                    # (the first includes starting Cellpose)
                self.seconds += time.monotonic() - t0
                self.searched_mpx += stack.size / 1e6 / p["scale"] ** 2
            for c in got:
                out = {self.planes[int(z)]: np.asarray(o, float) + (gx0, gy0) for z, o in c["out"].items()}
                cell = cl.Cell(0, self.ch, self.planes[c["z"]], out, of=n)
                x, y = cell.center
                if t[0] - slack <= x < t[2] + slack and t[1] - slack <= y < t[3] + slack:
                    self.found.append(cell)
            self.covered.append(t)

    def was_covered(self, x, y):
        return any(a <= x < c and b <= y < d for a, b, c, d in self.covered)


class CellsTab(ttk.Frame):
    TITLE = "Cells"

    def __init__(self, parent, viewer):
        super().__init__(parent, padding=6)
        self.v = viewer
        self.tool = None                         # None, "select", "add", "draw" or "split"
        self.chosen = set()                      # ids of the selected cells
        self.gesture = None                      # what the pressed mouse is doing: (kind, canvas, points)
        self.job = None                          # the Search, export or installation running: {"what", "stop", ...}
        self.engine, self.engine_used = None, 0.0
        self.version, self.index = 0, None       # (bumped when anything drawn changes; what is where, for the plane on show)
        self.strokes = None                      # (what draw draws, for the view on show)
        self.messages = queue.Queue()
        self._build()

    @property
    def settings(self):
        return self.v.settings.setdefault("cells", {})       # (looked up each time: saving the settings may replace it)

    # --- layout

    def _choice(self, row, label, key, values, default, tip):
        """A labelled drop-down of `values` {value: words}, remembered in the settings. Returns a function giving the value picked."""
        ttk.Label(self.form, text=label).grid(row=row, column=0, sticky=tk.W, pady=1)
        box = ttk.Combobox(self.form, values=list(values.values()), state="readonly", width=25)
        saved = self.settings.get(key)
        box.set(values.get(saved if saved in values else default))
        box.grid(row=row, column=1, sticky=tk.EW, pady=1, padx=(6, 0))
        back = {words: value for value, words in values.items()}

        def picked(event=None):
            self.settings[key] = back[box.get()]
            box.selection_clear()
            self.v.canvas.focus_set()               # (the shortcuts, e.g. Delete, work again at once)
            self._refresh()
        box.bind("<<ComboboxSelected>>", picked)
        Tooltip(box, tip)
        return lambda: back[box.get()]

    def _build(self):
        self.form = ttk.Frame(self)
        self.form.pack(fill=tk.X)
        self.form.columnconfigure(1, weight=1)
        ttk.Label(self.form, text="Channel").grid(row=0, column=0, sticky=tk.W, pady=1)
        self.ch_box = ttk.Combobox(self.form, state="readonly", width=25)
        self.ch_box.grid(row=0, column=1, sticky=tk.EW, pady=1, padx=(6, 0))
        self.ch_box.bind("<<ComboboxSelected>>", self._channel_picked)
        Tooltip(self.ch_box, "The channel to find cells in. Each channel has cells of its own.")
        self.method = self._choice(1, "Method", "method", METHODS, "cellpose",
                                   "Cellpose: a neural network that outlines cells of most shapes, also those labelled only around the nucleus, "
                                   "and touching ones. A separate download (about 6.5 GB); quick only with an NVIDIA card.\n"
                                   "Simple: by brightness. Quick on any computer, for bright, filled, well separated cells.")
        self.where = self._choice(2, "Where", "place", PLACES, "view",
                                  "Where to look. For a region of any shape, draw a rectangle or ellipse with the tools above the image (or load "
                                  "ImageJ outlines), select it, and pick \"Inside the selected shape\".")
        self.planes = self._choice(3, "Planes", "planes", PLANES, "all",
                                   "For a z-stack. All planes: each is searched, and the same cell in several planes is counted once. The Max and "
                                   "EFI pictures are never searched: they fill in dark nuclei and merge cells at different depths.")
        self.detail = self._choice(4, "Detail", "detail", DETAILS, "best",
                                   "Fast takes about a third of the time, and finds nearly the same cells.")
        self.more = self._choice(5, "Find", "more", FINDS, 0, "More: fainter cells too, and more that aren't cells.")
        ttk.Label(self.form, text="Size (µm)").grid(row=6, column=0, sticky=tk.W, pady=1)
        row = ttk.Frame(self.form)
        row.grid(row=6, column=1, sticky=tk.W, pady=1, padx=(6, 0))
        self.min_um = self._number(row, "min_um", 8, 3, 30, "Smaller ones are left out (the diameter of a circle of the same area).")
        ttk.Label(row, text="to").pack(side=tk.LEFT, padx=4)
        self.max_um = self._number(row, "max_um", 40, 10, 100, "Larger ones are left out (the diameter of a circle of the same area).")

        row = ttk.Frame(self)
        row.pack(fill=tk.X, pady=(8, 0))
        self.find_button = ttk.Button(row, text="Find cells", command=self.find)
        self.find_button.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self.setup_button = ttk.Button(row, text="Set up Cellpose...", command=self.set_up)
        self.setup_button.pack(side=tk.LEFT, padx=(4, 0))
        Tooltip(self.find_button, "Replaces the cells found here before in this channel, but not those you added, changed or kept.")
        self.note = ttk.Label(self, text="", wraplength=290, justify=tk.LEFT, style="Muted.TLabel")
        self.note.pack(fill=tk.X, pady=(6, 0))

        box = ttk.LabelFrame(self, text="Correct by hand", padding=6)
        box.pack(fill=tk.X, pady=(8, 0))
        row = ttk.Frame(box)
        row.pack(fill=tk.X)
        self.tool_buttons = {}
        again = " Click it again, or press Escape, to go back to moving the view."
        for tool, text, tip in (
                ("select", "Select", "Click a cell to select it; Shift+click, or drag a box, for several." + again),
                ("add", "Add", "Click on a cell that was missed: it is outlined for you, by the method chosen above, in all its planes." + again),
                ("draw", "Draw", "Drag around a cell to outline it by hand, in this plane. Around the middle of the selected cell, it replaces "
                                 "that cell's outline in this plane." + again),
                ("split", "Split", "Drag a line across a cell that is really two: it is cut along it, in all its planes." + again)):
            b = ColorButton(row, text=text, bd=2, padx=7, pady=1, cursor="hand2", command=lambda t=tool: self.set_tool(None if self.tool == t else t))
            b.pack(side=tk.LEFT, padx=(0, 2), fill=tk.X, expand=True)
            Tooltip(b, tip)
            self.tool_buttons[tool] = b
        row = ttk.Frame(box)
        row.pack(fill=tk.X, pady=(4, 0))
        self.merge_button = ttk.Button(row, text="Merge", width=7, command=self.merge)
        self.keep_button = ttk.Button(row, text="Keep", width=7, command=self.keep)
        self.delete_button = ttk.Button(row, text="Delete", width=7, command=self.delete)
        undo = ttk.Button(row, text="Undo", width=7, command=self.v.undo_annotation)
        for b, tip in ((self.merge_button, "Make the selected cells one"),
                       (self.keep_button, "The selected cells are right: no longer marked to check, and left alone by a new search"),
                       (self.delete_button, "Delete the selected cells (or press Delete)"), (undo, "Undo the last change (Ctrl+Z)")):
            b.pack(side=tk.LEFT, padx=(0, 2), fill=tk.X, expand=True)
            Tooltip(b, tip)

        box = ttk.LabelFrame(self, text="Check", padding=6)
        box.pack(fill=tk.X, pady=(8, 0))
        row = ttk.Frame(box)
        row.pack(fill=tk.X)
        ttk.Label(row, text="To check: seen in fewer than").pack(side=tk.LEFT)
        self.min_planes = self._number(row, "min_planes", 3, 1, 9, "In a z-stack, a real cell usually shows in several planes, and haze in one or "
                                                                    "two. Those seen in fewer are drawn dashed, in orange, for you to keep or delete.")
        ttk.Label(row, text="planes").pack(side=tk.LEFT, padx=(4, 0))
        row = ttk.Frame(box)
        row.pack(fill=tk.X, pady=(4, 0))
        self.next_button = ttk.Button(row, text="Next to check", command=self.next_doubtful)
        self.next_button.pack(side=tk.LEFT, fill=tk.X, expand=True)
        Tooltip(self.next_button, "Go to the next cell to check, in the plane it is sharpest in. Then Keep or Delete goes on to the one after.")
        self.drop_button = ttk.Button(row, text="Delete all to check", command=self.delete_doubtful)
        self.drop_button.pack(side=tk.LEFT, padx=(4, 0))
        self.others = tk.BooleanVar(self, self.settings.get("others", False))
        b = ttk.Checkbutton(box, text="Show other channels' cells too", variable=self.others, command=self._others_toggled)
        b.pack(anchor=tk.W, pady=(4, 0))
        Tooltip(b, "In those channels' colors, to see which cells are labelled in both")

        self.count = ttk.Label(self, text="", wraplength=290, justify=tk.LEFT)
        self.count.pack(fill=tk.X, pady=(8, 0))
        row = ttk.Frame(self)
        row.pack(fill=tk.X, pady=(4, 0))
        self.export_button = ttk.Button(row, text="Export...", command=self.export)
        self.export_button.pack(side=tk.LEFT, fill=tk.X, expand=True)
        Tooltip(self.export_button, "All channels' cells: as a table (.csv) with each one's place, size and mean brightness in every channel, or as "
                                    "ImageJ ROIs (.zip)")
        self.clear_button = ttk.Button(row, text="Clear", command=self.clear)
        self.clear_button.pack(side=tk.LEFT, padx=(4, 0))
        Tooltip(self.clear_button, "Delete all of this channel's cells, added ones too (Undo brings them back)")
        self.colors()

    def _number(self, row, key, default, low, high, tip):
        """A small number, set with its arrows (so it is always a valid one), remembered in the settings. Returns its getter."""
        try:
            value = min(max(int(self.settings.get(key, default)), low), high)
        except (TypeError, ValueError):
            value = default
        var = tk.IntVar(self, value)

        def changed():
            self.settings[key] = var.get()
            self._refresh()
        b = ttk.Spinbox(row, from_=low, to=high, width=4, textvariable=var, state="readonly", command=changed)
        b.pack(side=tk.LEFT, padx=(4 if key == "min_planes" else 0, 0))
        Tooltip(b, tip)
        return var.get

    def colors(self):
        for name, b in self.tool_buttons.items():
            self.v.style_toggle(b, name == self.tool)

    # --- the image on show and its cells

    @property
    def entry(self):
        return self.v.img.entry if self.v.img is not None else None

    @property
    def ch(self):
        return max(self.ch_box.current(), 0)

    def _others_toggled(self):
        self.settings["others"] = self.others.get()
        self._refresh()

    def _channel_picked(self, event=None):
        self.settings["channel"] = self.ch_box.get().split("  ", 1)[-1]
        self.ch_box.selection_clear()
        self.v.canvas.focus_set()
        self.chosen.clear()
        self._refresh()

    def channels_changed(self):
        at = self.ch_box.current()
        self.ch_box.configure(values=[f"{k + 1}  {c.name}" for k, c in enumerate(self.entry.channels)] if self.entry else [])
        if self.entry and 0 <= at < len(self.entry.channels):
            self.ch_box.current(at)
        self.version += 1                            # (other channels' cells are in those channels' colors)

    def image_shown(self):
        """Another image is on show (or none): its cells, read from their file the first time; the channel of the same name as before."""
        self.chosen.clear()
        self.gesture = None
        e = self.entry
        self.ch_box.set("")
        self.channels_changed()
        if e is not None:
            names = [c.name for c in e.channels]
            want = self.settings.get("channel")
            stain = next((k for k, n in enumerate(names) if "dapi" not in n.lower() and "hoechst" not in n.lower()), 0)
            self.ch_box.current(names.index(want) if want in names else stain)
            if getattr(self.v, 'analysis', None) is not None and self.v.analysis.shown:              # (not read for a panel that isn't on show)
                self.load(e)
        if self.job is None:
            self.say(getattr(e, "cells_error", None) or "")
        self._refresh()

    def load(self, e):
        if e.cells is None:
            e.cells, e.cells_error = [], None
            try:
                e.cells = cl.read(cl.cells_path(e), (e.width, e.height))
            except ValueError as err:               # (left as it is: nothing may be saved over it)
                e.cells_error = f"{err}. Move or rename that file to mark cells on this image afresh."

    def say(self, text):
        self.note.configure(text=text)

    def _refresh(self):
        """The counts, the buttons that can be used, and the picture, after any change."""
        self.version += 1
        e = self.entry
        mine = [c for c in e.cells if c.ch == self.ch] if e is not None and e.cells else []
        self.chosen &= {c.id for c in mine}
        unsure = sum(c.doubtful(self.min_planes()) for c in mine)
        if e is None:
            self.count.configure(text="No image open")
        else:
            what = f"{len(mine)} cell{'s' * (len(mine) != 1)}" + (f", {unsure} of them to check" if unsure else "") if mine else "no cells marked"
            self.count.configure(text=f"{e.channels[self.ch].name if e.channels else ''}: {what}"
                                      + (f"\n{len(self.chosen)} selected" if self.chosen else ""))
        ready = e is not None and self.job is None
        self.find_button.configure(text="Stop" if self.job else "Find cells", command=self.stop if self.job else self.find,
                                   state=tk.NORMAL if e is not None or self.job else tk.DISABLED)
        for b, on in ((self.merge_button, len(self.chosen) > 1), (self.keep_button, self.chosen), (self.delete_button, self.chosen),
                      (self.next_button, unsure), (self.drop_button, unsure), (self.clear_button, mine),
                      (self.export_button, ready and e.cells)):
            b.configure(state=tk.NORMAL if on else tk.DISABLED)
        need = self.method() == "cellpose" and not cellpose_engine.installed(self.settings.get("cellpose_folder"))
        if need != bool(self.setup_button.winfo_manager()):
            self.setup_button.pack(side=tk.LEFT, padx=(4, 0)) if need else self.setup_button.pack_forget()
        self.setup_button.configure(state=tk.DISABLED if self.job else tk.NORMAL)
        self.v._draw_annotations()

    def change(self, e, cells):
        """Image e's cells are now `cells`: undoable, and written by the viewer's Save."""
        e.cells_undo = getattr(e, "cells_undo", [])[-49:] + [e.cells]
        self.v.history = self.v.history[-199:] + [("analysis", (e, "a change to the cells", lambda: self.undo(e)))]
        self._changed(e, cells)

    def _changed(self, e, cells):
        e.cells, e.cells_changed = cells, True
        item = self.v._item_of(e)
        if item is not None:
            self.v._label_item(item)
        self.v._update_annotations_check()
        self._refresh()

    def undo(self, e):
        """Undo the last change to image e's cells (the viewer's Undo came to it). False if there is none left."""
        if not getattr(e, "cells_undo", None):
            return False
        self._changed(e, e.cells_undo.pop())
        return True

    def _editable(self):
        """The image on show, if its cells can be changed; else says why not."""
        e = self.entry
        if e is None:
            return None
        self.load(e)
        if e.cells_error:
            self.say(e.cells_error)
            return None
        return e

    # --- drawing

    def _plane_shown(self):
        """The plane on show; None for a picture made of all of them (Max, EFI)."""
        return self.v.z if self.v._z_kind() == "plane" else None

    def _shown(self):
        """What can be drawn: [(cell, its outline)], and the boxes around them (n x 4), in image pixels. In a single plane, the cells seen
        there; in a picture made of all the planes, every cell, as in the plane it is sharpest in."""
        key = (id(self.entry), self.version, z := self._plane_shown())
        if self.index is None or self.index[0] != key:
            cells = [c for c in self.entry.cells or [] if (c.ch == self.ch or self.others.get()) and (z is None or z in c.out)]
            cells.sort(key=lambda c: c.ch == self.ch)               # (the chosen channel's on top)
            items = [(c, c.out[c.z if z is None else z]) for c in cells]
            boxes = np.array([(*p.min(axis=0), *p.max(axis=0)) for _, p in items]).reshape(-1, 4)
            self.index = (key, items, boxes)
        return self.index[1], self.index[2]

    def _to_canvas(self, p):
        """Image points (n x 2) -> canvas points."""
        v = self.v
        cw, ch = v.canvas_size()
        x, y = v._to_screen((p[:, 0] - v.cx) * v.scale + cw / 2, (p[:, 1] - v.cy) * v.scale + ch / 2)
        return np.stack([x, y], axis=1)

    def draw(self, c):
        """The cells in view, on canvas c. Drawn again only if they, or the view, changed: an annotation being dragged redraws at every
        move of the mouse."""
        v, e = self.v, self.entry
        if e is None:
            c.delete("cells")
            c.cells_drawn = None
            return
        moving = v.drag is not None or v.glide is not None
        key = (id(e), self.version, v.z, v.scale, v.cx, v.cy, v.screen_size(), v._quarter(), v._flipped(), len(v.canvases), moving)
        if getattr(c, "cells_drawn", None) == key and c.find_withtag("cells"):
            return
        c.delete("cells")
        c.cells_drawn = key
        if self.strokes is None or self.strokes[0] != key:       # (worked out once: every channel's panel shows the same)
            self.strokes = (key, *self._strokes(moving))
        _, dots, lines = self.strokes
        for color, box in dots:
            c.create_rectangle(box, fill=color, outline="", tags="cells")
        for color, width, dash, xy in lines:
            c.create_polygon(xy, outline=color, fill="", width=width, dash=dash, tags="cells")

    def _strokes(self, moving):
        """The cells in view as they are drawn: ([(color, box)], a dot for each, when there are too many or they are too small for
        outlines; [(color, line width, dash, canvas points)]). moving: the view is being dragged or zoomed: at most MOVING dots,
        so that it stays smooth, and all of them once it is still."""
        v = self.v
        x0, y0, x1, y1 = v._view_corners()
        items, boxes = self._shown()
        if not items:
            return [], []
        seen = np.flatnonzero((boxes[:, 2] > x0) & (boxes[:, 0] < x1) & (boxes[:, 3] > y0) & (boxes[:, 1] < y1))
        if not len(seen):
            return [], []
        across = float(np.median(boxes[seen, 2] - boxes[seen, 0])) * v.scale       # (screen pixels)
        dots = len(seen) * len(v.canvases) > MANY or across < 5
        middles = self._to_canvas((boxes[seen, :2] + boxes[seen, 2:]) / 2).tolist()
        r = min(max(across / 4, 1), 3)
        if dots and moving:
            step = -(-len(seen) * len(v.canvases) // MOVING)
            seen, middles = seen[::step], middles[::step]
        least, marks, out = self.min_planes(), [], []
        for k, (x, y) in zip(seen, middles):
            cell, p = items[k]
            mine = cell.ch == self.ch
            unsure = mine and cell.doubtful(least)
            color = v._swatch_color(cell.ch) if not mine else DOUBTFUL if unsure else SURE
            if mine and cell.id in self.chosen:
                color = CHOSEN
            elif dots:
                marks.append((color, (x - r, y - r, x + r, y + r)))
                continue
            out.append((color, 3 if color == CHOSEN else 2, (4, 3) if unsure else (), self._to_canvas(p).ravel().tolist()))
        return marks, out

    def _at(self, x, y):
        """The chosen channel's cell at image point (x, y), the smallest if several; or None."""
        items, boxes = self._shown()
        if not items:
            return None
        hits = [items[k] for k in np.flatnonzero((boxes[:, 0] <= x) & (x <= boxes[:, 2]) & (boxes[:, 1] <= y) & (y <= boxes[:, 3]))]
        hits = [(cl.polygon_area(p), c.id, c) for c, p in hits if c.ch == self.ch and cl.holds(p, x, y)]
        return min(hits)[2] if hits else None

    # --- the mouse and keys on the image

    def set_tool(self, tool):
        if tool is not None and self._editable() is None:
            return
        if tool is not None:
            self.v.set_tool(None)                    # (which also puts this tab's tool away)
        self.tool = tool
        self.colors()
        self.v._update_cursor()

    def tool_off(self):
        if self.tool is not None:
            self.tool = None
            self.colors()
            self.v._update_cursor()

    def escape(self):
        self.gesture = None
        for c in self.v.canvases:
            c.delete("cellsdraw")
        self.tool_off()
        if self.chosen:
            self.chosen.clear()
            self._refresh()

    def cursor(self):
        return None if self.tool is None else "arrow" if self.tool == "select" else "crosshair"

    def press(self, event):
        if self.tool is None or self.entry is None:
            return False
        x, y = self.v.screen_to_image(event.x, event.y)
        if self.tool == "select":
            hit = self._at(x, y)
            shift = bool(event.state & 0x0001)
            if hit is not None:
                self.chosen = self.chosen ^ {hit.id} if shift else {hit.id}
                self._refresh()
                return True
            if not shift:
                self.chosen.clear()
                self._refresh()
            self.gesture = ("box", event.widget, [(event.x, event.y)])
        elif self.tool == "add":
            self.add_at(x, y)
        else:
            self.gesture = (self.tool, event.widget, [(event.x, event.y)])
        return True

    def drag(self, event):
        if self.gesture is None:
            return
        kind, c, pts = self.gesture
        if kind != "draw":
            del pts[1:]
        if np.hypot(event.x - pts[-1][0], event.y - pts[-1][1]) >= 3:
            pts.append((event.x, event.y))
        c.delete("cellsdraw")
        if len(pts) < 2:
            return
        if kind == "box":
            c.create_rectangle(*pts[0], *pts[1], outline="white", dash=(4, 4), tags="cellsdraw")
        else:
            c.create_line(*[v for p in pts for v in p], fill=CHOSEN, width=2, tags="cellsdraw")

    def release(self, event):
        if self.gesture is None:
            return
        kind, c, pts = self.gesture
        self.gesture = None
        c.delete("cellsdraw")
        if len(pts) < 2 or self.entry is None:
            return
        ends = np.array([self.v.screen_to_image(*p) for p in pts])
        if kind == "box":
            (x0, y0), (x1, y1) = ends.min(axis=0), ends.max(axis=0)
            items, _ = self._shown()
            for cell, p in items:
                x, y = cl.centroid(p)
                if cell.ch == self.ch and x0 <= x <= x1 and y0 <= y <= y1:
                    self.chosen.add(cell.id)
            self._refresh()
        elif kind == "draw":
            self._drawn(ends)
        else:
            self._split(*ends)

    # --- corrections

    def _drawn(self, p):
        e = self._editable()
        p = np.clip(p, 0, (e.width, e.height)) if e is not None else p
        if e is None or len(p) < 3 or cl.polygon_area(p) * self.v.scale ** 2 < 30:      # (a slip of the mouse)
            return
        z = self._plane_shown()
        z = min(self.v.z_max_plane, e.nz - 1) if z is None else z
        old = next((c for c in e.cells if c.id in self.chosen), None) if len(self.chosen) == 1 else None
        if old is not None and cl.holds(p, *cl.centroid(old.out.get(z, old.out[old.z]))):
            new = old.changed(out={**old.out, z: p}, edited=True, ok=True)
            self.change(e, [new if c is old else c for c in e.cells])
            self.say(f"The selected cell's outline in plane {z + 1} was replaced.")
            return
        id = cl.next_id(e.cells)
        self.chosen = {id}
        self.change(e, e.cells + [cl.Cell(id, self.ch, z, {z: p}, src=cl.DRAWN)])
        self.say("Cell added" + (f" in plane {z + 1}." if e.nz > 1 else "."))

    def _split(self, a, b):
        e = self._editable()
        if e is None:
            return
        cell = self._at(*((a + b) / 2))
        parts = cl.split(cell, a, b, cl.next_id(e.cells)) if cell is not None else None
        if parts is None:
            self.say("To split a cell, drag a line across it, from outside it on one side to outside it on the other.")
            return
        self.chosen = {c.id for c in parts}
        self.change(e, [c for c in e.cells if c is not cell] + parts)

    def _chosen_cells(self):
        return [c for c in self.entry.cells or [] if c.id in self.chosen] if self.entry is not None else []

    def merge(self):
        e, sel = self._editable(), self._chosen_cells()
        if e is not None and len(sel) > 1:
            one = cl.merge(sel, cl.next_id(e.cells))
            self.chosen = {one.id}
            self.change(e, [c for c in e.cells if c not in sel] + [one])

    def keep(self):
        e, sel = self._editable(), self._chosen_cells()
        if e is None or not sel:
            return
        on = len(sel) == 1 and sel[0].doubtful(self.min_planes())
        self.change(e, [c.changed(ok=True) if c in sel else c for c in e.cells])
        if on:
            self.next_doubtful(after=sel[0])

    def delete_key(self):
        """The Delete key: the selected cells', unless none of this tab's tools is chosen and an annotation is selected."""
        return (self.tool is not None or not self.v._selection()) and self.delete()

    def delete(self):
        """Delete the selected cells. True if there were any."""
        e, sel = self._editable(), self._chosen_cells()
        if e is None or not sel:
            return False
        on = len(sel) == 1 and sel[0].doubtful(self.min_planes())
        self.change(e, [c for c in e.cells if c not in sel])
        if on:
            self.next_doubtful(after=sel[0])
        return True

    def clear(self):
        e = self._editable()
        if e is not None:
            self.change(e, [c for c in e.cells if c.ch != self.ch])
            self.say("Undo brings them back.")

    def _doubtful(self):
        """The chosen channel's cells to check, in strips across the image, so that the next is usually near."""
        least = self.min_planes()
        return sorted((c for c in self.entry.cells or [] if c.ch == self.ch and c.doubtful(least)), key=self._place)

    @staticmethod
    def _place(c):
        x, y = c.center
        return y // 1000, x, c.id

    def delete_doubtful(self):
        e = self._editable()
        if e is not None:
            gone = {c.id for c in self._doubtful()}
            self.change(e, [c for c in e.cells if c.id not in gone])
            self.say(f"{len(gone)} deleted. Undo brings them back.")

    def next_doubtful(self, after=None):
        if self.entry is None:
            return
        todo = self._doubtful()
        after = after or next(iter(self._chosen_cells()), None)
        if not todo:
            self.chosen.clear()
            self.say("None left to check.")
            self._refresh()
            return
        at = self._place(after) if after is not None else None
        cell = next((c for c in todo if at is not None and self._place(c) > at), todo[0])
        if self.tool is None:
            self.set_tool("select")                  # (so that Delete, and clicks, are for cells)
        self.chosen = {cell.id}
        v = self.v
        if self.entry.nz > 1 and v.z != cell.z:
            v.z_var.set(cell.z + 1)
            v.on_z(cell.z + 1)
        v._stop_glide()
        v.scale = max(v.scale, 60 / (2 * max(cell.radius, 1)))      # (at least 60 pixels across on screen)
        v.cx, v.cy = cell.center
        v.clamp_view()
        v.schedule_redraw(0)
        self._refresh()

    # --- finding cells

    def _params(self, e):
        px = e.pixel_um
        return {"px_um": px, "scale": max(1, int(DETAIL_UM[self.detail()] / px + 1e-6)), "min_um": self.min_um(),
                "max_um": max(self.max_um(), self.min_um() + 1), "more": self.more()}

    def _ready(self, planes):
        """The image on show, if cells can be looked for in these planes of it now; else says why not."""
        e = self._editable()
        if e is None or self.job is not None:
            return None
        if not e.pixel_um:
            self.say("This image has no pixel size, so there is no telling how large a cell is in it.")
            return None
        files = {e.files.get((z, self.ch)) for z in planes} - {None}
        away = sum(self.v.is_online_only(f) for f in files)
        if away:
            self.say(f"{away} of the files needed are online-only in OneDrive. Download them first: right-click the image in the list > Download "
                     "higher resolution images.")
            return None
        if self.method() == "cellpose":
            if not cellpose_engine.installed(self.settings.get("cellpose_folder")):
                self.set_up()
                return None
        elif importlib.util.find_spec("cv2") is None:
            self._install_opencv()
            return None
        return e

    def _detector(self):
        """The function that finds cells in a stack: see cells_simple.detect."""
        if self.method() == "simple":
            import cells_simple
            return cells_simple.detect
        folder = self.settings["cellpose_folder"]
        if self.engine is None or self.engine.closed or self.engine.folder != folder:
            if self.engine is not None:
                self.engine.close()
            self.engine = cellpose_engine.Engine(folder)
        return self.engine.detect

    def _planes_to_search(self, e):
        z = self._plane_shown()
        if e.nz < 2 or self.planes() == "all":
            return list(range(e.nz))
        return [min(self.v.z_max_plane, e.nz - 1) if z is None else z]

    def _area(self, e):
        """Where to look: (box, wanted(square) -> whether any of it is, inside(x, y)) in image pixels; None (and says so) if there is none."""
        everywhere = (lambda *t: True), (lambda x, y: True)
        if self.where() == "all":
            return ((0, 0, e.width, e.height), *everywhere)
        if self.where() == "view":
            x0, y0, x1, y1 = self.v._view_corners()
            return ((max(0, int(x0)), max(0, int(y0)), min(e.width, int(np.ceil(x1))), min(e.height, int(np.ceil(y1)))), *everywhere)
        shapes = [a for a in self.v._selection() if a.kind in ("rectangle", "ellipse", "polygon")]
        if not shapes:
            self.say("Select the shape to look in first: with the Select tool above the image, click a rectangle, ellipse or outline (or draw one).")
            return None
        k = 1e6 / e.ann_um
        shapes = [np.array([(e.width / 2 + x * k, e.height / 2 + y * k) for x, y in a.points()]) for a in shapes]
        boxes = [(*p.min(axis=0), *p.max(axis=0)) for p in shapes]
        x0, y0 = np.maximum(np.min(boxes, axis=0)[:2], 0).astype(int)
        x1, y1 = np.minimum(np.ceil(np.max(boxes, axis=0)[2:]), (e.width, e.height)).astype(int)
        if x1 <= x0 or y1 <= y0:
            self.say("The selected shape is outside the image.")
            return None
        return ((x0, y0, x1, y1), lambda a, b, c, d: any(bx[0] < c and bx[2] > a and bx[1] < d and bx[3] > b for bx in boxes),
                lambda x, y: any(cl.holds(p, x, y) for p in shapes))

    def _start(self, e, planes, box, wanted, params, then, what="finding cells"):
        def say(kind, value):
            self.messages.put((kind, value))
        s = Search(e, Pixels(e, self.v.read_plane_whole), self._detector(), self.ch, planes, box, wanted, params, say)
        self.job = {"what": what, "stop": s.stop, "then": then, "entry": e, "cellpose": self.method() == "cellpose", "thread": s.thread}
        cold = self.job["cellpose"] and self.engine.process is None
        self.say("Starting Cellpose (some 10 seconds the first time)..." if cold else "Finding cells...")
        self._refresh()
        s.thread.start()
        self.after(50, self._poll)

    def find(self):
        planes = self._planes_to_search(self.entry) if self.entry is not None else []
        e = self._ready(planes)
        area = self._area(e) if e is not None else None
        if area is None:
            return
        box, wanted, inside = area
        params, ch, method = self._params(e), self.ch, self.method()
        mpx = (box[2] - box[0]) * (box[3] - box[1]) / 1e6 * len(planes) / params["scale"] ** 2
        rate = self.settings.get("seconds_per_mpx", {}).get(method, 2.1 if method == "cellpose" else 0.1)
        minutes = mpx * rate / 60
        if minutes > 10 and not self.v.messagebox.askokcancel(
                "Find cells", f"This will take about {minutes:.0f} minutes" + (" with an NVIDIA card, and much longer without one" if method ==
                "cellpose" and "seconds_per_mpx" not in self.settings else "") + ". You can go on working in the viewer, and stop it at any time "
                "(what it has found by then stays).\n\nA smaller area, one plane, or Detail: Fast takes less.", parent=self.v.root):
            return

        def then(s):
            if s.searched_mpx > 5:
                self.settings.setdefault("seconds_per_mpx", {})[method] = round(s.seconds / s.searched_mpx, 3)
            found = [c for c in s.found if inside(*c.center)]
            if s.covered:
                new, n = cl.add_detected(e.cells, found, ch, lambda x, y: s.was_covered(x, y) and inside(x, y), planes)
                self.change(e, new)
            stopped = s.stop.is_set()
            self.say(("Stopped. " if stopped else "") + ("Nothing was changed." if not s.covered else "No cells found." if not n else
                                                         f"{n} cell{'s' * (n != 1)} found. Not saved yet: Save all writes them."))
        self._start(e, planes, box, wanted, params, then)

    def add_at(self, x, y):
        """Add the cell at image point (x, y): the area around it searched, and the cell found there taken."""
        e = self.entry
        if self.job is not None:
            self.say("Wait until the search is done, or stop it.")
            return
        if self._at(x, y) is not None:
            self.say("There is a cell here already.")
            return
        planes = self._planes_to_search(e)
        e = self._ready(planes)
        if e is None or not (0 <= x < e.width and 0 <= y < e.height):
            return
        shown, ch = self._plane_shown(), self.ch
        params = {**self._params(e), "min_um": 3}
        half = int(np.ceil(1.2 * params["max_um"] / params["px_um"])) // 4      # (the search adds a wide margin of its own)
        box = (max(0, int(x) - half), max(0, int(y) - half), min(e.width, int(x) + half), min(e.height, int(y) + half))

        def pick(s):
            here = [c for c in s.found if any(cl.holds(p, x, y) for z, p in c.out.items() if shown is None or z == shown)]
            return min(here, key=lambda c: c.radius, default=None)

        def then(s):
            c = pick(s)
            if c is None and not s.stop.is_set() and s.params["more"] < 2:       # (a faint one: once more, less choosy)
                self._start(e, planes, box, lambda *t: True, {**params, "more": 2}, then, "outlining a cell")
                return
            if c is None:
                self.say("" if s.stop.is_set() else "No cell was recognized there. Draw outlines it by hand.")
                return
            c = c.changed(id=cl.next_id(e.cells), src=cl.ADDED)
            if ch == self.ch and e is self.entry:
                self.chosen = {c.id}
            self.change(e, e.cells + [c])
            self.say("Cell added" + (f", seen in {len(c.out)} plane{'s' * (len(c.out) != 1)}." if e.nz > 1 else "."))
        self._start(e, planes, box, lambda *t: True, params, then, "outlining a cell")

    def _poll(self):
        """What the job running says (see Search), shown; its end."""
        end = None
        while end is None:
            try:
                kind, value = self.messages.get_nowait()
            except queue.Empty:
                break
            if kind == "text":
                self.say(value)
            else:
                end = (kind, value)
        job = self.job
        if end is None:
            if job.get("entry") is not None and self.v._item_of(job["entry"]) is None:
                self.stop()                          # (its project was closed)
            self.after(100, self._poll)
            return
        self.job = None
        self.engine_used = time.monotonic()
        if job.get("cellpose"):
            self.after(IDLE_CLOSE_S * 1000, self._close_if_idle)
        kind, value = end
        if kind == "error":
            self.say(f"It didn't work: {value}")
        elif job.get("entry") is None or self.v._item_of(job["entry"]) is not None:
            job["then"](value)
        else:
            self.say("The image was closed meanwhile: what was found in it was not kept.")
        self._refresh()

    def stop(self):
        if self.job is not None and not self.job["stop"].is_set():
            self.job["stop"].set()
            self.say("Stopping...")
            if self.job.get("cellpose"):
                self.engine.close()                  # (it can't be interrupted within a plane: started afresh the next time)

    def _close_if_idle(self):
        if self.engine is not None and self.job is None and time.monotonic() - self.engine_used >= IDLE_CLOSE_S - 1:
            self.engine.close()

    def jobs(self):
        return [(self.job["what"], self.stop, self.job.get("entry") is not None)] if self.job else []

    def close(self):
        if self.job is not None:
            self.job["stop"].set()
        if self.engine is not None:
            self.engine.close()
        if self.job is not None:
            self.job["thread"].join(10)              # (an installation: its download is ended first)

    # --- installing

    def _background(self, what, work, then, entry=None):
        """work(say, stop) in a thread, as the one job; then(its answer) when done. entry: the image whose files it reads."""
        stop = threading.Event()

        def run():
            try:
                self.messages.put(("done", work(lambda text: self.messages.put(("text", text)), stop)))
            except Stopped:
                self.messages.put(("done", None))
            except Exception as e:
                self.messages.put(("error", str(e) or type(e).__name__))
        self.job = {"what": what, "stop": stop, "then": then, "entry": entry, "thread": threading.Thread(target=run, daemon=True)}
        self._refresh()
        self.job["thread"].start()
        self.after(50, self._poll)

    def _install_opencv(self):
        if not self.v.messagebox.askokcancel("Find cells", "The simple method needs OpenCV, an image library (about 40 MB), which isn't installed "
                                             "yet. Install it now?", parent=self.v.root):
            return

        def work(say, stop):
            say("Installing OpenCV...")
            code, tail = keep_awake.run_pip(keep_awake.pip_install_command(["opencv-python-headless"]), on_line=lambda line: None)
            if code != 0:
                raise RuntimeError("\n".join(tail[-3:]))
            importlib.invalidate_caches()
            return True
        self._background("installing OpenCV", work, lambda done: self.say("OpenCV is installed: click Find cells again."))

    def set_up(self):
        """The window that installs Cellpose, or takes a folder where it is installed already."""
        root = self.v.root
        dlg = tk.Toplevel(root)
        dlg.title("Set up Cellpose")
        dlg.transient(root)
        dlg.resizable(False, False)
        body = ttk.Frame(dlg, padding=14)
        body.pack(fill=tk.BOTH, expand=True)
        folder = tk.StringVar(dlg, self.settings.get("cellpose_folder") or cellpose_engine.default_folder())
        nvidia = cellpose_engine.has_nvidia()
        ttk.Label(body, wraplength=520, justify=tk.LEFT, text=(
            "Cellpose finds and outlines cells of most shapes. It is a separate download from its makers (Cellpose from pypi.org, its model from "
            "huggingface.co, and PyTorch, which it runs on), about 4 GB, and takes about 6.5 GB on the disk, all in one folder. It runs on this "
            "computer: your images are not sent anywhere.\n\n" + (
                "This computer has an NVIDIA graphics card, so it will be quick." if nvidia else
                "No NVIDIA graphics card was found on this computer, so it will be slow: minutes for what is on screen, too long for whole sections."
            ) + "\n\nCellpose's model was made with images licensed for non-commercial use (CC-BY-NC).")).pack(anchor=tk.W)
        ttk.Label(body, text="Folder:").pack(anchor=tk.W, pady=(12, 0))
        row = ttk.Frame(body)
        row.pack(fill=tk.X)
        ttk.Label(row, textvariable=folder, width=58, relief=tk.SUNKEN, padding=3).pack(side=tk.LEFT, fill=tk.X, expand=True)
        state = ttk.Label(body, wraplength=520, justify=tk.LEFT, style="Muted.TLabel")
        state.pack(anchor=tk.W, pady=(6, 0))
        buttons = ttk.Frame(body)
        buttons.pack(fill=tk.X, pady=(12, 0))
        go = ttk.Button(buttons)
        ttk.Button(buttons, text="Cancel", command=dlg.destroy).pack(side=tk.RIGHT)
        go.pack(side=tk.RIGHT, padx=(0, 6))

        def look():
            there = cellpose_engine.installed(folder.get())
            state.configure(text="Cellpose is in this folder already: nothing to download." if there else
                            "To use a copy installed earlier, browse to its folder.")
            go.configure(text="Use this folder" if there else "Download and install", command=lambda: accept(there))

        def browse():
            picked = filedialog.askdirectory(parent=dlg, title="The folder for Cellpose", initialdir=os.path.dirname(folder.get()))
            if picked:
                picked = os.path.normpath(picked)
                # (its own folder: one with other things in it gets a "cellpose" folder inside)
                if not cellpose_engine.installed(picked) and os.listdir(picked) and not os.path.isdir(os.path.join(picked, ".venv")):
                    picked = os.path.join(picked, "cellpose")
                folder.set(picked)
                look()

        def accept(there):
            where = folder.get()
            dlg.destroy()

            def ready(done):
                if done is None:
                    self.say("Stopped. Set up Cellpose again to go on with it.")
                    return
                self.settings["cellpose_folder"] = where
                self.v._save_settings()
                self.say("Cellpose is ready.")
            if there:
                ready(True)
                self._refresh()
            else:
                self._background("installing Cellpose", lambda say, stop: cellpose_engine.install(where, say, stop) or True, ready)
        ttk.Button(row, text="Browse...", command=browse).pack(side=tk.LEFT, padx=(6, 0))
        look()
        dlg.geometry(f"+{root.winfo_rootx() + 160}+{root.winfo_rooty() + 110}")
        self.v._keep_on_screen(dlg)
        dlg.bind("<Escape>", lambda e: dlg.destroy())
        dlg.grab_set()

    # --- export

    def export(self):
        e = self._editable()
        if e is None or not e.cells or self.job is not None:
            return
        files = e.all_files()
        path = filedialog.asksaveasfilename(
            parent=self.v.root, title=f"Export the cells of {e.name}", defaultextension=".csv", initialfile=f"{self.v.file_stem(e.name)}_cells.csv",
            initialdir=self.settings.get("export_folder") or (os.path.dirname(files[0]) if files else None),
            filetypes=[("Table, for Excel and others", "*.csv"), ("ImageJ ROIs", "*.zip")])
        if not path:
            return
        self.settings["export_folder"] = os.path.dirname(path)
        cells, least = list(e.cells), self.min_planes()
        if path.lower().endswith(".zip"):
            import imagej_tiff
            try:
                imagej_tiff.write_rois(path, [{"kind": "polygon", "points": [tuple(map(float, q)) for q in c.out[c.z]], "text": "", "size": 10,
                                               "color": SURE, "name": f"{e.channels[c.ch].name} {c.id}"} for c in cells])
            except (OSError, ValueError) as err:
                self.say(f"Not exported: {err}")
                return
            self.say(f"{len(cells)} cells exported to {os.path.basename(path)}")
            return
        if any(self.v.is_online_only(f) for f in files):
            self.say("The table has each cell's brightness in every channel, but some of the image's files are online-only in OneDrive. Download them "
                     "first: right-click the image in the list > Download higher resolution images.")
            return

        def work(say, stop):
            def progress(done, of):
                if stop.is_set():
                    raise Stopped()
                if done % 20 == 0:
                    say(f"Measuring cells: {done} of {of}")
            pixels = Pixels(e, self.v.read_plane_whole)
            try:
                cl.write_csv(path, cells, e, least, pixels.box, progress)
            finally:
                pixels.planes.clear()
            return True
        self._background("measuring cells", work, lambda done: self.say(
            f"{len(cells)} cells exported to {os.path.basename(path)}" if done else "Export stopped."), entry=e)

"""The Cells tab of the Analysis panel: finds cells in a channel (with Cellpose, or simply by brightness), shows their outlines over the
image, and lets the user correct them. The cells themselves, and their file, are in cells.py."""
import importlib.util
import os
import queue
import threading
import time
import tkinter as tk
from tkinter import font as tkfont, ttk, filedialog

import numpy as np
from PIL import Image, ImageDraw

import cellpose_engine
import cells as cl
import keep_awake
from cellpose_engine import Stopped
from color_button import ColorButton
from tooltip import Tooltip
from modal_window import hold_input

TILE = 2048                  # a large area is searched in squares of this many image pixels, each with a margin around it
METHODS = {"cellpose": "Cellpose", "simple": "Simple (bright, filled cells)"}
PLACES = {"view": "What is on screen", "shape": "Inside the selected shape", "all": "The whole image"}
PLANES = {"all": "All planes, linked", "one": "This plane only"}
DETAILS = {"best": "Best (full resolution)", "fast": "Fast (half resolution)"}
FINDS = {-2: "Far fewer", -1: "Fewer", 0: "Normal", 1: "More", 2: "Far more"}
DETAIL_UM = {"best": 0.3, "fast": 0.6}       # the largest pixel searched in: finer images are shrunk to it, by a whole number
SURE, DOUBTFUL, CHOSEN = "#ffff00", "#ff9020", "#ffffff"
OUTSIDE = "#a0a0a0"          # cells outside the limits of size or brightness (not red: too like the pink of some included ones)
EXCLUDED = 0.25              # how opaque their outlines are
UNDER = "#40c8ff"            # the cell under the mouse, in the histogram
LIMIT = "#ff3030"            # those limits, in the histogram
# Channels compared: SURE for cells labelled in all of them; these, in turn, for those in one, or in some. (Not the channels' own colors: an
# outline in green doesn't show on a green image.)
PART = ["#30e0ff", "#ff70ff", "#80ff60", "#ffb060", "#b8a0ff", "#ff6060", "#a0a0a0"]
NUCLEAR = ("dapi", "hoechst", "draq", "topro", "to-pro")      # (in a channel's name: every cell has a nucleus, so it isn't compared)
MANY = 1500                  # more outlines than this on screen (in all channels' panels) are drawn as dots: Tk is slow with so many
WRAP = 290                   # width of the texts that change, in pixels
DASH = (4, 3)                # of the outlines of cells to check: pixels drawn, and left out
DASH_DRAWN = (2, 2) if os.name == "nt" else DASH      # as they come out: Windows has only a few patterns of its own, and draws the nearest
FAR = (0.4, 0.08, 0.08)      # other planes' cells: how opaque in the next plane, how much less in each one farther, and at least
MOVING = 1000                # dots drawn (in all panels) while the view moves
IDLE_CLOSE_S = 600           # Cellpose gives back the graphics card's memory after this long unused


class Histogram(tk.Canvas):
    """How many cells there are of each size or brightness, those to check apart, and the limits of what is wanted, to be dragged: the
    smallest, and the largest if there is one. moved(which, value): one was (which: 0 the smallest, 1 the largest)."""
    HEIGHT, FOOT = 74, 14

    def __init__(self, parent, moved):
        super().__init__(parent, width=WRAP, height=self.HEIGHT, background="#181818", highlightthickness=0)
        self.keep_colors = True
        self.moved, self.which, self.shown, self.limits = moved, None, None, ()
        self.under = None                            # (see point)
        self.bind("<Configure>", lambda e: self.shown and self.show(*self.shown))
        self.bind("<ButtonPress-1>", self._press)
        self.bind("<B1-Motion>", self._drag)
        self.bind("<ButtonRelease-1>", self._release)
        self.bind("<Motion>", lambda e: self.configure(cursor="sb_h_double_arrow" if self._near(e.x) is not None else ""))

    def show(self, values, unsure, limits, end, bar, tick, step, unit="", chosen=()):
        """values: the cells' (an array); unsure: which are to be checked (as many booleans); limits: one or two; end: of the scale; bar,
        tick: from one bar, and one number under them, to the next; step: the limits are dragged to multiples of this; chosen: the values of the cells
        selected, marked with a line each (and the value, if one), or with short ones if many."""
        self.shown = values, unsure, limits, end, bar, tick, step, unit, chosen
        self.delete("all")
        w, h = max(self.winfo_width(), 50), self.HEIGHT - self.FOOT
        if self.which is None:                       # (not while a limit is dragged: the scale would move under the mouse)
            self.end = end
        end, self.limits, self.step = self.end, limits, step
        n = max(int(np.ceil(end / bar)), 1)
        X = lambda v: 4 + v * (w - 8) / end
        last = (n - 0.5) * bar
        every = np.histogram(np.minimum(values, last), n, (0, n * bar))[0]
        check = np.histogram(np.minimum(values[unsure], last), n, (0, n * bar))[0]
        tall = (h - 14) / max(int(every.max()), 1)
        for k in np.flatnonzero(every).tolist():
            inside = limits[0] <= (k + 0.5) * bar and (len(limits) < 2 or (k + 0.5) * bar < limits[1])
            x0, x1 = X(k * bar) + 0.5, X(min((k + 1) * bar, end)) - 0.5
            self.create_rectangle(x0, h - max(every[k] * tall, 1), x1, h, outline="", fill="#b8b8b8" if inside else "#585858")
            if check[k]:
                self.create_rectangle(x0, h - max(check[k] * tall, 1), x1, h, outline="", fill=DOUBTFUL if inside else "#7a4a1c")
        self.create_line(4, h, w - 4, h, fill="#808080")
        font = ("Segoe UI", 7)
        for k in range(int(end / tick) + 1):
            x = X(k * tick)
            self.create_line(x, h, x, h + 3, fill="#808080")
            if x < w - 12:
                self.create_text(x, h + 2, text=f"{k * tick:,}" if k else f"0 {unit}".strip(), anchor=tk.N if k else tk.NW, fill="#c0c0c0", font=font)
        for v in limits:
            self.create_line(X(v), 0, X(v), h, fill=LIMIT, width=2)
            self.create_polygon(X(v) - 5, 0, X(v) + 5, 0, X(v), 8, fill=LIMIT, outline="")
        self.create_text(w - 6, 9, text="to check", anchor=tk.NE, fill=DOUBTFUL, font=font)
        self.create_text(w - 6, 20, text="others", anchor=tk.NE, fill="#b8b8b8", font=font)
        self._marks()

    def point(self, value):
        """value: of the cell under the mouse, marked in another color than those selected; None: there is none."""
        self.under = value
        self._marks()

    def _marks(self):
        self.delete("chosen")
        if self.shown is None:
            return
        w, h, unit, chosen = max(self.winfo_width(), 50), self.HEIGHT - self.FOOT, self.shown[7], self.shown[8]
        X = lambda v: 4 + min(v, self.end) * (w - 8) / self.end          # (beyond the scale: at its end, as in the bars)
        for x in sorted({round(X(v)) for v in chosen}):
            self.create_line(x, 0 if len(chosen) <= 5 else h - 12, x, h + 1, fill=CHOSEN, width=2, tags="chosen")
        named = [(chosen[0], CHOSEN, 48)] if len(chosen) == 1 else []
        if self.under is not None and self.under not in chosen:
            self.create_line(X(self.under), 0, X(self.under), h + 1, fill=UNDER, width=2, tags="chosen")
            named.append((self.under, UNDER, 34))
        elif self.under is not None and len(chosen) > 1:
            named.append((self.under, CHOSEN, 34))
        for v, color, y in named:
            x, left = X(v), X(v) > w / 2
            text = self.create_text(x + (-6 if left else 6), y, anchor=tk.E if left else tk.W, fill=color, font=("Segoe UI", 8, "bold"),
                                    text=(f"{v:.1f}" if v < 100 else f"{v:,.0f}") + f" {unit}".rstrip(), tags="chosen")
            x0, y0, x1, y1 = self.bbox(text)
            self.tag_lower(self.create_rectangle(x0 - 2, y0, x1 + 1, y1, fill="#181818", outline="", tags="chosen"), text)

    def tell(self, text):
        """These words instead of a histogram."""
        self.shown = self.which = None
        self.delete("all")
        self.create_text(8, self.HEIGHT / 2, text=text, anchor=tk.W, fill="#c0c0c0", font=("Segoe UI", 8), width=WRAP - 16)

    def _value(self, x):
        return (x - 4) * self.end / max(self.winfo_width() - 8, 1)

    def _near(self, x, within=8):
        if self.shown is None:
            return None
        far = [abs(self._value(x) - v) * (self.winfo_width() - 8) / self.end for v in self.limits]
        return far.index(min(far)) if min(far) <= within else None

    def _press(self, event):
        self.which = self._near(event.x)

    def _drag(self, event):
        if self.which is not None and self.shown is not None:
            v = round(self._value(event.x) / self.step) * self.step
            if v != self.limits[self.which]:
                self.moved(self.which, v)

    def _release(self, event):
        if self.which is not None:
            self.which = None
            if self.shown is not None:
                self.show(*self.shown)               # (its scale may have to be another now)


def round_step(v):
    """1, 2 or 5 times a power of ten: the nearest at or above v (at least 1)."""
    v = max(float(v), 1.0)
    ten = 10 ** int(np.floor(np.log10(v)))
    return int(next(k * ten for k in (1, 2, 5, 10) if k * ten >= v * 0.999))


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
        self.limits = {}                         # (the variables of the numbers in the panel, by their names in the settings)
        self.excluded = False                    # (there are cells outside the limits of size or brightness)
        self.measure = None                      # what the histogram shows: None, the cells' sizes; or a channel's name: their brightness in it
        self.dimmest = {}                        # {channel: the least brightness wanted}, of those on show that have a limit
        self.levels, self.level_of = {}, {}      # (each cell's brightness: see _level; and by its outline)
        self.levels_for, self.level_error, self.measuring = None, None, None     # (the image they are of; why not; the thread measuring)
        self.areas = {}                          # (the area of each outline: see _size)
        self.checked = None                      # the cell last checked, which may be deleted: "Next to check" goes on from there
        self.under = None                        # the id of the cell under the mouse: see hover
        self.gesture = None                      # what the pressed mouse is doing: (kind, canvas, points)
        self.job = None                          # the Search, export or installation running: {"what", "stop", ...}
        self.engine, self.engine_used = None, 0.0
        self.chs = (0,)                          # the channel on show; or the channels compared
        self.grouped, self.measured = None, {}   # (their cells, matched: see _groups; and what cells.match keeps)
        self.version, self.index = 0, (None, {})       # (bumped when anything drawn changes; what is where, for the plane on show)
        self.ghosts, self.boxes = {}, {}         # (other planes' cells, for each plane shown: see _ghosts; and the box around each outline)
        self.stamps = (None, {})                 # (their outlines drawn, for the zoom on show: see _ghost_stamps)
        self.ghosted = False                     # (some are in the picture on show: see paint)
        self.strokes = {}                        # (what draw draws, for the view on show)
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
        self.ch_box = ttk.Combobox(self.form, state="readonly", width=25, postcommand=self._list_channels)
        self.ch_box.grid(row=0, column=1, sticky=tk.EW, pady=1, padx=(6, 0))
        self.ch_box.bind("<<ComboboxSelected>>", self._channel_picked)
        Tooltip(self.ch_box, "The channel to find cells in. Each channel has cells of its own. The last choice takes the channels switched on now "
                             "(less a nuclear stain, e.g. DAPI): Find cells then searches each of them, one after the other, and matches the cells.")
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
        self.note = self._message(3, style="Muted.TLabel")

        box = ttk.LabelFrame(self, text="Correct by hand", padding=6)
        box.pack(fill=tk.X, pady=(8, 0))
        row = ttk.Frame(box)
        row.pack(fill=tk.X)
        self.tool_buttons = {}
        again = " Click it again, or press Escape, to go back to moving the view."
        for tool, text, tip in (
                ("select", "Select", "Click a cell to select it; Shift+click, or drag a box, for several." + again
                                    + " That also deselects the cells."),
                ("add", "Add", "Click on a cell that was missed: it is outlined for you, by the method chosen above, in all its planes." + again),
                ("draw", "Draw", "Drag around a cell to outline it by hand, in this plane. Around the middle of the selected cell, it replaces "
                                 "that cell's outline in this plane. When channels are matched, it is of the channel in whose panel you draw; "
                                 "elsewhere, you are asked which." + again),
                ("split", "Split", "Drag a line across a cell that is really two: it is cut along it, in all its planes." + again)):
            b = ColorButton(row, text=text, bd=2, padx=7, pady=1, cursor="hand2", command=lambda t=tool: self._tool_clicked(t))
            b.pack(side=tk.LEFT, padx=(0, 2), fill=tk.X, expand=True)
            Tooltip(b, tip)
            self.tool_buttons[tool] = b
        row = ttk.Frame(box)
        row.pack(fill=tk.X, pady=(4, 0))
        self.merge_button = ttk.Button(row, text="Merge", width=6, command=self.merge)
        self.keep_button = ttk.Button(row, text="Keep", width=6, command=self.keep)
        self.delete_button = ttk.Button(row, text="Delete", width=6, command=self.delete)
        undo = ttk.Button(row, text="Undo", width=6, command=self.v.undo_annotation)
        redo = ttk.Button(row, text="Redo", width=6, command=self.v.redo_annotation)
        for b, tip in ((self.merge_button, "Make the selected cells one"),
                       (self.keep_button, "The selected cells are right: no longer marked to check, and left alone by a new search"),
                       (self.delete_button, "Delete the selected cells (or press Delete)"), (undo, "Undo the last change (Ctrl+Z), and go back to the cell it was to"),
                       (redo, "Do again what was last undone (Ctrl+Y)")):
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
        self.previous_button = ttk.Button(row, text="Previous to check", command=lambda: self.next_doubtful(-1))
        self.previous_button.pack(side=tk.LEFT, fill=tk.X, expand=True)
        Tooltip(self.previous_button, "Go back to the last cell before this one that is still to check, e.g. one you passed over")
        self.next_button = ttk.Button(row, text="Next to check", command=self.next_doubtful)
        self.next_button.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(4, 0))
        Tooltip(self.next_button, "Go to the next cell to check, in the plane it is sharpest in")
        self.drop_button = ttk.Button(box, text="Delete all to check", command=self.delete_doubtful)
        self.drop_button.pack(fill=tk.X, pady=(4, 0))
        self.go_on = tk.BooleanVar(self, True)                       # (not remembered: on at every start, as asked for)
        b = ttk.Checkbutton(box, text="Go to the next after Keep or Delete", variable=self.go_on)
        b.pack(anchor=tk.W, pady=(4, 0))
        Tooltip(b, "Once a cell to check is kept, deleted or marked as labelled in both, move to the next one. Off: the view stays where it is, "
                   "until you click Next to check. On again each time the viewer starts.")
        self.others = tk.BooleanVar(self, self.settings.get("others", False))
        b = ttk.Checkbutton(box, text="Show other channels' cells too", variable=self.others, command=self._others_toggled)
        b.pack(anchor=tk.W, pady=(4, 0))
        Tooltip(b, "In those channels' colors, to see which cells are labelled in both")
        self.far = tk.BooleanVar(self, self.settings.get("far", False))
        b = ttk.Checkbutton(box, text="Show other planes' cells, faded", variable=self.far, command=self._others_toggled)
        b.pack(anchor=tk.W, pady=(4, 0))
        Tooltip(b, "In a z-stack: the outlines of cells not found in the plane on show too, fainter the more planes away they are. "
                   "With Select on, click one to select it and bring the plane it is sharpest in into view.")

        self.measure_box = ttk.Combobox(self, values=["Size"], state="readonly", width=28)
        self.measure_box.current(0)
        self.measure_box.bind("<<ComboboxSelected>>", self._measure_picked)
        Tooltip(self.measure_box, "What the histogram shows, and Delete goes by. Brightness: outlines around nothing much, which Cellpose finds "
                                  "where a channel is dim, are far dimmer than the cells labelled in it. Limits you set for one stay when you "
                                  "look at another.")
        box = ttk.LabelFrame(self, labelwidget=self.measure_box, padding=6)
        box.pack(fill=tk.X, pady=(8, 0))
        self.sizes = Histogram(box, self._limit_moved)
        self.sizes.pack(fill=tk.X)
        Tooltip(self.sizes, "How many cells there are of each size or brightness. Drag the red lines to set what you want: cells outside them fade "
                            "to a faint gray on the image. A white line shows where the selected cell is, a blue one the cell under the mouse.\n"
                            "Size: the diameter of a circle of the same area, in the plane where the cell is largest; for one found in several "
                            "channels, the largest of them. Searches leave out those outside; it is the same range as Size (µm) above.\n"
                            "Brightness: the mean inside the outline, in the plane the cell is sharpest in. Each channel has its own limit, "
                            "for all images in the same folder. A cell found in two channels but too dim in one counts as in the other only.")
        self.outside_button = ttk.Button(box, text="Delete those outside", command=self.delete_outside)
        self.outside_button.pack(fill=tk.X, pady=(4, 0))
        Tooltip(self.outside_button, "Delete the cells outside the limits shown here. Not those you kept, added or changed. "
                                     "Undo brings them back.")

        box = ttk.LabelFrame(self, text="Compare channels", padding=6)
        box.pack(fill=tk.X, pady=(8, 0))
        self.match_button = ttk.Button(box, text="Match shown channels", command=self.compare_shown)
        self.match_button.pack(fill=tk.X)
        Tooltip(self.match_button, "Match the cells already found in the channels switched on now (less a nuclear stain, e.g. DAPI): outlines "
                                   "in two channels that overlap by half or more are one cell. Pick a single channel above to go back.")
        self.pair_row = ttk.Frame(box)
        self.both_button = ttk.Button(self.pair_row, text="In both", command=self.pair)
        self.apart_button = ttk.Button(self.pair_row, text="Separate", command=self.separate)
        for b, tip in ((self.both_button, "The selected cell is labelled in the other channel too: outlined there as here. Or, with two cells of "
                                          "different channels selected: they are one cell."),
                       (self.apart_button, "The outlines matched here are different cells")):
            b.pack(side=tk.LEFT, padx=(0, 2), fill=tk.X, expand=True)
            Tooltip(b, tip)
        self.legend = ttk.Frame(self)
        self.legend.pack(fill=tk.X, pady=(8, 0))
        self.legend_rows = []
        self.count = self._message(2, pady=0)
        row = ttk.Frame(self)
        row.pack(fill=tk.X, pady=(4, 0))
        self.export_button = ttk.Button(row, text="Export...", command=self.export)
        self.export_button.pack(side=tk.LEFT, fill=tk.X, expand=True)
        Tooltip(self.export_button, "All channels' cells: as a table (.csv) with each one's place, size and mean brightness in every channel (and, with "
                                    "channels compared, which it is labelled in), or as "
                                    "ImageJ ROIs (.zip)")
        self.clear_button = ttk.Button(row, text="Clear", command=self.clear)
        self.clear_button.pack(side=tk.LEFT, padx=(4, 0))
        Tooltip(self.clear_button, "Delete all of this channel's cells, added ones too (Undo brings them back)")
        self.colors()

    def _message(self, lines, pady=(6, 0), **kw):
        """A label for texts that change, with room for so many lines, and as wide as they can get, whatever it says: so that the buttons
        below stay where they are (they are clicked without looking), and the image beside the panel keeps its size."""
        box = ttk.Frame(self)
        box.pack(fill=tk.X, pady=pady)
        ttk.Frame(box, width=WRAP, height=lines * tkfont.nametofont("TkDefaultFont").metrics("linespace") + 2).grid(row=0, column=0)
        label = ttk.Label(box, text="", wraplength=WRAP, justify=tk.LEFT, **kw)
        label.grid(row=0, column=0, sticky=tk.NW)
        return label

    def _number(self, row, key, default, low, high, tip):
        """A small number, set with its arrows (so it is always a valid one), remembered in the settings. Returns its getter."""
        try:
            value = min(max(int(self.settings.get(key, default)), low), high)
        except (TypeError, ValueError):
            value = default
        var = self.limits[key] = tk.IntVar(self, value)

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
    def comparing(self):
        return len(self.chs) > 1

    def _names(self, chs=None):
        return " + ".join(self.entry.channels[c].name for c in (self.chs if chs is None else chs))

    def _groups(self):
        """The cells of the channel on show, each in a list of its own; or of the channels compared, one list for the same cell in several
        (see cells.match). Kept until the cells or the channels change."""
        cells = self.entry.cells if self.entry is not None and self.entry.cells else []
        if self.grouped is None or self.grouped[0] is not cells or self.grouped[1] != self.chs:
            groups = cl.match(cells, self.chs, self.measured)
            self.grouped = (cells, self.chs, groups, {c.id: g for g in groups for c in g})
        return self.grouped[2]

    def _unsure(self, group):
        return cl.unsure(group, self.chs, self.min_planes())

    def _range(self):
        """The smallest and the largest diameter wanted, in um."""
        low = self.min_um()
        return low, max(self.max_um(), low + 1)

    def _limit_moved(self, which, um):
        """A limit was dragged in the histogram."""
        ch = self._measured_channel()
        if ch is not None:
            place, um = self._limit_place(), max(int(um), 0)
            kept = dict(self.settings.get("dimmest") or {})
            mine = {**kept.pop(place, {}), self.entry.channels[ch].name: um}
            self.settings["dimmest"] = {**dict(list(kept.items())[-49:]), place: mine}      # (of the folders used last)
            self._refresh()
            return
        low, high = self._range()
        um = min(max(um, 3), 30, high - 1) if which == 0 else max(min(um, 100), 10, low + 1)
        key = ("min_um", "max_um")[which]
        if um != self.limits[key].get():
            self.limits[key].set(um)
            self.settings[key] = um
            self._refresh()

    def _size(self, group):
        """A cell's diameter, in um: as a search measures it (see cell_outlines.cells_from), in the channel it is largest in."""
        largest = 0.0
        for c in group:
            for p in c.out.values():
                got = self.areas.get(id(p))
                if got is None:
                    if len(self.areas) > 200000:
                        self.areas = {}
                    got = self.areas[id(p)] = (p, cl.polygon_area(p))      # (p kept: its id stays its own)
                largest = max(largest, got[1])
        return 2 * float(np.sqrt(largest / np.pi)) * self.entry.pixel_um

    def _wrong_size(self, group):
        """Of a size outside the limits, and not one the user had a say in."""
        if not self.entry.pixel_um or any(c.by_hand for c in group):
            return False
        low, high = self._range()
        return not low - 0.05 <= self._size(group) <= high + 0.05         # (an outline's area is a little off that of the pixels in it)

    def _outside(self, group):
        """Of a size outside the limits, or too dim in every channel it was found in; and not one the user had a say in."""
        return self._wrong_size(group) or len(self._dim(group)) == len(group)

    # (brightness: each channel's cells are judged by their own limit, as channels differ. A cell found in two, but too dim in one of them,
    # is shown, and left by Delete, as one found in the other only)

    def _limit_place(self):
        """Where the limits of brightness are kept: for each folder of images, as other experiments have other exposures."""
        return os.path.dirname(cl.cells_path(self.entry))

    def _limit(self, ch):
        """The least brightness wanted of the cells found in channel ch; 0: any."""
        try:
            return max(int(self.settings["dimmest"][self._limit_place()][self.entry.channels[ch].name]), 0)
        except (KeyError, TypeError, ValueError, IndexError):
            return 0

    def _dim(self, group):
        """The cells of a group (one per channel) that are too dim in their channel; none if the user had a say in it."""
        if not self.dimmest or any(c.by_hand for c in group):
            return []
        return [c for c in group if c.ch in self.dimmest and self._level(c) < self.dimmest[c.ch]]

    def _level(self, c):
        """The mean brightness of a cell's channel inside its outline, in the plane it is sharpest in; not a number if not known (yet)."""
        got = self.levels.get(id(c))
        if got is None:
            v = self.level_of.get(self._level_key(c))      # (a cell changed in another way is a new one, of the same outline)
            if v is None:
                return float("nan")
            got = self.levels[id(c)] = (c, v)
        return got[1]

    @staticmethod
    def _level_key(c):
        return c.ch, c.z, c.out[c.z].tobytes()

    def _measured_channel(self):
        """The channel whose brightness the histogram shows; None: it shows sizes."""
        return next((ch for ch in self.chs if self.entry is not None and ch < len(self.entry.channels)
                     and self.entry.channels[ch].name == self.measure), None)

    def _measure_picked(self, event=None):
        at = self.measure_box.current()
        self.measure = None if at <= 0 else self.entry.channels[self.chs[at - 1]].name
        self.measure_box.selection_clear()
        self.v.canvas.focus_set()
        self.level_error = None                      # (tried again)
        self.sizes.which = None
        self._refresh()

    def _measure_levels(self, groups):
        """Have the brightness of the cells it isn't known of measured, in a thread, if it is needed: it is on show, or has a limit."""
        e, on = self.entry, self._measured_channel()
        if e is not self.levels_for:
            self.levels, self.level_of, self.levels_for, self.level_error = {}, {}, e, None
        if len(self.levels) > 100000:
            self.levels = {}
        if self.measuring is not None or self.level_error or e is None or not self.v.analysis.shown:
            return
        todo = [c for g in groups for c in g if (c.ch == on or c.ch in self.dimmest) and self._level_key(c) not in self.level_of
                ] if on is not None or self.dimmest else []
        if not todo:
            return
        if any(self.v.is_online_only(f) for f in {e.files.get((c.z, c.ch)) for c in todo} - {None}):
            self.level_error = "Brightness not measured: some of the image's files are online-only in OneDrive."
            return
        stop, read = threading.Event(), self.v.read_plane_whole
        job = self.measuring = {"stop": stop, "entry": e, "found": {}, "error": None}

        def run():
            pixels = Pixels(e, read)
            try:
                for c in sorted(todo, key=lambda c: (c.z, c.ch)):             # (plane by plane: a compressed one is decoded once)
                    if stop.is_set():
                        return
                    x0, y0, m = cl.inside(c.out[c.z], e.width, e.height)
                    job["found"][self._level_key(c)] = float(
                        pixels.box(c.z, c.ch, x0, y0, x0 + m.shape[1], y0 + m.shape[0])[m].mean()) if m.any() else float("nan")
            except Exception as ex:
                job["error"] = f"Brightness not measured: {ex or type(ex).__name__}"
            finally:
                pixels.planes.clear()
        job["thread"] = threading.Thread(target=run, daemon=True)
        job["thread"].start()
        self.after(30, self._levels_ready)

    def _levels_ready(self):
        job = self.measuring
        if job["thread"].is_alive():
            if job["entry"] is not self.entry:
                job["stop"].set()
            self.after(50, self._levels_ready)
            return
        self.measuring = None
        if job["entry"] is self.levels_for:
            self.level_of.update(job["found"])
            self.level_error = job["error"]
        self._refresh()

    def delete_outside(self):
        """Delete what the histogram on show leaves out."""
        e = self._editable()
        if e is not None:
            ch = self._measured_channel()
            if ch is None:
                out = [g for g in self._groups() if self._wrong_size(g)]
                gone = {c.id for g in out for c in g}
            else:
                out = [c for g in self._groups() for c in self._dim(g) if c.ch == ch]
                gone = {c.id for c in out}
            if gone:
                self.change(e, [c for c in e.cells if c.id not in gone])
                self.say(f"{len(out):,} deleted{f' in {e.channels[ch].name}' if ch is not None else ''}. Undo brings them back.")

    def hover(self, event):
        """The mouse moved over the image (None: it left it): the cell under it is marked in the histogram, whatever tool is on."""
        g = None
        if event is not None and self.entry is not None and self.v.glide is None:
            x, y = self.v.screen_to_image(event.x, event.y)
            g = self._at(x, y, event.widget) or self._ghost_at(x, y, event.widget)
        under = g[0].id if g else None
        if under != self.under:
            self.under = under
            self.sizes.point(self._measure_of(g))

    def _measure_of(self, group):
        """What the histogram on show counts of a cell (see _groups): its size, or its brightness in one channel; None if not known."""
        ch = self._measured_channel()
        if group is None or ch is None:
            return self._size(group) if group and self.entry.pixel_um else None
        return next((v for v in (self._level(c) for c in group if c.ch == ch) if np.isfinite(v)), None)

    def _show_measure(self, groups):
        """The histogram, and how many cells are outside its limits."""
        e = self.entry
        self.dimmest = {ch: self._limit(ch) for ch in self.chs if self._limit(ch)} if e is not None else {}
        self.sizes.under = self._measure_of(self.grouped[3].get(self.under))
        self._measure_levels(groups)
        names = [f"Brightness in {e.channels[c].name}" for c in self.chs if c < len(e.channels)] if e is not None else []
        self.measure_box.configure(values=["Size"] + names)
        ch = self._measured_channel()
        self.measure_box.current(0 if ch is None else 1 + self.chs.index(ch))
        self.excluded = e is not None and any(self._outside(g) for g in groups)
        if ch is not None:
            return self._show_levels(groups, ch)
        low, high = self._range()
        known = groups if e is not None and e.pixel_um else []
        end = max(45, high + 5)
        self.sizes.show(np.array([self._size(g) for g in known], float), np.array([self._unsure(g) for g in known], bool), (low, high),
                        end, 1, 10 if end <= 70 else 20, 1, "µm", [self._size(g) for g in known if g[0].id in self.chosen])
        out = [self._size(g) < low for g in known if self._wrong_size(g)]
        self.outside_button.configure(state=tk.NORMAL if out else tk.DISABLED, text=(
            f"Delete {sum(out):,} smaller, {len(out) - sum(out):,} larger" if out else "None outside the limits"))

    def _show_levels(self, groups, ch):
        mine = [(self._level(c), self._unsure(g)) for g in groups for c in g if c.ch == ch]
        chosen = [self._level(c) for g in groups for c in g if c.ch == ch and c.id in self.chosen]
        values = np.array([v for v, _ in mine], float)
        known = np.isfinite(values)
        off = lambda text: self.outside_button.configure(state=tk.DISABLED, text=text)
        if len(mine) and known.sum() < len(mine) / 2 and (self.measuring is not None or self.level_error):
            self.sizes.tell(self.level_error or "Measuring the cells' brightness...")
            return off("Delete those dimmer")
        values, unsure, limit = values[known], np.array([u for _, u in mine], bool)[known], self._limit(ch)
        end = max(float(np.percentile(values, 99.5)) * 1.1 if len(values) else 0, limit * 1.1, 20.0)
        self.sizes.show(values, unsure, (limit,), end, end / 50, round_step(end / 5), round_step(end / 300),
                        chosen=[v for v in chosen if np.isfinite(v)])
        n = sum(c.ch == ch for g in groups for c in self._dim(g))
        if n:
            self.outside_button.configure(state=tk.NORMAL, text=f"Delete {n:,} dimmer than {limit:,}")
        else:
            off("None dimmer than the limit" if limit else "Drag the red line to set a limit")

    def _color(self, group):
        """The color of a cell's outline: by what it is labelled in, when channels are compared."""
        if len(group) == len(self.chs):
            return SURE
        bits = sum(1 << self.chs.index(c.ch) for c in group)
        single = bits & (bits - 1) == 0
        # (one channel: the first colors, in the channels' order; then the combinations)
        at = bits.bit_length() - 1 if single else len(self.chs) + [b for b in range(3, 1 << len(self.chs)) if b & (b - 1)].index(bits)
        return PART[at % len(PART)]

    def _others_toggled(self):
        self.settings["others"], self.settings["far"] = self.others.get(), self.far.get()
        self._refresh()

    def _shown_channels(self):
        """The channels switched on, less a nuclear stain."""
        if self.entry is None:
            return ()
        return tuple(k for k, (c, st) in enumerate(zip(self.entry.channels, self.v.ch_settings))
                     if st["on"] and not any(n in c.name.lower() for n in NUCLEAR))

    def _list_channels(self):
        """The choices of channel, as they are now (the last: those switched on, compared)."""
        e = self.entry
        values = [f"{k + 1}  {c.name}" for k, c in enumerate(e.channels)] if e is not None else []
        if len(values) > 1:
            now = self._shown_channels()
            values.append("Shown channels, matched" + (f": {self._names(now)}" if len(now) > 1 else ""))
        self.ch_box.configure(values=values)
        if e is not None and self.chs[-1] < len(e.channels):
            self.ch_box.set(f"{self._names()}, matched" if self.comparing else values[self.chs[0]])

    def _channel_picked(self, event=None):
        at = self.ch_box.current()
        self.ch_box.selection_clear()
        self.v.canvas.focus_set()
        if 0 <= at < len(self.entry.channels):
            self._set_channels((at,))
        elif at >= 0:
            self.compare_shown()

    def _set_channels(self, chs):
        names = [self.entry.channels[c].name for c in chs]
        self.settings["compare"] = names if len(chs) > 1 else None
        if len(chs) == 1:
            self.settings["channel"] = names[0]
        self.chs = tuple(chs)
        self.chosen.clear()
        self._list_channels()
        self._refresh()

    def compare_shown(self):
        """Compare the channels switched on now (kept until picked again: switching one off to look at another changes nothing). Cells found
        in them before are matched at once."""
        if self.entry is None:
            return
        chs = self._shown_channels()
        if len(chs) < 2:
            self._list_channels()
            self.say("Switch on the channels to compare first, two or more (click their numbers above the sliders). A nuclear stain, e.g. "
                     "DAPI, is left out.")
            return
        self._set_channels(chs)
        without = [c for c in chs if not any(x.ch == c for x in self.entry.cells or [])]
        if without:
            self.say(f"No cells yet in {self._names(without)}. Find cells searches {self._names()}, one after the other, and matches the cells.")
        else:
            self._look_elsewhere(self.entry)

    def channels_changed(self):
        self._list_channels()
        self.version += 1                            # (other channels' cells are in those channels' colors)

    def image_shown(self):
        """Another image is on show (or none): its cells, read from their file the first time; the channel of the same name as before."""
        self.chosen.clear()
        self.checked = self.under = None
        self.gesture = None
        e = self.entry
        self.ch_box.set("")
        self.chs = (0,)
        if e is not None:
            names = [c.name for c in e.channels]
            want = self.settings.get("channel")
            stain = next((k for k, n in enumerate(names) if not any(m in n.lower() for m in NUCLEAR)), 0)
            both = self.settings.get("compare") or []
            self.chs = (tuple(sorted(names.index(n) for n in both)) if len(both) > 1 and all(n in names for n in both)
                        else (names.index(want) if want in names else stain,))
            if getattr(self.v, 'analysis', None) is not None and self.v.analysis.shown:              # (not read for a panel that isn't on show)
                self.load(e)
        self.channels_changed()
        if self.job is None:
            self.say(getattr(e, "cells_error", None) or "")
        self._refresh()

    def load(self, e):
        if e.cells is None:
            e.cells, e.cells_error = [], None
            try:
                e.cells = e.cells_saved = cl.read(cl.cells_path(e), (e.width, e.height))
            except ValueError as err:               # (left as it is: nothing may be saved over it)
                e.cells_error = f"{err}. Move or rename that file to mark cells on this image afresh."

    def say(self, text):
        self.note.configure(text=text)

    def _refresh(self):
        """The counts, the buttons that can be used, and the picture, after any change."""
        self.version += 1
        e = self.entry
        groups = self._groups()
        self.chosen &= set(self.grouped[3])
        sel = self._chosen_groups()
        todo = [g for g in groups if self._unsure(g)]
        self._show_counts(groups, todo, len(sel))
        self._show_measure(groups)
        ready = e is not None and self.job is None
        self.find_button.configure(text="Stop" if self.job else "Find cells", command=self.stop if self.job else self.find,
                                   state=tk.NORMAL if e is not None or self.job else tk.DISABLED)
        for b, on in ((self.merge_button, len(sel) > 1), (self.both_button, sel), (self.apart_button, any(len(g) > 1 for g in sel)), (self.keep_button, self.chosen), (self.delete_button, self.chosen),
                      (self.next_button, todo), (self.previous_button, todo), (self.drop_button, todo), (self.clear_button, groups),
                      (self.match_button, ready and len(e.channels) > 1),
                      (self.export_button, ready and e.cells)):
            b.configure(state=tk.NORMAL if on else tk.DISABLED)
        if self.comparing != bool(self.pair_row.winfo_manager()):
            self.pair_row.pack(fill=tk.X, pady=(4, 0)) if self.comparing else self.pair_row.pack_forget()
        if (self.far.get() or self.excluded or self.ghosted) and e is not None:
            self.v.schedule_redraw(0)                # (the faint cells are part of the picture: see paint)
        need = self.method() == "cellpose" and not cellpose_engine.installed(self.settings.get("cellpose_folder"))
        if need != bool(self.setup_button.winfo_manager()):
            self.setup_button.pack(side=tk.LEFT, padx=(4, 0)) if need else self.setup_button.pack_forget()
        self.setup_button.configure(state=tk.DISABLED if self.job else tk.NORMAL)
        self.v._draw_annotations()

    def _show_counts(self, groups, todo, chosen):
        """Under the buttons: how many cells; when channels are compared, a line for each combination, with its outlines' color."""
        for w in self.legend_rows:
            w.destroy()
        self.legend_rows = []
        if self.entry is None:
            self.count.configure(text="No image open")
            return
        text = [f"{len(todo)} of them to check"] if todo else []
        if self.comparing:
            kinds = {}
            for g in groups:
                kinds.setdefault(tuple(c.ch for c in g), []).append(g)
            for c in self.chs:
                kinds.setdefault((c,), [])
            kinds.setdefault(self.chs, [])
            for chs, of in sorted(kinds.items(), key=lambda k: (-len(k[0]), k[0])):
                row = ttk.Frame(self.legend)
                row.pack(fill=tk.X)
                color = self._color(of[0]) if of else SURE if chs == self.chs else PART[self.chs.index(chs[0]) % len(PART)]
                swatch = tk.Frame(row, width=12, height=12, background=color, highlightthickness=1, highlightbackground="#606060")
                swatch.keep_colors = True
                swatch.pack(side=tk.LEFT, padx=(0, 6))
                ttk.Label(row, text=f"{self._names(chs)}{' only' if len(chs) == 1 else ''}: {len(of)}").pack(side=tk.LEFT)
                self.legend_rows.append(row)
            text.insert(0, f"{len(groups)} different cell{'s' * (len(groups) != 1)}" + (f", {text.pop(0)}" if text else ""))
        else:
            name = self._names() if self.entry.channels else ""
            text = [f"{name}: {len(groups)} cell{'s' * (len(groups) != 1)}" + (f", {text[0]}" if text else "") if groups else f"{name}: no cells marked"]
        if chosen:
            text.append(f"{chosen} selected")
        self.count.configure(text="\n".join(text))

    def change(self, e, cells):
        """Image e's cells are now `cells`: undoable, and written by the viewer's Save."""
        e.cells_undo = getattr(e, "cells_undo", [])[-49:] + [e.cells]
        self.v._did("analysis", (e, "a change to the cells", lambda: self.undo(e), lambda: self.redo(e, cells)))
        self._changed(e, cells)

    def _changed(self, e, cells):
        e.cells = cells
        e.cells_changed = bool(cl.changes(e.cells_saved, cells, [c.name for c in e.channels]))      # (not if all was undone)
        item = self.v._item_of(e)
        if item is not None:
            self.v._label_item(item)
        self.v._update_annotations_check()
        self._refresh()

    def undo(self, e):
        """Undo the last change to image e's cells (the viewer's Undo came to it). False if there is none left. If that was to one cell,
        of the image on show, it is selected and the view goes back to it; the view stays if it was to several, or added one."""
        if not getattr(e, "cells_undo", None):
            return False
        now = {id(c) for c in e.cells}
        self._changed(e, e.cells_undo.pop())
        back = {c.id for c in e.cells if id(c) not in now}
        if e is self.entry and self.v.analysis.shown and back:
            groups = [g for g in self._groups() if any(c.id in back for c in g)]
            if len(groups) == 1:
                self._go_to(groups[0], "" if self._unsure(groups[0]) else "Undone.")
            else:
                self.say("Undone.")
        return True

    def redo(self, e, cells):
        """Image e's cells are `cells` again, as they were before Undo (the viewer's Redo came to it)."""
        e.cells_undo = getattr(e, "cells_undo", [])[-49:] + [e.cells]
        self._changed(e, cells)
        if e is self.entry and self.v.analysis.shown:
            self.say("Redone.")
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

    def _own(self, canvas):
        """The channel compared whose panel this canvas is; None if it is of another, or of all of them mixed."""
        v = self.v
        ch = v.panel_channels[v.canvases.index(canvas)] if canvas in v.canvases else None
        return ch if self.comparing and ch in self.chs else None

    @staticmethod
    def _own_first(g, own):
        return g if own is None or len(g) < 2 else sorted(g, key=lambda c: c.ch != own)

    def _shown(self, own=None):
        """What can be drawn: [(cell, its outline)], and the boxes around them (n x 4), in image pixels; a cell as a list, one per channel it
        is labelled in (see _groups). In a single plane, the cells seen there; in a picture made of all the planes, every cell, as in the
        plane it is sharpest in. One found in several channels has its outline in channel `own` (see _own), else in the first of them that
        has one there; where there is no such channel, a selected one has all its outlines."""
        z = self._plane_shown()
        away = set()
        if z is not None and self.v.glide is not None:            # (on its way to a cell, maybe in another plane: that cell is seen all the way)
            seen, away = self.v.plane_seen(), self.chosen
            z = seen if seen < self.entry.nz else z
        key = (id(self.entry), self.version, z, frozenset(away))
        if self.index[0] != key:
            self.index = (key, {})
        if own not in self.index[1]:
            groups = self._groups()
            if self.others.get():
                groups = [[c] for c in self.entry.cells or [] if c.ch not in self.chs] + groups     # (these on top)
            items = []
            for g in groups:
                cells = self._own_first(g, own)
                ps = [c.out[c.z if z is None else z] for c in cells if z is None or z in c.out]
                if not ps and g[0].id in away:
                    ps = [cells[0].out[cells[0].z]]
                items += [(g, p) for p in (ps if own is None and g[0].id in self.chosen else ps[:1])]
            boxes = np.array([self._box(p) for _, p in items]).reshape(-1, 4)
            self.index[1][own] = items, boxes
        return self.index[1][own]

    def _box(self, p):
        """The box around an outline (outlines never change, so it is worked out once)."""
        got = self.boxes.get(id(p))
        if got is None:
            got = self.boxes[id(p)] = (p, (*p.min(axis=0).tolist(), *p.max(axis=0).tolist()))         # (p kept: its id stays its own)
        return got[1]

    def _ghosts(self, own=None):
        """The cells drawn faintly: those outside the limits; and, if wanted, those not in the plane on show, where they are nearest
        to it (in channel own, if as near there: see _own). ([(how opaque, color, outline, dashed, cell)], the faintest first; the boxes
        around them)."""
        z = self.v.plane_seen()
        far = self.far.get() and self._plane_shown() is not None and z < self.entry.nz
        shown = self._shown(own)[0]
        key = (id(self.entry), self.version, z, frozenset(self.chosen), own)
        if key not in self.ghosts:
            if any(k[:2] != key[:2] for k in self.ghosts) or len(self.ghosts) > 150:
                self.ghosts = {}
            if len(self.boxes) > 200000:
                self.boxes, self.stamps = {}, (None, {})
            dashed = lambda g: g[0].ch in self.chs and self._unsure(g)
            items = [(EXCLUDED, OUTSIDE, p, dashed(g), g) for g, p in shown if self._faint(g)] if self.excluded else []
            if far:
                here = {g[0].id for g, _ in shown}
                groups = self._groups()
                if self.others.get():
                    groups = [[c] for c in self.entry.cells or [] if c.ch not in self.chs] + groups
                most, less, least = FAR
                for g in groups:
                    if g[0].id not in here:
                        away, p = min(((abs(k - z), p) for c in self._own_first(g, own) for k, p in c.out.items()), key=lambda q: q[0])
                        opaque = max(most - less * (away - 1), least)
                        items.append((opaque * EXCLUDED if self.excluded and self._faint(g) else opaque, self._shade(g), p, dashed(g), g))
            items.sort(key=lambda q: q[0])
            self.ghosts[key] = items, np.array([self._box(p) for _, _, p, _, _ in items]).reshape(-1, 4)
        return self.ghosts[key]

    def _faint(self, g):
        """Drawn faintly, being outside the limits; not while it is selected."""
        return g[0].ch in self.chs and g[0].id not in self.chosen and self._outside(g)

    def _shade(self, g):
        """The color a cell's outline is drawn in, if not selected."""
        if g[0].ch not in self.chs:
            return self.v._swatch_color(g[0].ch)
        if self._outside(g):
            return OUTSIDE
        dim = self._dim(g)
        if dim:
            g = [c for c in g if c not in dim]
        return self._color(g) if self.comparing else DOUBTFUL if self._unsure(g) else SURE

    def paint(self, ims, left, top, keep):
        """The viewer's pictures of the view (one per panel, each at (left, top) on its canvas), about to be shown: with the faint
        cells (see _ghosts) blended into them (keep: into copies); None if there are none in view. (Tk's own lines can't be see-through, and its see-through
        pictures are slow: with dotted outlines in them, panning fell to half the speed.)"""
        self.ghosted = False
        if self.entry is None:
            return None
        moving, owns = self.v.drag is not None or self.v.glide is not None, [self._own(c) for c in self.v.canvases]
        stamps = {own: self._ghost_stamps(moving, own) or [] for own in dict.fromkeys(owns)}
        if not any(stamps.values()):
            return None
        self.ghosted = True
        out = [pic.copy() for pic in ims] if keep else ims
        for pic, own in zip(out, owns):
            for color, x, y, mask in stamps[own]:
                pic.paste(color, (x - left, y - top), mask)
        return out

    def _ghost_stamps(self, moving, own):
        """The faint cells in view (see _ghosts), drawn: [(color, x, y, how opaque: a picture, its top left at (x, y) on the canvas)], the
        farthest first. The pictures are kept: while the view is panned the outlines are the same, only elsewhere."""
        items, boxes = self._ghosts(own)
        if not items:
            return None
        v = self.v
        x0, y0, x1, y1 = v._view_corners()
        seen = np.flatnonzero((boxes[:, 2] > x0) & (boxes[:, 0] < x1) & (boxes[:, 3] > y0) & (boxes[:, 1] < y1))
        if not len(seen):
            return None
        across = float(np.median(boxes[seen, 2] - boxes[seen, 0])) * v.scale
        dots = across < 5 or len(seen) > MANY
        if dots and moving:
            seen = seen[::-(-len(seen) // MOVING)]
        a, b = self._to_canvas(boxes[seen, :2]), self._to_canvas(boxes[seen, 2:])
        r = min(max(across / 4, 1), 3)
        corners = (np.floor((a + b) / 2 - r) if dots else np.floor(np.minimum(a, b)) - 2).astype(int).tolist()
        sig = (v.scale, v._quarter(), v._flipped())
        if self.stamps[0] != sig or len(self.stamps[1]) > 20000:
            self.stamps = (sig, {})
        kept, colors, out = self.stamps[1], {}, []
        for k, (x, y) in zip(seen.tolist(), corners):
            opaque, color, p, dashed, _ = items[k]
            rgb = colors.get(color)
            if rgb is None:
                rgb = colors[color] = tuple(c // 256 for c in self.winfo_rgb(color))
            fill = round(255 * opaque)
            key = (r, fill) if dots else (id(p), fill, dashed)             # (outlines are kept by self.boxes: an id stays its own)
            mask = kept.get(key)
            if mask is None:
                mask = kept[key] = Image.new("L", (round(2 * r) + 1,) * 2, fill) if dots else self._outline_mask(p, fill, dashed)
            out.append((rgb, x, y, mask))
        return out

    def _outline_mask(self, p, fill, dashed):
        """One outline at the zoom on show, drawn as Tk draws those of the plane on show, on a picture just large enough (2 pixels around)."""
        q = self._to_canvas(p)
        q = np.concatenate([q, q[:1]])
        q -= np.floor(q.min(axis=0)) - 2
        w, h = (np.ceil(q.max(axis=0)) + 3).astype(int).tolist()
        im = Image.new("L", (w, h), 0)
        pen = ImageDraw.Draw(im)
        if not dashed:
            pen.line(q.ravel().tolist(), fill=fill, width=2)
            return im
        along = np.concatenate([[0], np.cumsum(np.hypot(*np.diff(q, axis=0).T))])       # (how far along the outline each point is)
        start = np.arange(0, along[-1], sum(DASH_DRAWN))
        ends = np.stack([start, np.minimum(start + DASH_DRAWN[0] - 1, along[-1])], axis=1)
        for line in np.stack([np.interp(ends, along, q[:, 0]), np.interp(ends, along, q[:, 1])], axis=2).reshape(-1, 4).tolist():
            pen.line(line, fill=fill, width=2)
        return im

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
        key = (id(e), self.version, v.plane_seen(), v.scale, v.cx, v.cy, v.screen_size(), v._quarter(), v._flipped(), len(v.canvases), moving, self._own(c))
        if getattr(c, "cells_drawn", None) == key and c.find_withtag("cells"):
            return
        c.delete("cells")
        c.cells_drawn = key
        if key not in self.strokes:                  # (worked out once for the panels that show the same, if of the same size)
            same = lambda k: k[:6] + k[7:-1]
            self.strokes = {k: s for k, s in self.strokes.items() if same(k) == same(key)}
            self.strokes[key] = self._strokes(moving, key[-1])
        dots, lines = self.strokes[key]
        for color, box in dots:
            c.create_rectangle(box, fill=color, outline="", tags="cells")
        for color, width, dash, xy in lines:
            c.create_polygon(xy, outline=color, fill="", width=width, dash=dash, tags="cells")

    def _strokes(self, moving, own):
        """The cells in view as they are drawn: ([(color, box)], a dot for each, when there are too many or they are too small for
        outlines; [(color, line width, dash, canvas points)]). moving: the view is being dragged or zoomed: at most MOVING dots,
        so that it stays smooth, and all of them once it is still."""
        v = self.v
        x0, y0, x1, y1 = v._view_corners()
        items, boxes = self._shown(own)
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
        marks, out = [], []
        for k, (x, y) in zip(seen, middles):
            g, p = items[k]
            mine = g[0].ch in self.chs
            unsure = mine and self._unsure(g)
            color = self._shade(g)
            if mine and g[0].id in self.chosen:
                color = CHOSEN
            elif color == OUTSIDE and mine:
                continue                             # (faint: part of the picture, see _ghosts)
            elif dots:
                marks.append((color, (x - r, y - r, x + r, y + r)))
                continue
            out.append((color, 3 if color == CHOSEN else 2, DASH if unsure else (), self._to_canvas(p).ravel().tolist()))
        return marks, out

    def _at(self, x, y, canvas):
        """The cell (see _groups) at image point (x, y), as drawn on that canvas, the smallest if several; or None."""
        items, boxes = self._shown(self._own(canvas))
        if not items:
            return None
        hits = [items[k] for k in np.flatnonzero((boxes[:, 0] <= x) & (x <= boxes[:, 2]) & (boxes[:, 1] <= y) & (y <= boxes[:, 3]))]
        hits = [(cl.polygon_area(p), g[0].id, g) for g, p in hits if g[0].ch in self.chs and cl.holds(p, x, y)]
        return min(hits)[2] if hits else None

    def _ghost_at(self, x, y, canvas):
        """Of the cells of other planes, if shown (see _ghosts): the one at image point (x, y), the nearest plane's if several; or None."""
        if not self.far.get():
            return None
        items, boxes = self._ghosts(self._own(canvas))
        z, hits = self.v.plane_seen(), []
        for k in np.flatnonzero((boxes[:, 0] <= x) & (x <= boxes[:, 2]) & (boxes[:, 1] <= y) & (y <= boxes[:, 3])).tolist():
            p, g = items[k][2], items[k][4]
            if g[0].ch in self.chs and cl.holds(p, x, y):
                hits.append((min(abs(q - z) for c in g for q in c.out), cl.polygon_area(p), g[0].id, g))
        return min(hits)[3] if hits else None

    # --- the mouse and keys on the image

    def set_tool(self, tool):
        if tool is not None and self._editable() is None:
            return
        if tool is not None:
            self.v.set_tool(None)                    # (which also puts this tab's tool away)
        self.tool = tool
        self.colors()
        self.v._update_cursor()

    def _tool_clicked(self, tool):
        """A tool's button: on; or, if it was on, off. Select switched off deselects too: a selected cell is never drawn faintly, so
        whether the limits leave it out couldn't be seen."""
        if self.tool != tool:
            self.set_tool(tool)
        elif tool == "select":
            self.escape()
        else:
            self.set_tool(None)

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
            hit, plane = self._at(x, y, event.widget), None
            shift = bool(event.state & 0x0001)
            if hit is None:
                hit = self._ghost_at(x, y, event.widget)
                plane = hit[0].z if hit is not None else None
            if hit is not None:
                ids = {c.id for c in hit}
                self.chosen = (self.chosen - ids if ids <= self.chosen else self.chosen | ids) if shift else ids
                self._refresh()
                if plane is not None and ids <= self.chosen:         # (its plane comes into view, the place staying where it is)
                    self.v.travel_to(self.v.cx, self.v.cy, self.v.scale, plane)
                return True
            if not shift:
                self.chosen.clear()
                self._refresh()
            self.gesture = ("box", event.widget, [(event.x, event.y)])
        elif self.tool == "add":
            self.add_at(x, y, event.widget)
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
            items, _ = self._shown(self._own(c))
            for g, p in items:
                x, y = cl.centroid(p)
                if g[0].ch in self.chs and x0 <= x <= x1 and y0 <= y <= y1:
                    self.chosen |= {c.id for c in g}
            self._refresh()
        elif kind == "draw":
            self._drawn(ends, c, pts, (event.x_root, event.y_root))
        else:
            self._split(*ends, c)

    # --- corrections

    def _channel_at(self, canvas):
        """The channel that a cell added on this canvas is for: the one on show; when channels are compared, the one in whose panel it is.
        None, and says so, if that isn't one of them."""
        if not self.comparing:
            return self.chs[0]
        ch = self.v.panel_channels[self.v.canvases.index(canvas)] if canvas in self.v.canvases else None
        if ch in self.chs:
            return ch
        self.say(f"Do that in the panel of the channel the cell is labelled in: {' or '.join(self._names([c]) for c in self.chs)}"
                 + (" (Separate channels, at the top right, shows them side by side)." if self.v.panel_channels == [None] else "."))
        return None

    def _drawn(self, p, canvas, pts, at):
        """An outline was drawn: p, in image pixels; pts, on the canvas. at: where the mouse is, on the screen."""
        e = self._editable()
        if e is None or len(p) < 3:
            return
        p = np.clip(p, 0, (e.width, e.height))
        if cl.polygon_area(p) * self.v.scale ** 2 < 30:                  # (a slip of the mouse, most likely)
            self.say("That outline is too small to add. Zoom in to draw it.")
            return
        own = self._own(canvas) if self.comparing else self.chs[0]
        if own is not None:
            self._add_drawn(e, p, (own,))
            return
        # (which channel is it labelled in? The outline stays on screen while a menu asks)
        canvas.create_polygon([v for q in pts for v in q], outline=CHOSEN, fill="", width=2, tags="cellsdraw")
        self.say("Which channel is this cell labelled in?")
        menu, picked = tk.Menu(self, tearoff=False), []

        def pick(chs):
            picked.append(chs)
            canvas.delete("cellsdraw")
            if e is self.entry:
                self._add_drawn(e, p, chs)

        def closed():
            if not picked:
                canvas.delete("cellsdraw")
                self.say("The outline was not added, as no channel was picked.")
            menu.destroy()
        menu.add_command(label="Labelled in:", state=tk.DISABLED)
        for ch in self.chs:
            menu.add_command(label=self._names([ch]), command=lambda ch=ch: pick((ch,)))
        menu.add_command(label="Both" if len(self.chs) == 2 else "All of them", command=lambda chs=self.chs: pick(chs))
        menu.add_separator()
        menu.add_command(label="Don't add it")
        waits = self.tk.call("tk", "windowingsystem") != "x11"           # (elsewhere, tk_popup returns once the menu is closed)
        if not waits:
            menu.bind("<Unmap>", lambda event: self.after(100, closed) if event.widget is menu else None)
        try:
            menu.tk_popup(*at)
        finally:
            menu.grab_release()
            if waits:
                self.after(100, closed)                                  # (what was picked is run first)

    def _add_drawn(self, e, p, chs):
        """Outline p, drawn by hand, is a cell of channels chs; or, around the middle of the selected cell, its new outline there."""
        shown, sel = self._plane_shown(), self._chosen_groups()
        last = min(self.v.z_max_plane, e.nz - 1)
        old = {c.ch: c for c in sel[0] if c.ch in chs} if len(sel) == 1 else {}
        plane = lambda c: c.z if shown is None else shown                # (a picture of all planes shows a cell as in its own)
        if not any(cl.holds(p, *cl.centroid(c.out.get(plane(c), c.out[c.z]))) for c in old.values()):
            old = {}
        id, new = cl.next_id(e.cells), {}
        for ch in chs:
            c = old.get(ch)
            if c is not None:
                new[c.id] = c.changed(out={**c.out, plane(c): p}, edited=True, ok=True)
            else:
                z = next((plane(o) for o in old.values()), last if shown is None else shown)
                new[id] = cl.Cell(id, ch, z, {z: p}, src=cl.DRAWN)
                id += 1
        if len(chs) > 1:                             # (one cell, whatever else is near)
            ids = set(new)
            new = {i: c.changed(ok=True, bright=(), same=set(c.same) | ids - {i}, apart=set(c.apart) - ids) for i, c in new.items()}
        z = next(iter(new.values())).z if shown is None else shown
        self.chosen = set(new)
        there = {c.id for c in e.cells}
        self.change(e, [new.get(c.id, c) for c in e.cells] + [c for i, c in new.items() if i not in there])
        self._choose_whole()
        if old:
            self.say(f"The selected cell's outline in {self._names(chs)}" + (f", plane {z + 1}," if e.nz > 1 else "") + " was replaced.")
        else:
            self.say(f"Cell added in {self._names(chs)}" + (f", plane {z + 1}." if e.nz > 1 else "."))

    def _choose_whole(self):
        """Select all of each selected cell: in every channel it is matched in."""
        self.chosen = {c.id for g in self._chosen_groups() for c in g}
        self._refresh()

    def _split(self, a, b, canvas):
        e = self._editable()
        if e is None:
            return
        parts, gone, id = [], [], cl.next_id(e.cells)
        for c in self._at(*((a + b) / 2), canvas) or []:                  # (in each channel it is labelled in)
            two = cl.split(c, a, b, id + len(parts))
            if two is not None:
                parts += two
                gone.append(c)
        if not parts:
            self.say("To split a cell, drag a line across it, from outside it on one side to outside it on the other.")
            return
        self.chosen = {c.id for c in parts}
        self.change(e, [c for c in e.cells if c not in gone] + parts)

    def _chosen_groups(self):
        """The selected cells, each as a list (see _groups)."""
        self._groups()
        found = {id(g): g for g in (self.grouped[3].get(i) for i in sorted(self.chosen)) if g is not None}
        return list(found.values())

    def _chosen_cells(self):
        return [c for g in self._chosen_groups() for c in g]

    def merge(self):
        """The selected cells made one, in each channel they are labelled in."""
        e, sel = self._editable(), self._chosen_cells()
        if e is None or len(self._chosen_groups()) < 2:
            return
        made, gone, id = [], [], cl.next_id(e.cells)
        for ch in self.chs:
            of = [c for c in sel if c.ch == ch]
            if len(of) > 1:
                made.append(cl.merge(of, id + len(made)))
                gone += of
        if not made:
            self.say("These are of different channels: \"In both\" makes them one cell.")
            return
        self.chosen = {c.id for c in made} | {c.id for c in sel if c not in gone}
        self.change(e, [c for c in e.cells if c not in gone] + made)
        self._choose_whole()

    def pair(self):
        """"In both": the selected cells, of different channels, are one; or the one selected is labelled in the other channel too."""
        e, sel = self._editable(), self._chosen_groups()
        if e is None or not self.comparing or not sel:
            return
        cells, add = [c for g in sel for c in g], []
        on = len(sel) == 1 and self._unsure(sel[0])
        if len(sel) > 1:
            if len({c.ch for c in cells}) < len(cells):
                self.say("A cell can have only one outline in each channel: select one of each, or Merge those of the same channel.")
                return
        else:
            lacking = [ch for ch in self.chs if ch not in {c.ch for c in cells}]
            to = lacking if len(lacking) < 2 else cl.missed(sel[0], self.chs)
            if not to:
                self.say("It is matched in all the channels compared already." if not lacking else
                         f"In which channel? Use Add or Draw in its panel: {' or '.join(self._names([c]) for c in lacking)}.")
                return
            id = cl.next_id(e.cells)
            add = [cells[0].changed(id=id + k, ch=ch, src=cl.ADDED, same=(), apart=()) for k, ch in enumerate(to)]
        ids = {c.id for c in cells + add}
        new = {c.id: c.changed(ok=True, bright=(), same=set(c.same) | ids - {c.id}, apart=set(c.apart) - ids) for c in cells + add}
        self.chosen = ids
        self.change(e, [new.get(c.id, c) for c in e.cells] + [new[c.id] for c in add])
        if on:
            self._was_checked(cells[0], "Labelled in both.")

    def separate(self):
        """The selected cells' outlines in the different channels are different cells."""
        e = self._editable()
        if e is None:
            return
        new = {}
        for g in self._chosen_groups():
            ids = {c.id for c in g}
            if len(g) > 1:
                new.update((c.id, c.changed(ok=True, same=set(c.same) - ids, apart=set(c.apart) | ids - {c.id})) for c in g)
        if new:
            self.change(e, [new.get(c.id, c) for c in e.cells])

    def keep(self):
        e, sel = self._editable(), self._chosen_groups()
        if e is None or not sel:
            return
        on, ids = len(sel) == 1 and self._unsure(sel[0]), {c.id for g in sel for c in g}
        self.change(e, [c.changed(ok=True) if c.id in ids else c for c in e.cells])
        if on:
            self._was_checked(sel[0][0], "Kept.")

    def delete_key(self):
        """The Delete key: the selected cells', unless none of this tab's tools is chosen and an annotation is selected."""
        return (self.tool is not None or not self.v._selection()) and self.delete()

    def delete(self):
        """Delete the selected cells. True if there were any."""
        e, sel = self._editable(), self._chosen_groups()
        if e is None or not sel:
            return False
        on, ids = len(sel) == 1 and self._unsure(sel[0]), {c.id for g in sel for c in g}
        self.change(e, [c for c in e.cells if c.id not in ids])
        if on:
            self._was_checked(sel[0][0], "Deleted.")
        return True

    def clear(self):
        e = self._editable()
        if e is not None:
            self.change(e, [c for c in e.cells if c.ch not in self.chs])
            self.say("Undo brings them back.")

    def _doubtful(self):
        """The cells to check, in strips across the image, so that the next is usually near."""
        return sorted((g for g in self._groups() if self._unsure(g)), key=lambda g: self._place(g[0]))

    @staticmethod
    def _place(c):
        x, y = c.center
        return y // 1000, x, c.id

    def delete_doubtful(self):
        e = self._editable()
        if e is not None:
            todo = self._doubtful()
            gone = {c.id for g in todo for c in g}
            self.change(e, [c for c in e.cells if c.id not in gone])
            self.say(f"{len(todo)} deleted. Undo brings them back.")

    def _was_checked(self, cell, what):
        """A cell to check was kept or deleted: on to the next, or (as ticked) the view stays there, and "Next to check" goes on from it."""
        self.checked = cell
        if self.go_on.get() and self._doubtful():
            self.chosen.clear()                      # (so that it goes on from this one)
            self.next_doubtful()
            return
        self.say(what + (" \"Next to check\" goes on." if self._doubtful() else " None left to check."))

    def next_doubtful(self, way=1):
        """To the next cell to check after the one selected (or last checked), or the one before it (way -1); round again at the end."""
        if self.entry is None:
            return
        todo = self._doubtful()
        after = next(iter(self._chosen_cells()), self.checked)
        if not todo:
            self.chosen.clear()
            self.say("None left to check.")
            self._refresh()
            return
        at = self._place(after) if after is not None else None
        if way < 0:
            group = next((g for g in reversed(todo) if at is not None and self._place(g[0]) < at), todo[-1])
        else:
            group = next((g for g in todo if at is not None and self._place(g[0]) > at), todo[0])
        if self.tool is None:
            self.set_tool("select")                  # (so that Delete, and clicks, are for cells)
        self._go_to(group)

    def _go_to(self, group, text=""):
        """Select a cell and take the view to it, in the plane it is sharpest in; saying `text`, or why it is to be checked."""
        cell = self.checked = group[0]
        self.chosen = {c.id for c in group}
        elsewhere = cl.missed(group, self.chs)
        self.say(text or f"Found in {self._names([c.ch for c in group])}, but {self._names(elsewhere)} is bright here too. \"In both\" if it is labelled "
                 "there; Keep if not." if elsewhere else "Seen in few planes. Keep it, or Delete it.")
        v = self.v
        self._refresh()
        v.travel_to(*cell.center, max(v.scale, 60 / (2 * max(cell.radius, 1))),      # (at least 60 pixels across on screen)
                    cell.z if self.entry.nz > 1 else None)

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
        files = {e.files.get((z, ch)) for z in planes for ch in self.chs} - {None}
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

    def _detector(self, method):
        """The function that finds cells in a stack: see cells_simple.detect."""
        if method == "simple":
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

    def _start(self, e, ch, method, planes, box, wanted, params, then, what="finding cells", prefix=""):
        def say(kind, value):
            self.messages.put((kind, prefix + value if kind == "text" else value))
        s = Search(e, Pixels(e, self.v.read_plane_whole), self._detector(method), ch, planes, box, wanted, params, say)
        self.job = {"what": what, "stop": s.stop, "then": then, "entry": e, "cellpose": method == "cellpose", "thread": s.thread}
        cold = self.job["cellpose"] and self.engine.process is None
        self.say(prefix + ("Starting Cellpose (some 10 seconds the first time)..." if cold else "Finding cells..."))
        self._refresh()
        s.thread.start()
        self.after(50, self._poll)

    def find(self):
        """Look for cells in the channel on show; or in each of the channels compared, one after the other, and then match them."""
        planes = self._planes_to_search(self.entry) if self.entry is not None else []
        e = self._ready(planes)
        area = self._area(e) if e is not None else None
        if area is None:
            return
        box, wanted, inside = area
        params, chs, method = self._params(e), self.chs, self.method()
        mpx = (box[2] - box[0]) * (box[3] - box[1]) / 1e6 * len(planes) / params["scale"] ** 2
        rate = self.settings.get("seconds_per_mpx", {}).get(method, 2.1 if method == "cellpose" else 0.1)
        minutes = mpx * rate / 60 * len(chs)
        if minutes > 10 and not self.v.messagebox.askokcancel(
                "Find cells", f"This will take about {minutes:.0f} minutes" + (f" for the {len(chs)} channels" if len(chs) > 1 else "")
                + (" with an NVIDIA card, and much longer without one" if method == "cellpose" and "seconds_per_mpx" not in self.settings else "")
                + ". You can go on working in the viewer, and stop it at any time (what it has found by then stays).\n\nA smaller area, one "
                "plane, or Detail: Fast takes less.", parent=self.v.root):
            return
        counts = []

        def start(k):
            prefix = f"{e.channels[chs[k]].name} ({k + 1} of {len(chs)}): " if len(chs) > 1 else ""
            self._start(e, chs[k], method, planes, box, wanted, params, lambda s: then(s, k), prefix=prefix)

        def then(s, k):
            if s.searched_mpx > 5:
                self.settings.setdefault("seconds_per_mpx", {})[method] = round(s.seconds / s.searched_mpx, 3)
            if s.covered:
                new, n = cl.add_detected(e.cells, [c for c in s.found if inside(*c.center)], chs[k],
                                         lambda x, y: s.was_covered(x, y) and inside(x, y), planes)
                counts.append(n)
                self.change(e, new)
            if s.stop.is_set():
                self.say("Stopped. " + (f"{sum(counts)} cells found by then." if counts else "Nothing was changed."))
            elif k + 1 < len(chs):
                start(k + 1)
            elif len(chs) > 1 and e is self.entry and chs == self.chs:
                self._look_elsewhere(e)
            else:
                n = sum(counts)
                self.say("No cells found." if not n else f"{n} cell{'s' * (n != 1)} found. Not saved yet: Save all writes them.")
        start(0)

    def _look_elsewhere(self, e):
        """Having matched the channels compared: which of the cells found in only some of them are bright in the others too, to be checked by
        eye (see cells.bright_elsewhere)."""
        if self.job is not None:
            return
        chs, groups = self.chs, list(self._groups())
        files = {e.files.get((z, c)) for g in groups for z in [g[0].z] for c in chs} - {None}
        if not groups:
            self.say("No cells found.")
            return
        if any(self.v.is_online_only(f) for f in files):
            self.say("Matched. Not looked for cells missed in one channel but bright there: some of the image's files are online-only in OneDrive.")
            return

        def work(say, stop):
            def progress(done, of):
                if stop.is_set():
                    raise Stopped()
                if done % 50 == 0:
                    say(f"Comparing channels: {100 * done // max(of, 1)}%")
            pixels = Pixels(e, self.v.read_plane_whole)
            try:
                return cl.bright_elsewhere(groups, chs, pixels.box, e.width, e.height, progress)
            finally:
                pixels.planes.clear()

        def then(bright):
            if bright is None:
                self.say("Stopped: the cells are matched, but not looked for in the other channels.")
                return
            # (what was known of channels not compared now stays; cells changed meanwhile are new ones, and left as they are)
            looked, cells = {c for g in groups for c in g}, []
            for c in e.cells:
                now = tuple(sorted({x for x in c.bright if x not in chs} | set(bright[c.id]))) if c in looked else c.bright
                cells.append(c if now == c.bright else c.changed(bright=now))
            if any(a is not b for a, b in zip(cells, e.cells)):
                self._changed(e, cells)
            n = sum(bool(cl.missed(g, chs)) and self._unsure(g) for g in self._groups()) if chs == self.chs else 0
            self.say("Cells matched." + (f" {n} found in one channel only {'is' if n == 1 else 'are'} bright in another too: go through them with "
                                         "Next to check." if n else ""))
        self._background("comparing channels", work, then, entry=e)

    def add_at(self, x, y, canvas):
        """Add the cell at image point (x, y): the area around it searched, and the cell found there taken."""
        e = self.entry
        if self.job is not None:
            self.say("Wait until the search is done, or stop it.")
            return
        ch = self._channel_at(canvas)
        if ch is None:
            return
        if any(c.ch == ch for c in self._at(x, y, canvas) or []):
            self.say("There is a cell here already.")
            return
        planes = self._planes_to_search(e)
        e = self._ready(planes)
        if e is None or not (0 <= x < e.width and 0 <= y < e.height):
            return
        shown, method = self._plane_shown(), self.method()
        params = {**self._params(e), "min_um": 3}
        half = int(np.ceil(1.2 * params["max_um"] / params["px_um"])) // 4      # (the search adds a wide margin of its own)
        box = (max(0, int(x) - half), max(0, int(y) - half), min(e.width, int(x) + half), min(e.height, int(y) + half))

        def pick(s):
            here = [c for c in s.found if any(cl.holds(p, x, y) for z, p in c.out.items() if shown is None or z == shown)]
            return min(here, key=lambda c: c.radius, default=None)

        def then(s):
            c = pick(s)
            if c is None and not s.stop.is_set() and s.params["more"] < 2:       # (a faint one: once more, less choosy)
                self._start(e, ch, method, planes, box, lambda *t: True, {**params, "more": 2}, then, "outlining a cell")
                return
            if c is None:
                self.say("" if s.stop.is_set() else "No cell was recognized there. Draw outlines it by hand.")
                return
            c = c.changed(id=cl.next_id(e.cells), src=cl.ADDED)
            if ch in self.chs and e is self.entry:
                self.chosen = {c.id}
            self.change(e, e.cells + [c])
            self._choose_whole()
            self.say("Cell added" + (f", seen in {len(c.out)} plane{'s' * (len(c.out) != 1)}." if e.nz > 1 else "."))
        self._start(e, ch, method, planes, box, lambda *t: True, params, then, "outlining a cell")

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
        if self.measuring is not None:
            self.measuring["stop"].set()
            self.measuring["thread"].join(5)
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
        hold_input(dlg)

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
        cells, chs, groups, least = list(e.cells), self.chs, self._groups(), self.min_planes()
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
                cl.write_csv(path, cells, e, chs, groups, least, pixels.box, progress)
            finally:
                pixels.planes.clear()
            return True
        self._background("measuring cells", work, lambda done: self.say(
            f"{len(cells)} cells exported to {os.path.basename(path)}" if done else "Export stopped."), entry=e)

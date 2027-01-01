"""The scatterplot of the "Subtract channels" window (channel_subtract.SubtractDialog): the base channel's pixels against the adjustment
channel's, in a window that floats beside it, with the line that the amount on the slider stands for. If the dots bend away from
any straight line, no single amount fits both the dim and the bright pixels.

Lines can be drawn on it (drag), to mark where the dots of one feature lie and compare those of other parts of the image, and the axes
locked at what they show. Both stay until the viewer is closed, for the channels they were made with.

The dots are single full-resolution pixels of the part in view in the preview (never averages or the pyramid's: a mean of pixels hides a bend,
and the preview's small copy has fewer gray levels), with the adjustment channel shifted as it will be in the new channel. Of a
large view only some patches are read: half of them spread evenly over it, half picked for the adjustment channel's brightness, since
labelled cells, which tell most about the line, are rare. If the files aren't on this computer, the preview's small copy is used."""
import threading
import tkinter as tk
from tkinter import ttk

import numpy as np
from PIL import Image, ImageTk

from modal_window import hold_input

PATCH = 64                  # pixels: a patch's side
PATCHES = 48                # how many are read of a view that is larger than them all
EXTRA = 8                   # pixels read around a patch beyond the shift: small nudges then need no new reading
SETTLE_MS = 250             # the view must rest this long before pixels are read for it
DOT = 2                     # screen pixels: a dot's side
LEFT, BOTTOM, TOP, RIGHT = 62, 44, 10, 14          # the margins around the plot
DOTS = {"light": (32, 96, 176), "dark": (110, 168, 255)}
POINTED = {"light": "#c000a0", "dark": "#ffe040"}       # the mark for the pixel under the mouse in the preview
DRAG = 4                    # screen pixels: a shorter drag is a click, and draws nothing
NEAR = 6                    # screen pixels: a right-click this close to a drawn line removes it
NO_RANGE = (0.0, 1.0, 0.0, 1.0)
LINE, TREND = "#ff6a3d", {"light": "#208030", "dark": "#7fe08a"}


def choose_patches(base, adjust, step, rect, patch=PATCH, count=PATCHES):
    """Which squares of `rect` = (x0, y0, x1, y1), a part of the image, to read: [(x0, y0, x1, y1)], from the two channels' small copies
    (every `step`-th pixel). All of it if it isn't larger than that many patches."""
    x0, y0, x1, y1 = rect
    if x1 <= x0 or y1 <= y0:
        return []
    if (x1 - x0) * (y1 - y0) <= patch * patch * count:
        return [rect]
    n = max(1, round(patch / step))                                 # (a patch in the small copy)
    b, a = (p[y0 // step:max(-(-y1 // step), y0 // step + 1), x0 // step:max(-(-x1 // step), x0 // step + 1)] for p in (base, adjust))
    rows, cols = max(1, a.shape[0] // n), max(1, a.shape[1] // n)
    peak = lambda p: p[:rows * n, :cols * n].reshape(rows, min(n, p.shape[0]), cols, min(n, p.shape[1])).max(axis=(1, 3))      # noqa: E731
    bright, there = peak(a).astype(float), (peak(a) > 0) | (peak(b) > 0)
    spots = np.argwhere(there)
    if not len(spots):
        return []
    picked = set()
    if len(spots) <= count:
        picked.update(map(tuple, spots))
    else:
        side = int(np.ceil(np.sqrt(count / 2 * rows * cols / len(spots))))      # (a grid with about half of `count` on the tissue)
        for i in range(side):
            for j in range(side):
                at = int((i + 0.5) * rows / side), int((j + 0.5) * cols / side)
                if there[at] and len(picked) < count // 2:
                    picked.add(at)
        levels = bright[there]
        order = np.argsort(levels)
        # (evenly spaced in brightness, not the brightest ones only: the line is to be judged all along)
        for want in np.linspace(np.median(levels), levels.max(), count - len(picked))[::-1]:
            k = min(int(np.searchsorted(levels[order], want)), len(order) - 1)
            near = next((q for d in range(len(order)) for q in (k - d, k + d) if 0 <= q < len(order) and tuple(spots[order[q]]) not in picked), None)
            if near is not None:
                picked.add(tuple(spots[order[near]]))
    out = []
    for r, c in sorted(picked):
        px, py = min(max((x0 // step + c * n) * step, x0), x1 - 1), min(max((y0 // step + r * n) * step, y0), y1 - 1)
        out.append((int(px), int(py), int(min(px + patch, x1)), int(min(py + patch, y1))))
    return out


def base_level(x, y, amount, background):
    """What the base channel has where the adjustment channel is at its background, by the dots nearest to that: the line goes through there."""
    if not len(x):
        return 0.0
    n = min(max(len(x) // 50, 200), len(x))
    near = np.argpartition(np.abs(x - background), n - 1)[:n]
    return float(np.median(y[near] - amount * (x[near] - background)))


def trend(x, y, bins=24, least=30):
    """The dots' median height along the plot, [(x, y)]: in steps of equal width, those with too few dots left out."""
    if len(x) < least:
        return []
    lo, hi = np.percentile(x, (0.1, 99.95))
    if hi <= lo:
        return []
    at = np.clip(((x - lo) / (hi - lo) * bins).astype(int), -1, bins)
    at[(x < lo) | (x > hi)] = -1
    return [(float(np.median(x[m])), float(np.median(y[m]))) for m in (at == k for k in range(bins)) if np.count_nonzero(m) >= least]


def dot_cover(counts, opacity):
    """How much of the ground is hidden (0-1) where `counts` dots lie on each other, each hiding `opacity` of what is under it."""
    return 1 - (1 - opacity) ** counts


def good_opacity(counts):
    """An opacity at which the crowded parts of the plot still differ, and a lone dot can be seen."""
    c = counts[counts > 0]
    return 0.3 if not c.size else float(np.clip(1 - 0.1 ** (1 / max(np.percentile(c, 97), 1)), 0.05, 0.5))


def ticks(lo, hi, about=5):
    raw = max(hi - lo, 1e-9) / about
    p = 10 ** np.floor(np.log10(raw))
    step = next(m * p for m in (1, 2, 5, 10) if m * p >= raw)
    return [float(v) for v in np.arange(np.ceil(lo / step), np.floor(hi / step) + 1) * step]


class ScatterWindow:
    """dialog: the SubtractDialog it belongs to, which calls follow() whenever something there has changed, and hands over what read() found."""

    def __init__(self, dialog):
        self.d = dialog
        self.token = 0                      # (counts what was asked for: a reading for something earlier is dropped)
        self.asked = self.made_for = self.lined_for = None
        self.pieces = []                    # what was read: [((x0, y0, x1, y1) of the patch, its corner with the surround, base, adjust)]
        self.x = self.y = np.zeros(0, np.float32)
        self.curve = []
        self.sharp = True
        self.auto = self.view = NO_RANGE         # (x from, to, y from, to): of all the dots, and as shown
        self.zoomed = False                 # (with the wheel, since)
        # (axis, 0: x, 1: y; its channel's name) -> (from, to), where a fixed range was chosen: kept until the viewer is closed, so that sections can be compared
        if not hasattr(dialog.v, "scatter_ranges"):
            dialog.v.scatter_ranges = {}
        self.fixed = dialog.v.scatter_ranges
        # (x channel's name, y channel's name) -> the lines drawn on that plot, [(x0, y0, x1, y1)] in pixel values: kept as the ranges are
        if not hasattr(dialog.v, "scatter_marks"):
            dialog.v.scatter_marks = {}
        self.all_marks = dialog.v.scatter_marks
        self.drawing = None                 # the line being drawn: [x0, y0, x1, y1] in pixel values, and where the button went down
        self.counts = self.photo = None
        self.closed = False
        self.jobs = {}
        win = self.win = tk.Toplevel(dialog.win)              # (of that window, which holds the input: this one then gets it too)
        win.title("Scatterplot of the two channels")
        win.transient(dialog.win)
        body = ttk.Frame(win, padding=8)
        body.pack(fill=tk.BOTH, expand=True)
        self.note = ttk.Label(body, text="", style="Muted.TLabel", justify=tk.LEFT, wraplength=520)
        self.note.pack(side=tk.BOTTOM, anchor=tk.W, pady=(4, 0))
        row = ttk.Frame(body)
        row.pack(side=tk.BOTTOM, fill=tk.X, pady=(6, 0))
        self.locked = tk.BooleanVar(win, False)
        box = ttk.Checkbutton(row, text="Lock axes", variable=self.locked, command=self._lock_clicked)
        box.pack(side=tk.LEFT)
        dialog.xv.Tooltip(box, "Keep both axes at the ranges shown now, whatever part of the image is in view: the same as setting a fixed range for "
                               "each. They stay for these channels, in other sections too, until you untick this or close the viewer. "
                               "Unticked: both fit all the dots again.")
        ttk.Button(row, text="Reset zoom", command=self._reset_zoom).pack(side=tk.RIGHT)
        self.clear = ttk.Button(row, text="Clear lines", command=self._clear_marks)
        self.clear.pack(side=tk.RIGHT, padx=(0, 6))
        dialog.xv.Tooltip(self.clear, "Remove the lines drawn on the plot. To remove one, right-click it.")
        row = ttk.Frame(body)
        row.pack(side=tk.BOTTOM, fill=tk.X, pady=(6, 0))
        ttk.Label(row, text="Dot opacity").pack(side=tk.LEFT)
        self.place = tk.DoubleVar(win, 0.5)
        self.by_hand = False                # (the opacity was set here: it stays)
        slider = ttk.Scale(row, from_=0, to=1, variable=self.place, length=150, command=lambda v: self._opacity_moved())
        slider.pack(side=tk.LEFT, padx=(8, 16))
        self.with_trend = tk.BooleanVar(win, True)
        box = ttk.Checkbutton(row, text="Show median of the dots", variable=self.with_trend, command=self._draw_lines)
        box.pack(side=tk.LEFT)
        dialog.xv.Tooltip(box, "The green curve is the median of the base channel at each brightness of the adjustment channel. Where it bends "
                               "away from a straight line, the two channels aren't in proportion, or the dots are of several kinds, each "
                               "with a line of its own (e.g. labelled cells and glowing tissue): zoom the preview in on one kind to see it alone.")
        self.canvas = tk.Canvas(body, width=520, height=420, highlightthickness=0, background=self._color("field"))
        self.canvas.pack(fill=tk.BOTH, expand=True)
        c = self.canvas
        c.bind("<Configure>", lambda e: self._later("draw", 30, self._draw))
        c.bind("<MouseWheel>", lambda e: self._zoom(1.25 ** dialog.xv.wheel_notches(e.delta), e.x, e.y))
        c.bind("<Button-4>", lambda e: self._zoom(1.25, e.x, e.y))
        c.bind("<Button-5>", lambda e: self._zoom(1 / 1.25, e.x, e.y))
        c.bind("<Double-Button-1>", lambda e: self._reset_zoom() if self._axis_at(e.x, e.y) is None else None)
        c.bind("<Button-1>", lambda e: self._clicked(e.x, e.y))
        c.bind("<B1-Motion>", lambda e: self._dragged(e.x, e.y))
        c.bind("<ButtonRelease-1>", lambda e: self._released(e.x, e.y))
        for button in ("<Button-2>", "<Button-3>"):             # (a Mac's right button is 2)
            c.bind(button, lambda e: self._remove_mark(e.x, e.y))
        c.bind("<Motion>", lambda e: c.configure(cursor="hand2" if self._axis_at(e.x, e.y) is not None else "crosshair" if self._in_plot(e.x, e.y) else ""))
        win.bind("<Escape>", lambda e: (self._escape(), "break")[1])
        win.protocol("WM_DELETE_WINDOW", self.close)
        win.minsize(360, 320)
        win.geometry(f"+{dialog.win.winfo_rootx() + dialog.win.winfo_width() + 12}+{dialog.win.winfo_rooty()}")
        dialog.v._keep_on_screen(win)
        self.follow()

    def _theme(self):
        r = self.canvas.winfo_rgb(self._color("field")) if hasattr(self, "canvas") else (0, 0, 0)
        return "light" if sum(r) > 3 * 32768 else "dark"

    def _color(self, name):
        return self.d.xv.PAL[name]

    def _later(self, what, ms, call):
        if what in self.jobs:
            self.win.after_cancel(self.jobs[what])

        def run():
            self.jobs.pop(what, None)
            if not self.closed:
                call()
        self.jobs[what] = self.win.after(ms, run)

    # --- which pixels

    def _wanted(self):
        """What the dots are of: the section, its two channels and the part in view."""
        d = self.d
        return None if d.source is None else (id(d.img), d.z, d.pair(), d.view_part())

    def follow(self):
        """Something in the dialog has changed (or not): bring the plot up to date with it."""
        if self.closed:
            return
        want = self._wanted()
        if want != self.asked:
            fresh = self.asked is None or want is None or want[:3] != self.asked[:3]
            self.asked = want
            self.token += 1                 # (whatever is being read is of no use now)
            if fresh:                       # (other channels: these dots say nothing of them. Of a view that moved, they stay until the new ones are in)
                self.pieces, self.made_for = [], None
                self.zoomed = False
                self._pair_up()
            if want is not None:
                self._later("read", SETTLE_MS, self._read)
        elif self.pieces and self.made_for != self._moves():
            self._later("pair", 15, self._pair_up)
        if self.lined_for != (self.d.amount, self.d.background):
            self._draw_lines()
        self.show_pointer()

    def _moves(self):
        return self.d.shift, self.d.grow, self.d.background

    def _read(self):
        d = self.d
        if self._wanted() != self.asked or self.asked is None:
            return
        self.token += 1
        token, img, z, pair, e = self.token, d.img, d.z, d.pair(), d.img.entry
        source, rect = d.source, self.asked[3]
        self.reach = [int(np.ceil(abs(s))) + EXTRA for s in d.shift]
        why = d.files_why_not(pair)
        if why is not None:
            s = source["step"]
            view = tuple(slice(rect[k] // s, -(-rect[k + 2] // s)) for k in (1, 0))
            base, adjust = (np.asarray(a[view]) for a in source["arrays"])
            self.arrived(token, [(None, None, base, adjust)], f"Full resolution can't be read ({why}): these are averages, from the small copy.")
            return
        self.note.configure(text="Reading pixels...")
        results, pool, (rx, ry) = d.results, d.xv._READ_POOL, self.reach

        def work():
            readers = []
            try:
                patches = choose_patches(*source["arrays"], source["step"], rect)
                around = [(max(x0 - rx, 0), max(y0 - ry, 0), min(x1 + rx, e.width), min(y1 + ry, e.height)) for x0, y0, x1, y1 in patches]
                got = []
                for c in pair:
                    reader = img.row_reader(z, c)
                    if reader is None:      # (a compressed file: decoded whole)
                        p = img.plane(z, c, stale=lambda: token != self.token)
                        got.append([np.array(p[y0:y1, x0:x1]) for x0, y0, x1, y1 in around])
                        continue
                    readers.append(reader)
                    parts = []
                    for k in range(0, len(around), 6):          # (a few patches at a time: the preview's own reading waits in the same line)
                        rows = [[pool.submit(reader.row, y, x0, x1 - x0, 1) for y in range(y0, y1)] for x0, y0, x1, y1 in around[k:k + 6]]
                        try:
                            parts += [np.stack([f.result() for f in r]) for r in rows]
                        finally:            # (nothing may read on once the reader is closed)
                            for f in [f for r in rows for f in r]:
                                f.cancel() or f.exception()
                        if token != self.token:
                            return
                    got.append(parts)
                results.put(("scatter", token, ([(p, a[:2], b, q) for p, a, b, q in zip(patches, around, *got)], "")))
            except d.xv.StaleRead:
                pass
            except Exception as err:
                results.put(("scatter", token, ([], f"Can't read it: {err}")))
            finally:
                for reader in readers:
                    reader.close()
        threading.Thread(target=work, daemon=True).start()

    def arrived(self, token, pieces, problem):
        """What _read found (in Tk's thread)."""
        if self.closed or token != self.token:
            return
        self.pieces, self.problem = pieces, problem
        self._pair_up()

    # --- the dots

    def _pair_up(self):
        """The two values of each pixel read, the adjustment channel shifted as in the new channel."""
        d = self.d
        xs, ys = [], []
        if self.pieces:
            shift, grow, background = self.made_for = self._moves()
            if any(int(np.ceil(abs(s))) + 3 > r for s, r in zip(shift, self.reach)) and self.pieces[0][0] is not None:
                self._read()                # (moved further than what was read around the patches)
                return
            for patch, corner, base, adjust in self.pieces:
                moved = adjust
                if patch is not None:
                    x0, y0, x1, y1 = (v - corner[k % 2] for k, v in enumerate(patch))
                    moved = d.moved_part(base, adjust, corner, (y0, y1, x0, x1))
                    base, adjust = base[y0:y1, x0:x1], adjust[y0:y1, x0:x1]
                there = (base > 0) | (adjust > 0)           # (not outside the scan's tiles)
                xs.append(moved[there])
                ys.append(base[there])
        self.x, self.y = (np.concatenate(v).astype(np.float32) if v else np.zeros(0, np.float32) for v in (xs, ys))
        self.curve = trend(self.x, self.y)
        if len(self.x):
            self.auto = tuple(float(v) for a in (self.x, self.y) for v in self._range(a))
            text = f"{len(self.x):,} pixels of the part in view in the preview" + (
                f", from {len(self.pieces)} patches (half of them chosen to include bright cells)." if len(self.pieces) > 1 else ".") + " Click an axis to set its range. Drag in the plot to draw a line; right-click a line to remove it."
            self.note.configure(text=self.problem or text)
        elif self.pieces or self.asked is None:
            self.note.configure(text=(self.pieces and self.problem) or "")
        elif getattr(self, "problem", ""):
            self.note.configure(text=self.problem)
        if not self.zoomed:
            self.view = self.full
        self._draw()

    @staticmethod
    def _range(a):
        lo, hi = float(a.min()), float(a.max())
        room = 0.03 * max(hi - lo, 1)
        return max(lo - room, 0), hi + room

    # --- the axes' ranges

    def _name(self, axis):
        """The name of the channel on an axis (0: x, the adjustment channel; 1: y, the base channel)."""
        return self.d.img.entry.channels[self.d.pair()[1 - axis]].name

    def _fixed(self, axis):
        return self.fixed.get((axis, self._name(axis)))

    @property
    def full(self):
        """The ranges when not zoomed: fixed, where that was chosen, else of all the dots."""
        return tuple(float(v) for axis in (0, 1) for v in self._fixed(axis) or self.auto[2 * axis:2 * axis + 2])

    def _axis_at(self, x, y):
        """Which axis (its numbers or its name) is at this place of the canvas: 0 (x), 1 (y), or None."""
        left, top, w, h = self._plot()
        return 0 if y > top + h and x >= left else 1 if x < left and y <= top + h else None

    def _clicked(self, x, y):
        axis = self._axis_at(x, y)
        self.drawing = None
        if self.d.img is None:
            return
        if axis is not None:
            self.ask_range(axis)
        elif self._in_plot(x, y):
            at = self._to_data(x, y)
            self.drawing = [*at, *at], (x, y)

    def set_range(self, axis, limits):
        """limits: (from, to), or None: of all the dots, whatever they are."""
        if limits is None:
            self.fixed.pop((axis, self._name(axis)), None)
        else:
            self.fixed[(axis, self._name(axis))] = limits
        self._reset_zoom()

    def _lock_clicked(self):
        """Lock axes: both fixed at what is shown, or both automatic again."""
        lock = self.locked.get()
        if self.d.img is None or lock and self.auto == NO_RANGE:          # (nothing is shown yet)
            self.locked.set(False)
            return
        for axis in (0, 1):
            key = axis, self._name(axis)
            if lock:                        # (to a tenth: the numbers can be seen and changed by a click on the axis)
                lo, hi = self.view[2 * axis:2 * axis + 2]
                self.fixed[key] = (round(lo, 1), round(hi, 1)) if hi - lo >= 5 else (lo, hi)
            else:
                self.fixed.pop(key, None)
        self._reset_zoom()

    # --- lines drawn by hand

    def _in_plot(self, x, y):
        left, top, w, h = self._plot()
        return left <= x <= left + w and top <= y <= top + h

    def _to_data(self, x, y):
        """The pixel values at a place of the canvas (or at the plot's edge, if it is outside)."""
        left, top, w, h = self._plot()
        xa, xb, ya, yb = self.view
        return xa + min(max((x - left) / w, 0), 1) * (xb - xa), ya + min(max((top + h - y) / h, 0), 1) * (yb - ya)

    @property
    def marks(self):
        """The lines drawn on the plot of these two channels."""
        return [] if self.d.img is None else self.all_marks.setdefault((self._name(0), self._name(1)), [])

    def _dragged(self, x, y):
        if self.drawing is not None:
            self.drawing[0][2:] = self._to_data(x, y)
            self._draw_marks()

    def _released(self, x, y):
        if self.drawing is None:
            return
        line, (x0, y0) = self.drawing
        self.drawing = None
        if np.hypot(x - x0, y - y0) >= DRAG:
            self.marks.append((*line[:2], *self._to_data(x, y)))
        self._draw_marks()

    def _remove_mark(self, x, y):
        """A right-click: the drawn line nearest to it goes, if one is close."""
        def away(mark):
            p, a, b = np.array((x, y), float), np.array(self._to_canvas(*mark[:2])), np.array(self._to_canvas(*mark[2:]))
            t = min(max(np.dot(p - a, b - a) / max(np.dot(b - a, b - a), 1e-9), 0), 1)
            return np.hypot(*(p - a - t * (b - a)))
        if self.marks and self._in_plot(x, y):
            far, k = min((away(m), k) for k, m in enumerate(self.marks))
            if far <= NEAR:
                del self.marks[k]
                self._draw_marks()

    def _clear_marks(self):
        self.marks.clear()
        self._draw_marks()

    def _escape(self):
        if self.drawing is not None:        # (a line being drawn: that is given up, not the window)
            self.drawing = None
            self._draw_marks()
        else:
            self.close()

    def _draw_marks(self):
        self.canvas.delete("marks")
        for x0, y0, x1, y1 in self.marks + ([self.drawing[0]] if self.drawing else []):
            self._line([(x0, y0), (x1, y1)], self._color("fg"), 2, "marks")
        self.clear.state(["!disabled" if self.marks else "disabled"])

    def ask_range(self, axis):
        """A click on an axis: automatic, or a range to be typed."""
        dlg = tk.Toplevel(self.win)
        dlg.title(f"Range of the {'xy'[axis]} axis")
        dlg.transient(self.win)
        dlg.resizable(False, False)
        body = ttk.Frame(dlg, padding=12)
        body.pack()
        ttk.Label(body, text=f"{self._name(axis)} ({'xy'[axis]} axis)").grid(row=0, column=0, columnspan=4, sticky=tk.W, pady=(0, 6))
        fixed = self._fixed(axis)
        kind = tk.StringVar(dlg, "auto" if fixed is None else "fixed")
        ttk.Radiobutton(body, text="Auto: fits all the dots", value="auto", variable=kind).grid(row=1, column=0, columnspan=4, sticky=tk.W)
        ttk.Radiobutton(body, text="Fixed: from", value="fixed", variable=kind, command=lambda: boxes[0].focus_set()).grid(row=2, column=0, sticky=tk.W, pady=(4, 0))
        texts, boxes = [], []
        for k, v in enumerate(fixed or [round(v) for v in self.view[2 * axis:2 * axis + 2]]):
            texts.append(tk.StringVar(dlg, f"{v:.10g}"))
            boxes.append(ttk.Entry(body, textvariable=texts[k], width=9, justify=tk.RIGHT))
            boxes[k].grid(row=2, column=1 + 2 * k, padx=4, pady=(4, 0))
            boxes[k].bind("<Key>", lambda e: kind.set("fixed") if e.char and e.char.isprintable() or e.keysym in ("BackSpace", "Delete") else None)
            boxes[k].bind("<FocusIn>", lambda e: e.widget.select_range(0, tk.END))
        ttk.Label(body, text="to").grid(row=2, column=2, pady=(4, 0))
        ttk.Label(body, text="A fixed range stays for this channel, in other sections too,\nuntil you set it back or close the viewer.",
                  style="Muted.TLabel").grid(row=3, column=0, columnspan=4, sticky=tk.W, pady=(8, 0))
        wrong = ttk.Label(body, text="", foreground=self._color("warn"))
        wrong.grid(row=4, column=0, columnspan=4, sticky=tk.W)
        row = ttk.Frame(body)
        row.grid(row=5, column=0, columnspan=4, sticky=tk.E, pady=(6, 0))

        def done():
            dlg.grab_release()
            dlg.destroy()
            hold_input(self.d.win)          # (which had it before)

        def accept():
            limits = None
            if kind.get() == "fixed":
                try:
                    limits = tuple(float(t.get().strip().replace(",", ".")) for t in texts)
                except ValueError:
                    limits = (0, 0)
                if not (np.isfinite(limits).all() and limits[1] > limits[0]):
                    wrong.configure(text="Type two numbers, the smaller one first.")
                    return
            done()
            self.set_range(axis, limits)
        ttk.Button(row, text="OK", command=accept).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(row, text="Cancel", command=done).pack(side=tk.LEFT)
        dlg.bind("<Return>", lambda e: accept())
        dlg.bind("<Escape>", lambda e: (done(), "break")[1])
        dlg.protocol("WM_DELETE_WINDOW", done)
        dlg.geometry(f"+{self.canvas.winfo_rootx() + 80}+{self.canvas.winfo_rooty() + 120}")
        self.d.v._keep_on_screen(dlg)
        (boxes[0] if fixed else dlg).focus_set()
        hold_input(dlg)

    # --- drawing

    def _plot(self):
        """The plot's place on the canvas: left, top, width, height."""
        return LEFT, TOP, max(self.canvas.winfo_width() - LEFT - RIGHT, 20), max(self.canvas.winfo_height() - TOP - BOTTOM, 20)

    def _to_canvas(self, x, y):
        left, top, w, h = self._plot()
        xa, xb, ya, yb = self.view
        return left + (x - xa) / (xb - xa) * w, top + h - (y - ya) / (yb - ya) * h

    def _draw(self):
        c, (left, top, w, h) = self.canvas, self._plot()
        c.delete("all")
        self.photo = self.counts = None
        fg, faint = self._color("fg"), self._color("tile_line")
        xa, xb, ya, yb = self.view
        for v in ticks(xa, xb):
            x = self._to_canvas(v, ya)[0]
            c.create_line(x, top, x, top + h, fill=faint)
            c.create_text(x, top + h + 4, anchor=tk.N, text=f"{v:g}", fill=fg)
        for v in ticks(ya, yb):
            y = self._to_canvas(xa, v)[1]
            c.create_line(left, y, left + w, y, fill=faint)
            c.create_text(left - 5, y, anchor=tk.E, text=f"{v:g}", fill=fg)
        self.image = c.create_image(left, top, anchor=tk.NW)
        c.create_rectangle(left, top, left + w, top + h, outline=self._color("muted"))
        if self.d.img is not None:
            a, b = (f"{self._name(axis)} ({what}{', fixed range' if self._fixed(axis) else ''})"
                    for axis, what in enumerate(("adjustment channel", "base channel")))
            c.create_text(left + w / 2, top + h + 22, anchor=tk.N, text=a, fill=fg)
            c.create_text(4, top + h / 2, anchor=tk.N, angle=90, text=b, fill=fg)
        if len(self.x):
            px = np.floor((self.x - xa) / (xb - xa) * w - (DOT - 1) / 2).astype(np.int64)
            py = np.floor(h - (self.y - ya) / (yb - ya) * h - (DOT - 1) / 2).astype(np.int64)
            wide, tall = w + 2 * DOT, h + 2 * DOT
            ok = (px >= -DOT) & (px < w) & (py >= -DOT) & (py < h)
            n = np.bincount((py[ok] + DOT) * wide + px[ok] + DOT, minlength=wide * tall).reshape(tall, wide)
            self.counts = sum(n[DOT - j:DOT - j + h, DOT - i:DOT - i + w] for j in range(DOT) for i in range(DOT))
            if not self.by_hand and not self.zoomed:
                self._set_opacity(good_opacity(self.counts))
            self._paint()
        self._draw_lines()
        self._draw_marks()
        self.locked.set(self.d.img is not None and all(self._fixed(axis) for axis in (0, 1)))         # (also if set by clicks on the axes)

    @property
    def opacity(self):
        return float(0.005 * 200 ** self.place.get())           # (0.5% to 100%, finer at the low end)

    def _set_opacity(self, value):
        self.place.set(float(np.log(value / 0.005) / np.log(200)))

    def _opacity_moved(self):
        self.by_hand = True
        self._paint()

    def _paint(self):
        """The dots, as a picture: see-through where there are few."""
        if self.counts is None:
            return
        alpha = (255 * dot_cover(self.counts, min(self.opacity, 0.9999))).round().astype(np.uint8)
        picture = np.empty((*alpha.shape, 4), np.uint8)
        picture[..., :3] = DOTS[self._theme()]
        picture[..., 3] = alpha
        self.photo = ImageTk.PhotoImage(Image.fromarray(picture), master=self.canvas)
        self.canvas.itemconfigure(self.image, image=self.photo)

    def line(self):
        """The line that the amount stands for: (its height at the adjustment channel's background, its slope). The new channel is what is above
        it, plus that height."""
        return base_level(self.x, self.y, self.d.amount, self.d.background), self.d.amount

    def _draw_lines(self):
        c = self.canvas
        c.delete("lines")
        d = self.d
        self.lined_for = (d.amount, d.background)
        self.show_pointer()
        if not len(self.x):
            return
        left, top, w, h = self._plot()
        level, slope = self.line()
        xa, xb, ya, yb = self.view
        if self.with_trend.get() and len(self.curve) > 1:
            self._line(self.curve, TREND[self._theme()], 2)
        f = lambda x: level + slope * (x - d.background)        # noqa: E731
        self._line([(xa, f(xa)), (xb, f(xb))], LINE, 2)
        c.create_text(left + 8, top + 6, anchor=tk.NW, fill=LINE, tags="lines", text=f"{100 * slope:.4g}% of the adjustment channel")

    def show_pointer(self):
        """Mark where the pixel under the mouse in the preview is in the plot (at the edge, if it is outside), and say its two values."""
        c = self.canvas
        c.delete("pointer")
        got = self.d.under_pointer() if len(self.x) else None
        if got is None:
            return
        x, y, across = got
        name_b, name_a = (self.d.img.entry.channels[i].name for i in self.d.pair())
        left, top, w, h = self._plot()
        px, py = self._to_canvas(x, y)
        color = POINTED[self._theme()]
        inside = left <= px <= left + w and top <= py <= top + h
        px, py = min(max(px, left), left + w), min(max(py, top), top + h)
        c.create_oval(px - 7, py - 7, px + 7, py + 7, outline=color, width=2, tags="pointer", dash=() if inside else (2, 2))
        if inside:
            c.create_oval(px - 2, py - 2, px + 2, py + 2, fill=color, outline="", tags="pointer")
        c.create_text(left + w - 6, top + 6, anchor=tk.NE, justify=tk.RIGHT, fill=color, tags="pointer",
                      text=f"Under the mouse: {name_a} {x:.0f}, {name_b} {y:.0f}" + (f"\n(average of about {across} x {across} pixels: zoom in for single ones)"
                                                                           if across > 1 else "")
                      + ("" if inside else "\n(outside the plot)"))

    def _line(self, points, color, width, tag="lines"):
        """A line through data points, cut at the plot's edge."""
        left, top, w, h = self._plot()
        for (x0, y0), (x1, y1) in zip(points, points[1:]):
            (ax, ay), (bx, by) = self._to_canvas(x0, y0), self._to_canvas(x1, y1)
            t0, t1 = 0.0, 1.0
            for p, q0, lo, hi in ((bx - ax, ax, left, left + w), (by - ay, ay, top, top + h)):
                if abs(p) < 1e-9:
                    if not lo <= q0 <= hi:
                        t0, t1 = 1.0, 0.0
                    continue
                a, b = sorted(((lo - q0) / p, (hi - q0) / p))
                t0, t1 = max(t0, a), min(t1, b)
            if t1 > t0:
                self.canvas.create_line(ax + t0 * (bx - ax), ay + t0 * (by - ay), ax + t1 * (bx - ax), ay + t1 * (by - ay), fill=color,
                                        width=width, tags=tag)

    def _zoom(self, factor, x, y):
        left, top, w, h = self._plot()
        xa, xb, ya, yb = self.view
        fx, fy = min(max((x - left) / w, 0), 1), min(max((top + h - y) / h, 0), 1)
        out, full = [], self.full
        for axis, (lo, hi, f, (least, most)) in enumerate(((xa, xb, fx, full[:2]), (ya, yb, fy, full[2:]))):
            if self._fixed(axis):           # (stays as it was set)
                out += [least, most]
                continue
            span = min(max((hi - lo) / factor, min(10, most - least)), most - least)
            start = min(max(lo + f * (hi - lo) - f * span, least), most - span)
            out += [start, start + span]
        self.zoomed = not np.allclose(out, full)
        self.view = tuple(out) if self.zoomed else full
        self._later("draw", 1, self._draw)

    def _reset_zoom(self):
        self.zoomed = False
        self.view = self.full
        self._draw()

    def close(self):
        if self.closed:
            return
        self.closed = True
        self.token += 1
        for job in self.jobs.values():
            self.win.after_cancel(job)
        self.win.destroy()
        self.place = self.with_trend = self.locked = self.photo = None        # (let go in Tk's own thread: see SubtractDialog.close)
        self.pieces = []
        self.d.scatter = None

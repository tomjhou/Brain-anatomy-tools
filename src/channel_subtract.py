"""A new channel made by subtracting one channel from another (the XLEF viewer's "Subtract channels..."), to take out bleed-through, e.g.
of AF555 into Cy5: new = base - amount x (adjustment - background), never below 0, for every pixel of every plane. The background is
the adjustment channel's level where nothing is labelled (see find_background): without it, that level is taken away everywhere too,
and darkens the whole result. (Pixels where the adjustment channel is below its background get a little brighter: leaving them as they
are would take away the noise's upper half only.) The adjustment channel can be shifted by whole or quarter pixels first, where the two
channels don't quite lie on each other. It is always the original that is shifted, by the whole way at once, so that many small steps lose
nothing; only for a part of a pixel is it interpolated (Lanczos-3: a sinc tapered to 6 pixels, which blurs much less than a linear one).

    why_not(entry)          None if a section can get such a channel, else the reason
    Job                     works out what the new channel needs for one or more sections, in a thread
    SubtractDialog          the window that picks the channels and the amount, with a preview that can be zoomed

No pixels are written: only what the channel is made of is kept (its recipe: see czi_reader.set_made), in this viewer's own attachment in the
section's .xlif (see xlef_viewer.add_derived_channel), or beside a Zeiss .czi, which this viewer never changes (xlef_viewer.write_made_channels).
Its pixels are worked out as they are read (xlef_viewer.MadePlane, czi_reader), from the pyramid's reduced copies too. LAS X and ZEN don't show it.
A .jpx's sections all get it, in a new .jpx: see jpx_add_channel, which this window hands over to. (Before 2027, an .xlef's channels were
written out as TIFFs, <section>--sub01--z00.tif, and a reduced copy per pyramid level. Those are still read; ConvertJob replaces them.)

The viewer runs as __main__, so it is not imported here (that would load it a second time): its functions are reached through the module
that the viewer object's class is from (_viewer_module)."""
import concurrent.futures
import os
import queue
import sys
import threading
import time
import tkinter as tk
import tkinter.font as tkfont
import uuid
from tkinter import ttk

import numpy as np
from PIL import Image, ImageTk

import channel_scatter
import tile_match
from modal_window import hold_input

MAX_AMOUNT = 2.0            # the slider's end: 200% of the adjustment channel (more can be typed)
MAX_TYPED = 50.0            # the most that can be typed (5000%)
STEP_AMOUNT = 0.001         # an arrow key's or a wheel click's step: 0.1%
SETTLE_MS = 120             # ms the view must rest before its sharp pixels are read
MARGIN = 0.2                # read this much more than the view on each side, so that a small pan needs no new reading
MIN_ZOOM_OUT, MAX_ZOOM = 0.8, 16.0      # x the fit's zoom; screen pixels per image pixel
MAX_SHIFT = 500             # pixels the adjustment channel can be shifted, each way
FINE_SHIFT = 0.25           # pixels: its smallest step
CHUNK = 512                 # rows subtracted at once
MAX_DIFFERENCE = 1          # pixel values that a channel written out as files may be from what its recipe gives (its settings were kept rounded)
WORKERS = 4


class Cancelled(Exception):
    """The user stopped the job."""


def _viewer_module(viewer):
    return sys.modules[type(viewer).__module__]


def subtract(base, adjust, amount, background=0.0, top=65535, out=None, blank=None):
    """base - amount x (adjust - background), rounded, within 0 to `top`, in base's own type. Arrays of the same shape. Pixels that are 0
    in both (outside a stitched scan's tiles) stay 0; blank: which these are, if `adjust` has been shifted."""
    if out is None:
        out = np.empty(base.shape, base.dtype)
    a = np.multiply(adjust, -np.float32(amount), dtype=np.float32)
    a += base
    if background:
        a += np.float32(amount * background)
        a[(base == 0) & (adjust == 0) if blank is None else blank] = 0
    np.rint(a, out=a)
    np.clip(a, 0, min(top, np.iinfo(out.dtype).max), out=a)
    out[...] = a
    return out


def _peaks(h):
    """The peaks of a smooth curve that stand out: [(place, height)], from left to right. Two neighbours count as two only if the curve
    falls between them to under 70% of the lower one."""
    peaks = [i for i in range(len(h)) if h[i] >= 0.05 * h.max() and h[i] > (h[i - 1] if i else -1)
             and h[i] >= (h[i + 1] if i + 1 < len(h) else -1)]
    out = []
    for i in peaks:
        if out and h[out[-1]:i + 1].min() > 0.7 * min(h[out[-1]], h[i]):
            if h[i] > h[out[-1]]:
                out[-1] = i
        else:
            out.append(i)
    return [(i, h[i]) for i in out]


def find_background(a):
    """The background level of a channel, from a small copy of the whole section: the most common value of its tissue, i.e. the peak of
    its histogram (labelled cells are its tail, however bright). If the darkest peak is the bare glass around the tissue, with a
    second peak that a good part of the section belongs to, that one. Zeros (outside a stitched scan's tiles) are left out. 0 if
    there is nothing to tell it from."""
    v = np.asarray(a)[::max(1, a.shape[0] // 1000), ::max(1, a.shape[1] // 1000)]
    v = v[v > 0].astype(np.float64)
    if v.size < 100:
        return 0.0
    # (A copy from an 8-bit pyramid level has few different values, far apart: spread each over the gap to its neighbours, or the
    # histogram is a comb)
    u, at = np.unique(v, return_inverse=True)
    if len(u) == 1:
        return float(u[0])
    edges = np.concatenate(([u[0] - (u[1] - u[0]) / 2], (u[1:] + u[:-1]) / 2, [u[-1] + (u[-1] - u[-2]) / 2]))
    v = edges[at] + np.random.default_rng(0).random(len(v)) * (edges[at + 1] - edges[at])
    x = np.sqrt(np.maximum(v, 0))                   # (as noise grows with brightness, peaks are about equally wide then)
    lo, hi = np.percentile(x, [0.1, 99])
    if hi <= lo:
        return float(np.median(v))
    h, edges = np.histogram(x, 200, (lo, hi))
    k = np.exp(-0.5 * (np.arange(-12, 13) / 4) ** 2)
    h = np.convolve(np.pad(h.astype(float), 12), k / k.sum(), "valid")
    peaks = _peaks(h)
    best = peaks[0]
    if len(peaks) > 1:
        valley = peaks[0][0] + int(np.argmin(h[peaks[0][0]:peaks[1][0] + 1]))
        if (x > edges[valley]).mean() >= 0.15:
            best = max(peaks[1:], key=lambda p: p[1])
    return float(np.rint(((edges[best[0]] + edges[best[0] + 1]) / 2) ** 2))


def measure_background(xv, entry, c):
    """find_background of channel c of a section, from its middle plane, read here (as SubtractDialog shows it)."""
    img = xv.OpenImage(entry)
    try:
        a = img.overview(entry.nz // 2, c)
        if a is None:
            raise ValueError("a file is missing")
        return find_background(a)
    finally:
        img.close()


def lanczos(f):
    """The weights (their sum is 1) of the 6 pixels at -3 to 2 from a pixel, for its value once the picture is moved by f (0-1) pixels."""
    x = np.arange(-3, 3) + f
    w = np.where(np.abs(x) < 3, np.sinc(x) * np.sinc(x / 3), 0)
    return (w / w.sum()).astype(np.float32)


def shifted_rows(a, base, r, n, shift, fill):
    """Rows r to r + n of `a` moved by shift = (x, y) pixels (to the right, down; not only whole ones), as float32. What is moved in from
    outside the image, or from outside a stitched scan's tiles (0 in `a` and in `base`, the other channel), counts as `fill`: with the
    background there, no hard edge is interpolated across, and nothing is taken away where the shift leaves the image bare."""
    h, w = a.shape
    (ix, iy) = (int(np.floor(s)) for s in shift)
    fx, fy = shift[0] - ix, shift[1] - iy
    top, left = r - iy - (3 if fy else 0), -ix - (3 if fx else 0)       # (where the piece of `a` that is needed starts)
    rows, cols = n + (5 if fy else 0), w + (5 if fx else 0)
    p = np.full((rows, cols), fill, np.float32)
    y0, y1, x0, x1 = max(top, 0), min(top + rows, h), max(left, 0), min(left + cols, w)
    if y1 > y0 and x1 > x0:
        part = a[y0:y1, x0:x1]
        inside = p[y0 - top:y1 - top, x0 - left:x1 - left]
        inside[...] = part
        inside[(part == 0) & (base[y0:y1, x0:x1] == 0)] = fill
    if fy:
        p = _weighted([p[k:k + n] for k in range(6)], lanczos(fy))
    if fx:
        p = _weighted([p[:, k:k + w] for k in range(6)], lanczos(fx))
    return np.maximum(p, 0, out=p)


def _weighted(parts, weights):
    out = parts[0] * weights[0]
    one = np.empty_like(out)
    for p, k in zip(parts[1:], weights[1:]):
        out += np.multiply(p, k, out=one)
    return out


def in_rows(part, h, rows=CHUNK):
    """part(r, n) for all of h rows, a few at a time in several threads. Not for Tk's thread (see SubtractDialog._shifted)."""
    with concurrent.futures.ThreadPoolExecutor(WORKERS) as pool:
        list(pool.map(lambda r: part(r, min(rows, h - r)), range(0, h, rows)))


def subtract_plane(base, adjust, amount, background=0.0, top=65535, shift=(0, 0), cancelled=lambda: False, progress=None, threads=True):
    """subtract() for whole planes (hundreds of MB), a few chunks of rows at a time. progress: told now and then how much is done (0-1).
    threads=False: all in this thread (for a small part, that is quicker)."""
    if base.shape != adjust.shape:
        raise ValueError(f"the two channels differ in size ({base.shape[1]} x {base.shape[0]} and {adjust.shape[1]} x {adjust.shape[0]})")
    out = np.empty(base.shape, np.dtype(base.dtype).newbyteorder("="))
    lock, rows_done = threading.Lock(), [0]

    def part(r, n):
        if cancelled():
            raise Cancelled()
        rows, other, blank = np.asarray(base[r:r + n]), np.asarray(adjust[r:r + n]), None
        if any(shift):
            blank = (rows == 0) & (other == 0)
            other = shifted_rows(adjust, base, r, n, shift, background)
        subtract(rows, other, amount, background, top, out[r:r + n], blank)
        if progress is not None:
            with lock:
                rows_done[0] += n
                progress(rows_done[0] / base.shape[0])
    if not threads:
        for r in range(0, base.shape[0], 128):
            part(r, min(128, base.shape[0] - r))
        return out
    in_rows(part, base.shape[0], 128)       # (few rows: from a slow drive, several pieces are read at once before the first is done)
    return out


def move_in_tiles(adjust, base, background, shift, grow, tiles, corner, step, box):
    """The part box = (first row, end, first column, end) of `adjust`, moved as tile_match.move says. What is outside the scan's tiles counts as
    background, as in shifted_rows."""
    a = np.array(adjust, np.float32)
    a[(adjust == 0) & (base == 0)] = background
    return tile_match.move(a, corner, step, shift, grow, tiles, box)


def subtract_in_tiles(base, adjust, amount, background, top, shift, grow, tiles, corner, step, box, threads=False):
    """subtract() of the part `box` of two pictures (which have what is around it too), the adjustment channel moved by move_in_tiles."""
    r0, r1, c0, c1 = box
    out = np.empty((r1 - r0, c1 - c0), np.dtype(base.dtype).newbyteorder("="))
    far = int(np.ceil(tile_match.reach(shift, grow, tiles)[1] / step)) + 4

    def part(r, n):
        y0, y1 = max(r0 + r - far, 0), min(r0 + r + n + far, len(base))
        moved = move_in_tiles(adjust[y0:y1], base[y0:y1], background, shift, grow, tiles, (corner[0], corner[1] + y0 * step), step,
                              (r0 + r - y0, r0 + r + n - y0, c0, c1))
        rows, other = (a[r0 + r:r0 + r + n, c0:c1] for a in (base, adjust))
        subtract(rows, moved, amount, background, top, out[r:r + n], (rows == 0) & (other == 0))
    if threads:
        in_rows(part, len(out))
    else:
        for r in range(0, len(out), CHUNK):
            part(r, min(CHUNK, len(out) - r))
    return out


def why_not(entry):
    """None if `entry` can get a channel made by subtraction, else why not (from what is known already: no file is looked at)."""
    if getattr(entry, "copy_of", None):
        return "it is a copy from another project that isn't saved yet (save first)"
    if entry.czi:
        return "it is a color photo" if entry.photo else None if len(entry.channels) > 1 else "it has only one channel"
    if entry.jpx:
        return None if len(entry.channels) > 1 else "it has only one channel"
    if entry.vsi or entry.tiff:
        return "only for sections of a LAS X experiment (.xlef)"
    if entry.read_only or entry.lif_block is not None:
        return "its data is in a .lif: save it as an .xlef first"
    if entry.problem:
        return "the viewer cannot read it"
    if len(entry.channels) < 2:
        return "it has only one channel"
    if len(set(entry.files.values())) == 1 and [c.lut.lower() for c in entry.channels[:3]] == ["red", "green", "blue"]:
        return "it is a color photo"
    return None


def files_why_not(entry, channels, is_online_only):
    """None if every plane of these channels can be read on this computer, else why not."""
    if entry.jpx:
        return "its file is online-only (download it first)" if is_online_only(entry.vsi[0]) else None
    files = [entry.files.get((z, c)) for z in range(entry.nz) for c in channels]
    if not all(files) or not all(os.path.exists(f) for f in files):
        return "some of its full-resolution files are missing"
    if any(is_online_only(f) for f in files):
        return "its full-resolution files are online-only (download them first)"
    return None


def _some_rows(h, n=24):
    """n rows spread over a height of h."""
    return sorted({int((k + 0.5) * h / n) for k in range(n)})


def written_differs(xv, entry, i, recipe, quick=False, progress=None, cancelled=lambda: False):
    """How far entry's channel number i, written out as files, is from what `recipe` gives: the largest difference of any pixel (quick: of
    some rows, if they can be read alone)."""
    worst = 0
    for z in range(entry.nz):
        made = xv.MadePlane(entry, recipe, z)
        f, shape = entry.files[(z, i)], made.shape
        layout = xv.raw_layout(f, entry.pages.get((z, i)), shape)
        if quick and layout is not None and made.layout(shape) is not None:
            a, b = made.reader(), xv._RowReader(f, layout[0], layout[1], entry.width, layout[2])
            try:
                pairs = [(a.row(r, 0, entry.width, 1), b.row(r, 0, entry.width, 1)) for r in _some_rows(entry.height)]
            finally:
                a.close()
                b.close()
        else:
            tell = None if progress is None else lambda part, z=z: progress((z + 0.8 * part) / entry.nz)
            new, old = made.whole(tell, cancelled), xv.read_plane_whole(entry, z, i)
            if new.shape != old.shape:
                return float("inf")
            pairs = ((new[r:r + CHUNK], old[r:r + CHUNK]) for r in range(0, entry.height, CHUNK))
        for a, b in pairs:
            if cancelled():
                raise Cancelled()
            worst = max(worst, int(np.abs(a.astype(np.int32) - b).max(initial=0)))
        if progress is not None:
            progress((z + 1) / entry.nz)
    return worst


def recipe_of(xv, entry, i):
    """The recipe of entry's channel number i, made in this viewer. One that was written out as files kept its settings and the names of the two
    channels: the channels with these names now are tried, and the recipe is only taken if it gives some rows of the files. None if
    there is none that does (a channel was renamed since, a file is missing, ...)."""
    d = entry.channels[i].derived
    if "recipe" in d:
        return d["recipe"]
    if "found_recipe" in d:
        return d["found_recipe"]

    def named(name):
        out = []
        for k, c in enumerate(entry.channels[:i]):
            if name in (c.name, c.saved_name):
                r = k if c.derived is None else recipe_of(xv, entry, k)
                if r is not None:
                    out.append(r)
        return out
    for base in named(d["base"]):
        for adjust in named(d["adjust"]):
            r = {"base": base, "adjust": adjust, "amount": float(d["amount"]), "background": float(d["background"]),
                 "shift": [float(v) for v in d["shift"]], "top": int(entry.channels[i].max_value)}
            try:
                if written_differs(xv, entry, i, r, quick=True) <= MAX_DIFFERENCE:
                    d["found_recipe"] = r
                    return r
            except (KeyError, OSError, ValueError):
                pass
    return None


class Recipe:
    """One section's new channel, worked out in the viewer's thread: what it is made of."""

    def __init__(self, xv, entry, base, adjust, amount, background=0.0, by_hand=False, replace=None, shift=(0, 0), grow=(0, 0)):
        """background: the adjustment channel's, or None to estimate it when the section's turn comes; by_hand: it was picked or typed.
        replace: the number of the added channel that the new one takes the place of (None: it is one more). shift: (x, y) pixels the
        adjustment channel is moved by; grow: how that changes within a tile (a .czi's: see tile_match)."""
        self.by_hand, self.replace, self.shift, self.grow = by_hand, replace, shift, grow
        self.xv, self.background = xv, background
        self.entry, self.base, self.adjust, self.amount = entry, base, adjust, amount
        self.max_value = entry.channels[base].max_value
        self.id = uuid.uuid4().hex
        # (a made channel goes in as its own recipe: it can then be changed or removed without this one)
        self.sources = [i if entry.channels[i].derived is None else recipe_of(xv, entry, i) for i in (base, adjust)]

    def info(self):
        """What is kept of the channel (see xlef_viewer.Channel.derived)."""
        ch = self.entry.channels
        recipe = {"base": self.sources[0], "adjust": self.sources[1], "amount": float(self.amount),
                  "background": float(self.background), "shift": [float(s) for s in self.shift], "top": int(self.max_value)}
        if any(self.grow):
            recipe["grow"] = [float(g) for g in self.grow]
        return {"base": ch[self.base].name, "adjust": ch[self.adjust].name, "amount": self.amount, "background": self.background,
                "by_hand": self.by_hand, "shift": self.shift, "date": time.strftime("%Y-%m-%d %H:%M"), "frames": {}, "levels": {},
                "id": self.id, "recipe": recipe}


class Job:
    """Works out what is still to be known for `tasks` (Recipes): the backgrounds that weren't picked. The section's metadata is not written
    here but by the viewer, in its own thread: each finished task is put in `finished`. cancel stops it (the sections finished before
    stay). failed: [(task, error)]; a section that fails doesn't stop the others. done: how many of the `total` sections are."""

    def __init__(self, tasks):
        self.tasks = tasks
        self.cancel = threading.Event()
        self.finished = queue.Queue()
        self.failed = []
        self.done, self.total = 0, len(tasks)

    def where(self):
        """What is being done, in words."""
        k = min(self.done, self.total - 1)
        return self.tasks[k].entry.name + (f" (section {k + 1} of {self.total})" if self.total > 1 else "") + ": estimating the background"

    def run(self):
        for t in self.tasks:
            if self.cancel.is_set():
                return
            try:
                if t.background is None:
                    t.background = measure_background(t.xv, t.entry, t.adjust)
                self.finished.put(t)
            except Exception as e:
                self.failed.append((t, e))
            self.done += 1


class ConvertJob:
    """Checks, in a thread, that added channels written out as files (todo: [(entry, channel's number)]) are the same when worked out: each good
    one is put in `finished` as (entry, number, recipe), for the viewer to list so; no file is changed or deleted here. failed: [(entry,
    number, why not)]."""

    def __init__(self, xv, todo):
        self.xv, self.todo, self.tasks = xv, todo, []
        self.cancel, self.finished, self.failed = threading.Event(), queue.Queue(), []
        self.done, self.total = 0.0, len(todo)

    def where(self):
        k = min(int(self.done), self.total - 1)
        e, i = self.todo[k]
        return f"{e.name}: checking \"{e.channels[i].saved_name}\"" + (f" ({k + 1} of {self.total})" if self.total > 1 else "")

    def run(self):
        for k, (e, i) in enumerate(self.todo):
            def tell(part, k=k):
                self.done = k + min(part, 0.99)
            try:
                if self.cancel.is_set():
                    return
                r = recipe_of(self.xv, e, i)
                if r is None:
                    raise ValueError("it can't be told what it is made of (was a channel renamed since?)")
                far = written_differs(self.xv, e, i, r, progress=tell, cancelled=self.cancel.is_set)
                if far > MAX_DIFFERENCE:
                    raise ValueError(f"worked out, it differs from its files by up to {far}")
                self.finished.put((e, i, r))
            except Cancelled:
                return
            except Exception as err:
                self.failed.append((e, i, err))
            self.done = k + 1


def amount_at(pos):
    """The slider's place (0-1) as an amount: finer near 0, where bleed-through usually is."""
    return MAX_AMOUNT * pos * pos


def place_of(amount):
    return (min(max(amount, 0), MAX_AMOUNT) / MAX_AMOUNT) ** 0.5


def shrunk(a, f):
    """`a` averaged over f x f blocks (float32)."""
    if f <= 1:
        return np.asarray(a, np.float32)
    h, w = a.shape[0] // f, a.shape[1] // f
    return np.asarray(a[:h * f, :w * f], np.float32).reshape(h, f, w, f).mean(axis=(1, 3))


def grow_of(ch):
    """How the shift of a channel made here changes within each tile (see tile_match)."""
    return tuple(ch.derived.get("recipe", {}).get("grow", (0, 0)))


def scaling(across, down):
    """What the adjustment channel is scaled by, in words, e.g. "scaled by -0.045% across, -0.041% down" (smaller)."""
    return f"scaled by {100 * across:+.3f}% across, {100 * down:+.3f}% down"


def channel_at(home, i, entry):
    """The number, in section `entry`, of the channel that is number i in section `home`, by its name; None if it has none (or several,
    and not one at the same place)."""
    name = home.channels[i].name
    if i < len(entry.channels) and entry.channels[i].name == name:
        return i
    hits = [k for k, c in enumerate(entry.channels) if c.name == name]
    return hits[0] if len(hits) == 1 else None


class SubtractDialog:
    """The window: the base channel, the adjustment channel, how much of it to take away (slider, arrow keys, or typed), and a preview of
    the result. The preview is zoomed with the wheel and dragged about; zoomed in, its full-resolution pixels are read in the
    background. Moving the slider only computes the pixels on screen again, so it follows at once.
    entries: the sections that it may be added to (`entry` among them); those with both channels picked are offered. With "All", each gets
    the same amount and shift, but for those that have a channel of the new one's name: they are left as they are.
    on_accept(entries, base, adjust, amount, name, black, white, backgrounds, by_hand, edit, shifts, had, grows) is called on "Add channel", with the
    window closed (backgrounds: the adjustment channel's for each of the entries; None: to be estimated; by_hand: picked or typed;
    shifts, grows: the adjustment channel's in each, and how it changes within a tile (see tile_match); base, adjust, edit: the channels' numbers in each (edit: None for a section it is added to); had: how many had the name).
    edit: the number of an added channel to make anew, in its place: the window opens as that one was made."""

    def __init__(self, viewer, entry, entries, on_accept, edit=None):
        self.edit = edit
        made = None if edit is None else entry.channels[edit].derived
        self.v, self.xv = viewer, _viewer_module(viewer)
        self.jpx = entry.jpx                # (a stack that is written anew: all of its sections get the channel, or none)
        self.home, self.everyone, self.on_accept = entry, entries, on_accept       # (home: the section whose channels are listed)
        self.entries = [entry]              # those of `everyone` with both channels picked (see _find_entries)
        self.results = queue.Queue()
        self.img = self.source = self.detail = None
        self.token = 0                      # (counts views and sections: a read for an earlier one is dropped)
        self.scale = self.cx = self.cy = 0.0        # screen pixels per image pixel; the image point in the middle
        self.fit_scale = 1.0
        self.sampled_for = None             # (the shift and background that `sampled` was made with)
        self.sampled = None                 # the two channels' pixels under the view, as on screen
        self.photo = None
        self.jobs = {}                      # after() jobs, by what they are for
        self.name_typed = False
        self.closed = False
        self.scatter = None                 # the scatterplot's window, while it is open
        self.pointer = None                 # where the mouse is on the preview (canvas x, y), for the scatterplot
        self.set_background = None          # the adjustment channel's background, if picked or typed here (then for every section)
        self.found = {}                     # (id of a section, channel) -> its background as estimated
        # id of a section -> the adjustment channel is moved by this many of its pixels (x, y): each section's own, none at first (or as its
        # added channel was made, when that is made anew)
        self.shifts = {} if made is None else {id(e): tuple(e.channels[channel_at(entry, edit, e)].derived["shift"]) for e in entries}
        self.grows = {} if made is None else {id(e): grow_of(e.channels[channel_at(entry, edit, e)]) for e in entries}      # (likewise: see tile_match)
        self.common_grow = (0, 0)           # (goes with `common`)
        self.matched, self.matching = {}, None      # (section, channels) -> (shift, grow) as measured; the pair being measured
        self.common = None                  # the shift for all sections, while "All" is chosen (None: each one's own)
        self.nudged = False
        self.picking = False                # (the next click on the preview picks the background)
        self.show_after = None              # what was on show before that, to go back to (None: stay with what is)
        self.drag = None
        names = [f"{i + 1}: {c.name}" for i, c in enumerate(entry.channels)]
        self.names = names

        win = self.win = tk.Toplevel(viewer.root)
        win.title("Subtract one channel from another" if made is None else f"Edit channel \"{entry.channels[edit].name}\"")
        win.transient(viewer.root)
        body = ttk.Frame(win, padding=10)
        body.pack(fill=tk.BOTH, expand=True)
        bottom = ttk.Frame(body)            # (packed before the preview, so that a small window cuts the preview, not the buttons)
        bottom.pack(side=tk.BOTTOM, fill=tk.X)
        top = ttk.Frame(body)
        top.pack(side=tk.TOP, fill=tk.X, pady=(0, 6))
        self.canvas = tk.Canvas(body, width=820, height=490, highlightthickness=2, takefocus=1, background="black", cursor="fleur",
                                highlightbackground=self.xv.PAL["bg"], highlightcolor=self.xv.PAL["selected"])
        self.canvas.pack(fill=tk.BOTH, expand=True)

        on = [i for i, st in enumerate(viewer.ch_settings)] if viewer.img is not None and viewer.img.entry is entry else []
        shown = [i for i in on if viewer.ch_settings[i]["on"]]
        base = shown[-1] if shown else len(names) - 1
        adjust = next((i for i in reversed(shown) if i != base), 0 if base else 1)
        plain = [c.name for c in entry.channels]
        last = viewer.subtract_pair         # (the channels picked last time, by name: the same subtraction is often made in several sections)
        amount = 0.0
        if made is not None:
            last, amount = (made["base"], made["adjust"]), made["amount"]
            if base == edit or adjust == edit:
                base, adjust = [i for i in range(len(plain)) if i != edit][:2][::-1]
        if last is not None and all(n in plain for n in last):
            base, adjust = map(plain.index, last)
            if made is None:
                amount = viewer.subtract_amount
        if made is not None and all(type(c) is int for c in map(made.get("recipe", {}).get, ("base", "adjust"))):
            base, adjust = made["recipe"]["base"], made["recipe"]["adjust"]      # (a .czi's: known by number, whatever they are named now)
        choices = [n for i, n in enumerate(names) if i != edit]
        self.base, self.adjust = tk.StringVar(win, names[base]), tk.StringVar(win, names[adjust])
        ttk.Label(top, text="Base channel").pack(side=tk.LEFT)
        width = min(max(map(len, names)) + 2, 30)
        self.base_box = ttk.Combobox(top, textvariable=self.base, values=choices, state="readonly", width=width)
        self.base_box.pack(side=tk.LEFT, padx=(4, 12))
        ttk.Label(top, text="minus").pack(side=tk.LEFT)
        self.adjust_box = ttk.Combobox(top, textvariable=self.adjust, values=choices, state="readonly", width=width)
        self.adjust_box.pack(side=tk.LEFT, padx=(12, 0))
        for box in (self.base_box, self.adjust_box):
            box.bind("<<ComboboxSelected>>", lambda e: (self._remember_pair(), self._channels_picked()))
        self.section = tk.StringVar(win, "")
        if len(entries) > 1:                # (the same amount can be looked at on the other sections)
            titles = [f"{k + 1}: {e.name}" for k, e in enumerate(entries)]
            self.section_box = ttk.Combobox(top, textvariable=self.section, state="readonly",
                                            width=min(max(map(len, titles)) + 2, 36))
            self.section_box.pack(side=tk.RIGHT)
            self.section_box.bind("<<ComboboxSelected>>", lambda e: self._open(self.entries[self.section_box.current()]))
            ttk.Label(top, text="Preview on").pack(side=tk.RIGHT, padx=(12, 4))

        row = ttk.Frame(bottom)
        row.pack(fill=tk.X, pady=(8, 0))
        ttk.Label(row, text="Amount to remove").pack(side=tk.LEFT)
        self.amount = 0.0
        self.place = tk.DoubleVar(win, 0.0)
        self.slider = ttk.Scale(row, from_=0, to=1, variable=self.place, 
                                command=lambda v: (self.set_amount(amount_at(float(v)), False), self._remember_pair()))
        self.slider.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=8)
        for key, step in (("<Left>", -1), ("<Down>", -1), ("<Right>", 1), ("<Up>", 1), ("<Prior>", 10), ("<Next>", -10)):
            self.slider.bind(key, lambda e, s=step: self._nudge(s))
        self.slider.bind("<MouseWheel>", lambda e: self._nudge(1 if e.delta > 0 else -1))
        self.slider.bind("<Button-1>", lambda e: self.slider.focus_set(), add="+")
        self.typed = tk.StringVar(win, "0.0")
        box = self.amount_box = ttk.Entry(row, textvariable=self.typed, width=7, justify=tk.RIGHT)
        box.pack(side=tk.LEFT)
        ttk.Label(row, text="%").pack(side=tk.LEFT, padx=(2, 0))
        box.bind("<Return>", lambda e: (self._typed(), "break")[1])
        box.bind("<FocusOut>", lambda e: self._typed())
        self.xv.Tooltip(self.slider, "How much of the adjustment channel is taken away from the base channel. The arrow keys and the mouse "
                                     "wheel change it by 0.1%, Page Up and Page Down by 1%.")

        row = ttk.Frame(bottom)
        row.pack(fill=tk.X, pady=(6, 0))
        ttk.Label(row, text="Background of the adjustment channel").pack(side=tk.LEFT)
        self.back = tk.StringVar(win, "")
        box = self.back_box = ttk.Entry(row, textvariable=self.back, width=7, justify=tk.RIGHT)
        box.pack(side=tk.LEFT, padx=(6, 0))
        box.bind("<Return>", lambda e: (self._background_typed(), "break")[1])
        box.bind("<FocusOut>", lambda e: self._background_typed())
        self.pick_button = ttk.Button(row, text="Pick in preview", command=self._start_picking)
        self.pick_button.pack(side=tk.LEFT, padx=(6, 0))
        self.auto_button = ttk.Button(row, text="Automatic", command=lambda: self._use_background(None))
        self.auto_button.pack(side=tk.LEFT, padx=(4, 0))
        self.back_note = ttk.Label(row, text="", style="Muted.TLabel")
        self.back_note.pack(side=tk.LEFT, padx=(8, 0))
        tip = ("Only what the adjustment channel has above this level is taken away (and what it has below it is added back), so that "
               "the result isn't darkened everywhere. ")
        self.xv.Tooltip(box, tip + "0: all of it is taken away.")
        self.xv.Tooltip(self.pick_button, tip + "Then click on a patch of tissue without label: the median around that place is used.")
        self.xv.Tooltip(self.auto_button, tip + "Automatic: the most common brightness of the tissue, estimated for each section.")

        row = ttk.Frame(bottom)
        row.pack(fill=tk.X, pady=(6, 0))
        ttk.Label(row, text="Shift the adjustment channel").pack(side=tk.LEFT, padx=(0, 4))
        mac = sys.platform == "darwin"      # (there, Ctrl with an arrow key switches between desktops)
        tip = ("Moves the adjustment channel, if the two channels don't quite lie on each other. Or click on the preview and use the arrow "
               f"keys: they move it as far as is chosen here (\u00bc or 1 pixel of the image); with {'Option' if mac else 'Ctrl'}, always \u00bc "
               "pixel; with Shift, 10. Zoom in to see it.")
        self.step = tk.DoubleVar(win, FINE_SHIFT)
        for text, key, x, y in (("\u2190", "Left", -1, 0), ("\u2192", "Right", 1, 0), ("\u2191", "Up", 0, -1), ("\u2193", "Down", 0, 1)):
            b = ttk.Button(row, text=text, width=3, takefocus=0, 
                           command=lambda x=x, y=y: self.move_adjust(x * self.step.get(), y * self.step.get()))
            b.pack(side=tk.LEFT, padx=(2, 0))
            self.xv.Tooltip(b, tip)
            self.canvas.bind(f"<{key}>", lambda e, x=x, y=y: self.move_adjust(x * self.step.get(), y * self.step.get()))
            self.canvas.bind(f"<Shift-{key}>", lambda e, x=x, y=y: self.move_adjust(10 * x, 10 * y))
            self.canvas.bind(f"<{'Option' if mac else 'Control'}-{key}>", lambda e, x=x, y=y: self.move_adjust(x * FINE_SHIFT, y * FINE_SHIFT))
        for value, text in ((FINE_SHIFT, "\u00bc px"), (1.0, "1 px")):
            b = ttk.Radiobutton(row, text=text, value=value, variable=self.step, takefocus=0)
            b.pack(side=tk.LEFT, padx=(6, 0))
            self.xv.Tooltip(b, "How far the arrow buttons and keys move it. " + tip)
        self.unshift_button = ttk.Button(row, text="Reset", width=6, takefocus=0, command=lambda: self.set_shift((0, 0), (0, 0)))
        self.unshift_button.pack(side=tk.LEFT, padx=(6, 0))
        self.match_button = ttk.Button(row, text="Match automatically", takefocus=0, command=self.match)
        if entry.czi:                       # (the only kind that says where the camera's tiles are)
            self.match_button.pack(side=tk.LEFT, padx=(6, 0))
            self.xv.Tooltip(self.match_button, "Measures how the two channels lie on each other in this section, and moves the adjustment channel to "
                                               "fit. The lens magnifies each color a little differently, so the shift that is needed changes across "
                                               "each of the camera's tiles, and jumps where two tiles meet: this follows it. The arrows then still "
                                               "move all of it.")
            row = ttk.Frame(bottom)         # (a match has more to say than fits beside the buttons)
            row.pack(fill=tk.X, pady=(2, 0))
        self.shift_note = ttk.Label(row, text="", style="Muted.TLabel")
        self.shift_note.pack(side=tk.LEFT, padx=(8, 0))

        row = ttk.Frame(bottom)
        row.pack(fill=tk.X, pady=(6, 0))
        ttk.Label(row, text="Show").pack(side=tk.LEFT)
        self.show = tk.StringVar(win, "result")
        for value, text in (("result", "Result"), ("base", "Base channel (before)"), ("adjust", "Adjustment channel")):
            ttk.Radiobutton(row, text=text, value=value, variable=self.show, command=self._show_picked).pack(side=tk.LEFT, padx=(8, 0))
        ttk.Button(row, text="Fit", width=5, command=self.fit).pack(side=tk.RIGHT)
        b = ttk.Button(row, text="Scatterplot...", command=self.open_scatter)
        b.pack(side=tk.RIGHT, padx=(0, 6))
        self.xv.Tooltip(b, "Plots the base channel's pixels against the adjustment channel's, for the part in view, with the line that the amount "
                           "stands for: shows whether one amount fits both dim and bright pixels.")
        self.note = ttk.Label(row, text="", style="Muted.TLabel")
        self.note.pack(side=tk.RIGHT, padx=(0, 10))

        row = ttk.Frame(bottom)
        row.pack(fill=tk.X, pady=(4, 0))
        ttk.Label(row, text="Contrast").pack(side=tk.LEFT)
        self.contrast_row = row
        self.contrast = None
        self.levels = {}                    # channel -> [black, white] as set here

        row = ttk.Frame(bottom)
        row.pack(fill=tk.X, pady=(6, 0))
        ttk.Label(row, text="Name of the new channel").pack(side=tk.LEFT)
        self.name = tk.StringVar(win, "")
        name_box = ttk.Entry(row, textvariable=self.name, width=34)
        name_box.pack(side=tk.LEFT, padx=(6, 0))
        name_box.bind("<Key>", lambda e: setattr(self, "name_typed", True))
        self.everywhere = tk.BooleanVar(win, False)
        if len(entries) > 1:
            self.all_button = ttk.Radiobutton(row, value=True, variable=self.everywhere, command=self._everywhere_changed)
            if not self.jpx:
                self.all_button.pack(side=tk.RIGHT)
            self.xv.Tooltip(self.all_button, "The same channels, amount and shift for every section of the project that has both channels. A "
                                             "section already has a channel with the new one's name, you are asked whether to replace it.")
            if self.jpx:
                ttk.Label(row, text=f"For all {len(entries)} sections of the stack").pack(side=tk.RIGHT)
            else:
                ttk.Radiobutton(row, text="This section", value=False, variable=self.everywhere, command=self._everywhere_changed).pack(
                    side=tk.RIGHT, padx=(0, 8))
                ttk.Label(row, text="Add it to" if edit is None else "Replace it in").pack(side=tk.RIGHT, padx=(0, 6))

        row = ttk.Frame(bottom)
        row.pack(fill=tk.X, pady=(10, 0))
        self.accept_button = ttk.Button(row, text="Next..." if self.jpx else "Add channel" if edit is None else "Replace channel", command=self.accept)
        ttk.Button(row, text="Cancel", command=self.close).pack(side=tk.RIGHT)
        self.accept_button.pack(side=tk.RIGHT, padx=(0, 6))
        self.size_note = ttk.Label(row, text="", style="Muted.TLabel", wraplength=560, justify=tk.LEFT)
        self.size_note.pack(side=tk.LEFT)

        c = self.canvas
        c.bind("<Configure>", lambda e: self._resized())
        c.bind("<MouseWheel>", lambda e: self.zoom(1.25 ** self.xv.wheel_notches(e.delta), e.x, e.y))
        c.bind("<Button-4>", lambda e: self.zoom(1.25, e.x, e.y))
        c.bind("<Button-5>", lambda e: self.zoom(1 / 1.25, e.x, e.y))
        c.bind("<ButtonPress-1>", self._press)
        c.bind("<B1-Motion>", self._pan)
        c.bind("<Double-Button-1>", lambda e: self.fit())
        c.bind("<Motion>", lambda e: self._pointed((e.x, e.y)))
        c.bind("<Leave>", lambda e: self._pointed(None))
        win.bind("<Escape>", lambda e: self._stop_picking() if self.picking else self.close())
        win.protocol("WM_DELETE_WINDOW", self.close)
        win.minsize(640, 460)
        win.geometry(f"+{viewer.root.winfo_rootx() + 80}+{viewer.root.winfo_rooty() + 40}")
        viewer._keep_on_screen(win)
        if made is not None:
            self.name.set(entry.channels[edit].name)
            self.name_typed = True
            if made.get("by_hand"):
                self.set_background = made["background"]
        self._channels_picked(read=False)
        self.set_amount(amount)
        self._open(entry)
        if self.jpx and len(entries) > 1:
            self.everywhere.set(True)
            self._everywhere_changed()
        self.name.trace_add("write", lambda *a: self._later("name", 150, self._size_note))
        self.slider.focus_set()
        hold_input(win)
        self._poll()

    # --- what is picked

    def pair(self):
        """The two channels' numbers in the section on show."""
        return tuple(self._at(i) for i in self._picked())

    def _picked(self):
        """The two channels' numbers in the section whose channels are listed."""
        return self.names.index(self.base.get()), self.names.index(self.adjust.get())

    def _at(self, i, entry=None):
        if self.jpx:                        # (the same channels in every section, whatever they were renamed to here)
            return i
        return channel_at(self.home, i, entry or (self.img.entry if self.img is not None else self.home))

    def _find_entries(self):
        """The sections with both channels picked, for the lists and the choice of "All"."""
        self.entries = [e for e in self.everyone if e is self.home or None not in [self._at(i, e) for i in self._picked()]]
        if len(self.everyone) == 1:
            return
        self.section_box.configure(values=[f"{k + 1}: {e.name}" for k, e in enumerate(self.entries)])
        shown = self.img.entry if self.img is not None else self.home
        self.section_box.current(next((k for k, e in enumerate(self.entries) if e is shown), self.entries.index(self.home)))
        n = len(self.entries)
        self.all_button.configure(text=f"All {n} sections with these channels" if n > 1 else "No other section has these channels",
                                  state=tk.NORMAL if n > 1 else tk.DISABLED)
        if n == 1 and self.everywhere.get():
            self.everywhere.set(False)
            self._everywhere_changed()

    def _has_name(self, entry):
        """The section has another channel with the name typed for the new one."""
        name, edit = self.name.get().strip().lower(), None if self.edit is None else self._at(self.edit, entry)
        return any(c.name.lower() == name for i, c in enumerate(entry.channels) if i != edit)

    def _replaceable(self, entry):
        """The number of the channel in `entry` that has the name typed for the new one, if the new one can take its place: it was made here, and
        the new one isn't to be made from it. Else None."""
        name = self.name.get().strip().lower()
        hits = [i for i, c in enumerate(entry.channels) if c.name.lower() == name]
        if self.jpx or self.edit is not None or len(hits) != 1 or entry.channels[hits[0]].derived is None:
            return None
        return None if hits[0] in [self._at(i, entry) for i in self._picked()] else hits[0]

    def _ask_replace(self, name, entries):
        """Sections of the ones chosen have a channel made here with the new one's name: replace it there? The sections to go on with, and for
        each the number of the channel to replace (None: one is added); None: cancelled. entries: those without such a channel."""
        chosen = self.entries if self.everywhere.get() else [self.img.entry]
        old = {id(e): self._replaceable(e) for e in chosen if self._has_name(e)}
        there = [e for e in chosen if old.get(id(e)) is not None]
        if not there:
            return entries, None
        stuck, others = len(old) - len(there), len(chosen) - len(old)
        kinds = {}
        for e in there:
            d = e.channels[old[id(e)]].derived
            kind = f"{d['base']} minus {100 * d['amount']:g}% of {d['adjust']}"
            kinds[kind] = kinds.get(kind, 0) + 1
        n = len(there)
        if len(chosen) > 1:
            text = f"{n} of the {len(chosen)} sections already ha{'s' if n == 1 else 've'} a channel named \"{name}\", made here:\n\n"
        else:
            text = f"This section already has a channel named \"{name}\", made here:\n\n"
        lines = [f"\u2022 {kind}" + (f" ({k} section{'s' * (k != 1)})" if len(chosen) > 1 else "") for kind, k in kinds.items()]
        text += "\n".join(lines[:8] + ["..."] * (len(lines) > 8)) + (
            "\n\nReplace it with the new one? The old version can't be brought back." if n == 1 else
            "\n\nReplace them with the new one? The old versions can't be brought back.")
        if stuck:
            text += (f"\n\n{stuck} other section{'s have' if stuck != 1 else ' has'} a channel with this name that can't be replaced, and will be "
                     "skipped.")
        choices = [("Replace" if n == 1 else f"Replace all {n}", "replace")]
        if others:
            choices.append((f"Only add to the other {others}" if others > 1 else "Only add to the other one", "skip"))
        answer = self.xv.ask_choice(self.win, "Subtract channels", text, choices + [("Cancel", None)])
        if answer is None:
            return None
        if answer == "skip":
            return entries, None
        go = [e for e in chosen if id(e) not in old or old[id(e)] is not None]
        return go, [old.get(id(e)) for e in go]

    def _targets(self):
        """The sections that the channel would be added to."""
        if self.jpx:
            return [] if any(map(self._has_name, self.entries)) else self.entries
        return [e for e in self.entries if not self._has_name(e)] if self.everywhere.get() else [self.img.entry]

    def _everywhere_changed(self):
        """"This section" or "All": for all, the shift is the one on show (but added channels made anew keep each its own, until it is
        changed here); back to one, that one keeps it."""
        if self.everywhere.get():
            self.common_grow, self.common = self.grow, self.shift if self.edit is None or self.nudged else None
        elif self.common is not None:
            self.shifts[id(self.img.entry)], self.grows[id(self.img.entry)], self.common = self.common, self.common_grow, None
        self._show_shift()
        self._size_note()

    def _remember_pair(self):
        """The channels picked, and the amount, for the next time this window is opened (until the viewer is closed)."""
        self.v.subtract_amount = self.amount
        self.v.subtract_pair = tuple(self.home.channels[i].name for i in self._picked())

    def _channels_picked(self, read=True):
        b, a = self._picked()
        ch = self.home.channels
        self._find_entries()
        if not self.name_typed:
            self.name.set(f"{ch[b].name} minus {ch[a].name}")
        self.base_box.selection_clear()
        self.adjust_box.selection_clear()
        if read:
            if (b, a) != self.grow_for:     # (nor how two others lie on each other)
                self.grows.clear()
                self.common_grow = (0, 0)
            self.grow_for = (b, a)
            if a != self.back_of:           # (another channel's background says nothing of this one's)
                self.set_background = None
            self.back_of = a
            if not any(e is self.img.entry for e in self.entries):      # (the section on show hasn't both)
                self._open(self.home)
                return
            self._size_note()
            self._show_shift()
            self._make_contrast()
            self._read_overview()
        else:
            self.back_of, self.grow_for = a, (b, a)

    def _shown_channel(self):
        b, a = self.pair()
        return a if self.show.get() == "adjust" else b

    def _contrast_from(self, c):
        """The channel whose contrast channel c is shown with at first: its own; the result's (the base's here), when it is an added
        channel being made anew: that one's."""
        return self.img.entry.channels[c if self.edit is None or c != self.pair()[0] else self._at(self.edit)]

    def _levels_of(self, c):
        if c not in self.levels:
            ch = self._contrast_from(c)
            self.levels[c] = [ch.black, ch.white]
        return self.levels[c]

    def _make_contrast(self):
        """The contrast slider for the channel on show (the result has the base channel's)."""
        c = self._shown_channel()
        ch = self.img.entry.channels[c]
        if self.contrast is not None:
            self.contrast.destroy()

        def changed(lo, hi):
            self.levels[c] = [lo, hi]
            self._draw_soon()
        self.contrast = self.xv.RangeSlider(self.contrast_row, ch.max_value, *self._levels_of(c),
                                            "#%02x%02x%02x" % tuple(int(200 * k + 30) for k in ch.color), command=changed)
        self.contrast.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(8, 0))

    def _show_picked(self):
        self.show_after = None              # (picked while the background is being picked: it stays)
        self._look_changed()

    def _look_changed(self):
        self._make_contrast()
        self._draw_soon()

    def set_amount(self, amount, move=True):
        """amount: a fraction (0.1: 10%). move False: it comes from the slider, which gives it to 0.1%; typed, it is kept to 0.01%."""
        self.amount = round(min(max(amount, 0.0), MAX_TYPED), 4 if move else 3)
        if move:
            self.place.set(place_of(self.amount))
        text = f"{100 * self.amount:.2f}"
        self.typed.set(text[:-1] if text.endswith("0") else text)
        self._draw_soon()

    def _nudge(self, steps):
        self.set_amount(round(self.amount / STEP_AMOUNT + steps) * STEP_AMOUNT)
        self._remember_pair()
        return "break"

    def _typed(self):
        try:
            value = float(self.typed.get().replace("%", "").replace(",", ".")) / 100
            if not np.isfinite(value):
                raise ValueError
            changed = abs(value - self.amount) > 1e-9
        except ValueError:
            value, changed = self.amount, False
        self.set_amount(value)              # (also when it is as before: the box then shows it, whatever was typed)
        if changed:
            self._remember_pair()

    def _turn(self, dx, dy):
        """A direction on the canvas as one in the image (see _axes)."""
        if self.mirrored:
            dx = -dx
        return [(dx, dy), (dy, -dx), (-dx, -dy), (-dy, dx)][self.quarter]

    def move_adjust(self, x, y):
        """Move the adjustment channel by x pixels of the image to the right and y down, as seen on the screen."""
        dx, dy = self._turn(x, y)
        self.set_shift((self.shift[0] + dx, self.shift[1] + dy))
        return "break"

    @property
    def shift(self):
        """The shift of the section on show."""
        if self.common is not None:
            return self.common
        return self.shifts.get(id(self.img.entry), (0, 0))

    @property
    def grow(self):
        """How the shift changes within each of the camera's tiles, in the section on show (see tile_match)."""
        if self.common is not None:
            return self.common_grow
        return self.grows.get(id(self.img.entry), (0, 0))

    def set_shift(self, shift, grow=None):
        """shift: (x, y) in the image's pixels. grow: None: as it is."""
        shift = tuple(round(min(max(s, -MAX_SHIFT), MAX_SHIFT), 2) for s in shift)
        grow = self.grow if grow is None else grow
        self.nudged = True
        if self.everywhere.get():
            self.common, self.common_grow = shift, grow
        else:
            self.shifts[id(self.img.entry)], self.grows[id(self.img.entry)] = shift, grow
        self._show_shift()
        self._view_changed()

    def match(self):
        """Measure how the two channels lie on each other (see tile_match), in the background, and move the adjustment channel so."""
        entry, (b, a) = self.img.entry, self.pair()
        key = (id(entry), b, a)
        if self.matching is not None:
            return
        if key in self.matched:
            self.set_shift(*self.matched[key])
            return
        why = "pick two different channels" if a == b else files_why_not(entry, (b, a), self.xv.is_online_only)
        if why is not None:
            self.xv.messagebox.showinfo("Match automatically", f"The channels can't be matched: {why}.", parent=self.win)
            return
        self.matching = key
        self.match_button.configure(state=tk.DISABLED, text="Measuring...")
        results, z = self.results, self.z

        def work():
            try:
                got = tile_match.measure(*entry.vsi, b, a, z, stop=lambda: self.closed)
            except Exception as e:
                got = e
            results.put(("match", None, (key, got)))
        threading.Thread(target=work, daemon=True).start()

    def _have_match(self, key, got):
        self.matching = None
        self.match_button.configure(state=tk.NORMAL, text="Match automatically")
        here = key == (id(self.img.entry), *self.pair())
        if isinstance(got, Exception):
            if here:
                self.xv.messagebox.showinfo("Match automatically", f"The channels can't be matched in this section: {got}.\n\nThe shift is left as it "
                                            "was. Try another section (\"Preview on\"), or use the arrows.", parent=self.win)
            return
        self.matched[key] = got
        if here:                            # (else: another section or channel was picked meanwhile)
            self.set_shift(*got)

    def _show_shift(self):
        """The shift, e.g. "-0.75px (left), +0.5px (down)", as seen on the screen (a turned or mirrored section's x and y are other ways than the image's)."""
        right, down = (sum(s * t for s, t in zip(self.shift, self._turn(*d))) for d in ((1, 0), (0, 1)))
        words = ([f"{right:+g}px ({'right' if right > 0 else 'left'})"] if right else []) + (
            [f"{down:+g}px ({'down' if down > 0 else 'up'})"] if down else [])
        if self.everywhere.get():
            only = " (all sections)" if self.common is not None else " (each section keeps its own)"
        else:
            only = " (this section only)" if len(self.entries) > 1 else ""
        if any(self.grow):
            across, along = self.grow if self.quarter % 2 == 0 else self.grow[::-1]
            words = [(", ".join(words) or "Not shifted") + f" at each tile's center; {scaling(across, along)}"]
        self.shift_note.configure(text=", ".join(words) + only if words else
                                  "Not shifted" + (only if self.everywhere.get() and self.common is None else
                                                   " (arrow keys: click on the preview first)"))
        self.unshift_button.configure(state=tk.NORMAL if words else tk.DISABLED)

    @property
    def background(self):
        """The background in use for the section on show (0 until its pixels are in, to estimate it from)."""
        if self.set_background is not None:
            return self.set_background
        return self.found.get((id(self.img.entry), self.pair()[1]), 0.0)

    def _use_background(self, value):
        """value: for every section; None: each one's own, estimated."""
        self._stop_picking()
        if value is not None:
            value = float(round(min(max(value, 0), self.img.entry.channels[self.pair()[1]].max_value)))
        self.set_background = value
        self._show_background()
        self._draw_soon()

    def _show_background(self):
        estimated = (id(self.img.entry), self.pair()[1]) in self.found
        self.back.set(f"{self.background:.0f}" if estimated or self.set_background is not None else "")
        self.back_note.configure(text=("Click on tissue without label (Esc: don't)" if self.picking else
                                       "Set by you" + (", for every section" if len(self.entries) > 1 else "")
                                       if self.set_background is not None else
                                       "Estimated" + (", for each section its own" if len(self.entries) > 1 else "") if estimated else ""))
        self.auto_button.configure(state=tk.DISABLED if self.set_background is None else tk.NORMAL)

    def _background_typed(self):
        text = self.back.get().strip().replace(",", ".")
        if text == f"{self.background:.0f}":
            return
        try:
            value = float(text)
            if not np.isfinite(value):
                raise ValueError
        except ValueError:
            if not text:                    # (emptied: automatic again)
                self.set_background = None
            self._show_background()
            self._draw_soon()
            return
        self._use_background(value)

    def _start_picking(self):
        """The next click on the preview picks the background; until then (or Esc) it shows the adjustment channel."""
        if self.picking:
            return
        self.picking = True
        self.show_after = self.show.get()
        self.show.set("adjust")
        self.canvas.configure(cursor="crosshair")
        self._show_background()
        self._look_changed()

    def _stop_picking(self):
        if self.picking:
            self.picking = False
            if self.show_after is not None:
                self.show.set(self.show_after)
            self.canvas.configure(cursor="fleur")
            self._show_background()
            self._look_changed()

    def _pick(self, x, y, r=10):
        """The background from around canvas point (x, y): the median of the adjustment channel's pixels within r of it on screen."""
        if self.source is None:
            return
        self.result()                       # (the pixels in view, sampled if they aren't)
        a = self.sampled[1][max(y - r, 0):y + r + 1, max(x - r, 0):x + r + 1]
        a = a[a > 0]
        if a.size == 0:
            self.back_note.configure(text="There is no image there: click on tissue without label")
            return
        self._use_background(float(np.median(a)))

    def _size_note(self):
        if self.jpx:
            self.size_note.configure(text="Makes a new .jpx, next: this one is not changed. The contrast here is only for looking: a .jpx has no "
                                          "place for it.")
            return
        targets = self._targets()
        n = len(targets)
        had = len(self.entries) - n if self.everywhere.get() else 0
        ask = had and any(self._has_name(e) and self._replaceable(e) is not None for e in self.entries)
        skips = (f"{had} of the {len(self.entries)} sections already ha{'s' if had == 1 else 've'} a channel with this name"
                 + (": you will be asked whether to replace it. " if ask else " and will be skipped. ")) if had else ""
        if self.home.czi:
            text = ("The .czi is not changed: these settings are kept in a small file beside it, and the channel is worked out from them "
                    "whenever it is shown. It is for this viewer only: ZEN and other programs don't show it.")
        else:
            text = (f"No new images are written: the channel is worked out from the original ones whenever it is shown, and they are not changed. "
                    f"The new channel{' is' if n == 1 else 's are'} for this viewer: LAS X doesn't show {'it' if n == 1 else 'them'}."
                    + (" The old version's files, if it has any, are deleted." if self.edit is not None else ""))
        self.size_note.configure(text=skips + text if n else skips)

    # --- the section on show, and its pixels

    def _open(self, entry):
        """Show section `entry` (at the start: where the viewer is; another one: all of it)."""
        v = self.v
        first = self.img is None
        if self.img is not None:
            self.img.close()
        self.source = self.detail = self.sampled = None
        self.token += 1
        self.img = self.xv.OpenImage(entry)
        flipped, q = v._orientation(entry)
        self.quarter, self.mirrored = (-q) % 4 if flipped else q, bool(v.flip_x.get()) ^ flipped       # (as XlefViewer._quarter, _flipped)
        here = v.img is not None and v.img.entry is entry
        plane = (v.z if v.z < entry.nz else min(v.z_max_plane, entry.nz - 1)) if here else entry.nz // 2
        self.z = min(plane, entry.nz - 1)
        self.levels.clear()
        self.scale = 0
        self.cx, self.cy = entry.width / 2, entry.height / 2
        if first and here and v.scale > v.fit_scale * 1.01:
            self.cx, self.cy, self.scale = v.cx, v.cy, v.scale
        if hasattr(self, "section_box"):
            self.section_box.selection_clear()
        self._make_contrast()
        self._size_note()
        self._show_shift()
        self._clamp()
        self._read_overview()

    def _read_overview(self):
        """The whole section's two channels, small: from the viewer's memory if they are there, else read in the background."""
        self.source = self.detail = self.sampled = None
        self.token += 1
        token, img, z, pair = self.token, self.img, self.z, self.pair()
        got = [None, None]
        for other in [self.v.img, self.v.kept_images.get(img.entry)]:
            if other is not None and other.entry is img.entry:
                with other.step_lock:
                    got = [other.overviews.get((z, c)) for c in pair]
                    step = other.ov_step
                if all(a is not None for a in got):
                    self._have_overview(got, step)
                    return
        self._show_background()
        self._draw_soon()

        def work():
            try:
                stale = lambda: token != self.token         # noqa: E731
                arrays = [img.overview(z, c, stale=stale) for c in pair]
                if any(a is None for a in arrays):
                    raise ValueError("a file is missing")
                self.results.put(("overview", token, (arrays, img.overview_step())))
            except self.xv.StaleRead:
                pass
            except Exception as e:
                self.results.put(("error", token, str(e)))
        threading.Thread(target=work, daemon=True).start()

    def _have_overview(self, arrays, step):
        self.source = {"step": step, "arrays": arrays, "small": {}}
        key = (id(self.img.entry), self.pair()[1])
        if key not in self.found:
            self.found[key] = find_background(arrays[1])
        self._show_background()
        self._view_changed()

    # --- the view. The section is shown turned and mirrored as in the viewer: the view's own frame is the section's as it is shown.

    def size(self):
        return max(self.canvas.winfo_width(), 1), max(self.canvas.winfo_height(), 1)

    def _clamp(self):
        w, h = self.size()
        e = self.img.entry
        tall = self.quarter % 2
        iw, ih = (e.height, e.width) if tall else (e.width, e.height)
        self.fit_scale = min(w / iw, h / ih)
        self.scale = min(max(self.scale, MIN_ZOOM_OUT * self.fit_scale if self.scale else self.fit_scale), MAX_ZOOM)
        self.cx = min(max(self.cx, 0), e.width)
        self.cy = min(max(self.cy, 0), e.height)

    def _axes(self, x, y):
        """Canvas x and y (numbers or arrays) as (image x, image y), where each depends on only one of them: when the section is turned a
        quarter, image x comes from y."""
        w, h = self.size()
        ix, iy = self._turn((x - w / 2) / self.scale, (y - h / 2) / self.scale)
        return self.cx + ix, self.cy + iy

    def fit(self):
        self.scale = 0
        self.cx, self.cy = self.img.entry.width / 2, self.img.entry.height / 2
        self._view_changed()

    def zoom(self, factor, x=None, y=None):
        w, h = self.size()
        x, y = w / 2 if x is None else x, h / 2 if y is None else y
        ix, iy = self._axes(x, y)
        self.scale *= factor
        self._clamp()
        jx, jy = self._axes(x, y)
        self.cx, self.cy = self.cx + ix - jx, self.cy + iy - jy
        self._view_changed()

    def _press(self, event):
        self.drag = None
        self.canvas.focus_set()             # (the arrow keys then move the adjustment channel)
        if self.picking:
            self._pick(event.x, event.y)
        else:
            self.drag = (event.x, event.y, self.cx, self.cy)

    def _pan(self, event):
        if self.drag is None:               # (the click picked the background)
            return
        x0, y0, cx, cy = self.drag
        self.cx, self.cy = cx, cy
        a, b = self._axes(x0, y0), self._axes(event.x, event.y)
        self.cx, self.cy = cx + a[0] - b[0], cy + a[1] - b[1]
        self._view_changed()

    def _resized(self):
        if self.scale <= self.fit_scale * (1 + 1e-6):       # (all of it was in view: it still is)
            self.scale = 0
        self._view_changed()

    def _view_changed(self):
        if self.img is None or self.closed:
            return
        self._clamp()
        self.sampled = None
        self._draw_soon()
        self._later("detail", SETTLE_MS, self._read_detail)

    def _later(self, what, ms, call):
        """Run `call` in ms, once however often it is asked for before (then `ms` from the last time, but for the drawing: from the first,
        so that it keeps up with a slider being dragged)."""
        if what in self.jobs:
            if what == "draw":
                return
            self.win.after_cancel(self.jobs[what])

        def run():
            self.jobs.pop(what, None)
            if not self.closed:
                call()
        self.jobs[what] = self.win.after(ms, run)

    def _view_rect(self, margin=0.0):
        """The image's part in view, as whole pixels (x0, y0, x1, y1), with a margin (a fraction of the view) on each side,
        and what the adjustment channel's shift brings into view."""
        w, h = self.size()
        e = self.img.entry
        (xa, ya), (xb, yb) = self._axes(0, 0), self._axes(w, h)
        x0, x1, y0, y1 = min(xa, xb), max(xa, xb), min(ya, yb), max(ya, yb)
        mx, my = (margin * n + abs(s) + (3 if s % 1 else 0) for n, s in zip((x1 - x0, y1 - y0), self.shift))    # (3: see lanczos)
        return (max(int(np.floor(x0 - mx)), 0), max(int(np.floor(y0 - my)), 0),
                min(int(np.ceil(x1 + mx)), e.width), min(int(np.ceil(y1 + my)), e.height))

    def _covers(self, d):
        if d is None:
            return False
        x0, y0, x1, y1 = self._view_rect()
        rx0, ry0, rx1, ry1 = d["rect"]
        return rx0 <= x0 and ry0 <= y0 and rx1 >= x1 and ry1 >= y1

    def _read_detail(self):
        """Read the sharp pixels of the part in view, if the section's small copy isn't sharp enough for this zoom."""
        if self.source is None:
            return
        step = 1
        while 2 * step <= 1 / self.scale:
            step *= 2
        x0, y0, x1, y1 = self._view_rect()
        if step >= self.source["step"] or x1 <= x0 or y1 <= y0 or (self._covers(self.detail) and self.detail["step"] <= step):
            if self.sampled is not None:
                self.note.configure(text="")
            return
        self.token += 1
        token, img, z, pair = self.token, self.img, self.z, self.pair()
        x0, y0, x1, y1 = self._view_rect(MARGIN)
        x0, y0 = x0 // step * step, y0 // step * step
        rows, cols = -(-(y1 - y0) // step), -(-(x1 - x0) // step)
        why = files_why_not(img.entry, pair, self.xv.is_online_only)
        if why is not None:
            self.note.configure(text=f"Full resolution not shown: {why}")
            return
        self.note.configure(text="Reading full resolution...")

        def read(c):
            reader = img.row_reader(z, c)
            if reader is None:              # (a compressed file: the plane is decoded whole, once)
                p = img.plane(z, c, stale=lambda: token != self.token)
                return np.array(p[y0:y1:step, x0:x1:step])
            try:
                futures = [self.xv._READ_POOL.submit(reader.row, y0 + k * step, x0, cols, step) for k in range(rows)]
                return np.stack([f.result() for f in futures])
            finally:
                reader.close()

        def work():
            try:
                arrays = [read(c) for c in pair]
                self.results.put(("detail", token, {"step": step, "rect": (x0, y0, x1, y1), "arrays": arrays, "small": {}}))
            except self.xv.StaleRead:
                pass
            except Exception as e:
                self.results.put(("error", token, str(e)))
        threading.Thread(target=work, daemon=True).start()

    def _poll(self):
        if self.closed:
            return
        try:
            while True:
                kind, token, data = self.results.get_nowait()
                if kind == "match":
                    self._have_match(*data)
                    continue
                if kind == "scatter":
                    if self.scatter is not None:
                        self.scatter.arrived(token, *data)
                    continue
                if token != self.token:
                    continue
                if kind == "overview":
                    self._have_overview(*data)
                elif kind == "detail":
                    self.detail, self.sampled = data, None
                    self._draw_soon()
                else:
                    self.note.configure(text=f"Can't read it: {data}")
        except queue.Empty:
            pass
        self.jobs["poll"] = self.win.after(30, self._poll)

    # --- the scatterplot (see channel_scatter)

    def open_scatter(self):
        if self.scatter is None:
            self.scatter = channel_scatter.ScatterWindow(self)
        else:
            self.scatter.win.lift()

    def _pointed(self, at):
        self.pointer = at
        if self.scatter is not None:
            self.scatter.show_pointer()

    def under_pointer(self):
        """The pixel under the mouse on the preview, as shown there: (adjustment channel's value, shifted as in the new channel; base channel's; how many
        of the image's pixels, across, it is the average of). None if the mouse isn't on the section, or it is still being read."""
        if self.pointer is None or self.source is None or self.sampled is None:
            return None
        x, y = self.pointer
        base, adjust = self.sampled
        if not (0 <= y < base.shape[0] and 0 <= x < base.shape[1]) or not (base[y, x] or adjust[y, x]):
            return None
        step = self.detail["step"] if self._covers(self.detail) else self.source["step"]
        return float(adjust[y, x]), float(base[y, x]), max(step, int(round(1 / self.scale)), 1)

    def view_part(self):
        """The image's part in view, as whole pixels (x0, y0, x1, y1)."""
        w, h = self.size()
        e = self.img.entry
        xs, ys = zip(self._axes(0, 0), self._axes(w, h))
        return (max(int(np.floor(min(xs))), 0), max(int(np.floor(min(ys))), 0), min(int(np.ceil(max(xs))), e.width), min(int(np.ceil(max(ys))), e.height))

    def files_why_not(self, pair):
        return files_why_not(self.img.entry, pair, self.xv.is_online_only)

    def moved_part(self, base, adjust, corner, box):
        """The part box = (first row, end, first column, end) of `adjust`, full-resolution pixels whose first is the image's `corner` (x, y), shifted as
        in the new channel (float32)."""
        r0, r1, c0, c1 = box
        if any(self.grow):
            tiles = self.xv.czi_reader.tiles(*self.img.entry.vsi, self.pair()[1], self.z)
            return move_in_tiles(adjust, base, self.background, self.shift, self.grow, tiles, corner, 1, box)
        if not any(self.shift):
            return adjust[r0:r1, c0:c1]
        return shifted_rows(adjust, base, r0, r1 - r0, self.shift, self.background)[:, c0:c1]

    # --- drawing

    def _draw_soon(self):
        self._later("draw", 1, self.draw)

    def _sample(self, d):
        """The two channels under each canvas pixel, from `d` (the small copy, or the sharp part), averaged where several of its pixels fall
        in one; 0 outside the image. The adjustment channel shifted (see set_shift)."""
        w, h = self.size()
        e = self.img.entry
        f = 1
        while 2 * f <= min(1 / (self.scale * d["step"]), *d["arrays"][0].shape):
            f *= 2
        if f not in d["small"]:
            d["small"][f] = [shrunk(a, f) for a in d["arrays"]]
        arrays = d["small"][f]
        x0, y0 = d.get("rect", (0, 0))[:2]
        s = d["step"] * f
        ix, iy = self._axes(np.arange(w) + 0.5, np.arange(h) + 0.5)      # (one of them along x, the other along y: see _axes)
        rows, cols = arrays[0].shape
        out, moves = [], [(0, 0), self.shift]
        exact = s == 1 and any((*self.shift, *self.grow))        # (else, what changes within a tile is less than half a pixel here: left out)
        if exact:                           # (the image's own pixels: shifted just as they will be in the new channel)
            arrays, moves = [arrays[0], self._shifted(d)], [(0, 0), (0, 0)]
        for a, (dx, dy) in zip(arrays, moves):
            jx, jy = ix - dx, iy - dy
            offx, offy = (jx < 0) | (jx >= e.width), (jy < 0) | (jy >= e.height)
            ci = np.clip(((jx - x0) // s).astype(np.intp), 0, cols - 1)
            ri = np.clip(((jy - y0) // s).astype(np.intp), 0, rows - 1)
            p = a.take(ri, axis=0).take(ci, axis=1)
            p[offy] = 0
            p[:, offx] = 0
            out.append(np.ascontiguousarray(p.T) if self.quarter % 2 else p)
        # (where the shifted channel leaves the image bare, nothing is taken away: see shifted_rows)
        self.bare = None
        if any(self.shift) and not exact:
            bare = (out[1] == 0) & (out[0] > 0)
            self.bare = bare if bare.any() else None
        return out

    def _shifted(self, d):
        """The adjustment channel's pixels in `d` (in full resolution), shifted: right in the part in view only. No other threads here: this
        is Tk's own, and if it waits for one that needs Tk (a variable's value, or a Tk object that the garbage collector deletes
        there), both wait forever."""
        shift, background = self.shift, self.background
        left, top = d.get("rect", (0, 0))[:2]
        x0, y0, x1, y1 = self._view_rect()          # (with the pixels around it that the shift brings in)
        view = (slice(max(y0 - top, 0), max(y1 - top, 0)), slice(max(x0 - left, 0), max(x1 - left, 0)))
        base, adjust = (a[view] for a in d["arrays"])
        out = np.empty(d["arrays"][1].shape, np.float32)
        part = out[view]
        if any(self.grow) and part.size:
            e = self.img.entry
            tiles = self.xv.czi_reader.tiles(*e.vsi, self.pair()[1], self.z)
            part[:] = move_in_tiles(adjust, base, background, shift, self.grow, tiles, (left + view[1].start, top + view[0].start), 1,
                                    (0, part.shape[0], 0, part.shape[1]))
            part[(base == 0) & (adjust == 0)] = 0
            return out
        for r in range(0, len(part), 64):           # (a few rows at a time stay in the processor's cache)
            part[r:r + 64] = shifted_rows(adjust, base, r, len(part[r:r + 64]), shift, background)
        part[(base == 0) & (adjust == 0)] = 0
        return out

    def result(self):
        """The view's pixels as shown (values, float32)."""
        made_for = (self.shift, self.grow, self.background) if any((*self.shift, *self.grow)) else None
        if self.sampled is None or self.sampled_for != made_for:
            self.sampled_for = made_for
            use = self.detail if self._covers(self.detail) else self.source
            self.sampled = self._sample(use)
            blank = (self.sampled[0] == 0) & (self.sampled[1] == 0)
            self.blank = blank if blank.any() else None
        base, adjust = self.sampled
        kind = self.show.get()
        if kind == "base":
            return base
        if kind == "adjust":
            return adjust
        out = np.maximum(base - np.float32(self.amount) * adjust + np.float32(self.amount * self.background), 0)
        if self.blank is not None:          # (as subtract does)
            out[self.blank] = 0
        if self.bare is not None:
            out[self.bare] = base[self.bare]
        return out

    def draw(self):
        self._draw_preview()
        if self.scatter is not None:
            self.scatter.follow()

    def _draw_preview(self):
        if self.source is None:
            self.canvas.delete("all")
            w, h = self.size()
            self.canvas.create_text(w / 2, h / 2, text="Reading...", fill="#c0c0c0")
            self.photo = None
            return
        c = self._shown_channel()
        lo, hi = self._levels_of(c)
        if self.sampled is None:
            self.result()
            sharp = self._covers(self.detail)
            if sharp or self.scale * self.source["step"] <= 1:
                self.note.configure(text="")
        v = self.result()
        n = max(int(np.count_nonzero(self.sampled[0][::4, ::4])), 1)
        idx = (v - lo) * (255 / max(hi - lo, 1))
        np.clip(idx, 0, 255, out=idx)
        look = c if self.edit is None or self.show.get() != "result" else self._at(self.edit)
        table = (self.xv.lut_table(self.img.entry.channels[look].lut)[0] * 255).astype(np.uint8)
        picture = Image.fromarray(table[idx.astype(np.uint8)])
        self.picture = picture
        if self.photo is None or (self.photo.width(), self.photo.height()) != picture.size:
            self.photo = ImageTk.PhotoImage(picture, master=self.canvas)
            self.canvas.delete("all")
            self.canvas.create_image(0, 0, anchor=tk.NW, image=self.photo)
            self.zero_text = self.canvas.create_text(8, 8, anchor=tk.NW, fill="#d0d0d0", text="")
            family = tkfont.nametofont("TkDefaultFont", self.canvas).actual("family")
            self.pick_text = self.canvas.create_text(16, 13, anchor=tk.NW, fill="white", font=(family, 13, "bold"),
                                                     text="Choose background location", tags="pick")
            x0, y0, x1, y1 = self.canvas.bbox(self.pick_text)
            box = self.canvas.create_rectangle(x0 - 8, y0 - 5, x1 + 8, y1 + 5, fill="#202020", outline="#808080", tags="pick")
            self.canvas.tag_lower(box, self.pick_text)
        else:
            self.photo.paste(picture)
        text = ""
        if self.show.get() == "result" and self.amount and not self.picking:     # (a sign of too much taken away)
            gone = np.count_nonzero((self.sampled[0][::4, ::4] > 0) & (v[::4, ::4] < 0.5))
            text = f"{100 * gone / n:.0f}% of the pixels in view are at 0"
        self.canvas.itemconfigure(self.zero_text, text=text)
        self.canvas.itemconfigure("pick", state=tk.NORMAL if self.picking else tk.HIDDEN)

    # --- the end

    def accept(self):
        self._typed()
        self._background_typed()
        b, a = self.pair()
        mb, entry = self.xv.messagebox, self.img.entry
        name = self.name.get().strip()
        if a == b:
            mb.showinfo("Subtract channels", "Pick two different channels.", parent=self.win)
            return
        if self.amount <= 0:
            mb.showinfo("Subtract channels", "The amount is 0%: the new channel would be a copy of the base channel. Move the slider first.",
                        parent=self.win)
            return
        entries = self._targets()
        if self.jpx and name and not entries:
            mb.showinfo("Subtract channels", f"The stack already has a channel named \"{name}\". Give the new one another name.", parent=self.win)
            return
        replaced = None
        if name and not self.jpx:
            answer = self._ask_replace(name, entries)
            if answer is None:
                return
            entries, replaced = answer
        if name and not entries:
            mb.showinfo("Subtract channels", f"All {len(self.entries)} sections already have a channel named \"{name}\". Give the new one "
                        "another name, or edit the channel that is there (right-click its color swatch, above the contrast sliders).", parent=self.win)
            return
        same = [] if self.everywhere.get() or replaced is not None else [c for i, c in enumerate(entry.channels) if c.name.lower() == name.lower()
                                                 and (self.edit is None or i != self._at(self.edit))]
        if not name or same:
            mb.showinfo("Subtract channels", "Give the new channel a name that no other channel has."
                        + (f"\n\nTo change \"{same[0].name}\" instead, close this window, right-click its color swatch (above the "
                           "contrast sliders) and choose Edit channel." if same and same[0].derived is not None else ""), parent=self.win)
            return
        self._remember_pair()
        lo, hi = self._levels_of(b)
        amount = self.amount
        bases, adjusts = ([self._at(i, e) for e in entries] for i in self._picked())
        edits = replaced if self.edit is None else [self._at(self.edit, e) for e in entries]
        had = len(self.entries) - len(entries) if self.everywhere.get() else 0
        shifts = [self.shifts.get(id(e), (0, 0)) if self.common is None else self.common for e in entries]
        grows = [self.grows.get(id(e), (0, 0)) if self.common is None else self.common_grow for e in entries]
        backgrounds = [self.found.get((id(e), i)) if self.set_background is None else self.set_background for e, i in zip(entries, adjusts)]
        was = self._contrast_from(b)
        black_white = (lo, hi) if (lo, hi) != (was.black, was.white) else (None, None)
        by_hand = self.set_background is not None
        self.close()
        self.on_accept(entries, bases, adjusts, amount, name, *black_white, backgrounds, by_hand, edits, shifts, had, grows)

    def close(self):
        if self.closed:
            return
        self.closed = True
        self.token += 1
        for job in self.jobs.values():
            self.win.after_cancel(job)
        if self.scatter is not None:
            self.scatter.close()
        self.win.grab_release()
        self.win.destroy()
        self.img.close()
        # (Tk's variables and pictures let go here, in Tk's own thread: left to the garbage collector, it may be another that deletes them)
        self.base = self.adjust = self.section = self.place = self.typed = self.show = self.name = self.everywhere = self.back = self.step = None
        self.photo = self.source = self.detail = self.sampled = None

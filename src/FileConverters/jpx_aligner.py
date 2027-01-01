#!/usr/bin/env python3
"""
jpx_aligner.py

Adjust the alignment of individual sections in a NeuroInfo serial section
assembler stack (reconstruction.jpx), then export a new JPX that NeuroInfo can
open. NeuroInfo itself can't revise an alignment; this tool can, as often as
needed: every exported JPX remembers its edits and can be reopened here.

Open either a NeuroInfo reconstruction.jpx (with reconstruction.xml and
CaseFile.H5 beside it, used to recover NeuroInfo's alignment) or a JPX that
this tool exported. Sections are re-rendered from their original section JP2
files, so edits never stack up resampling or compression losses.

Mouse (in the image):
  drag                move the current section (outside its outline: rotate it)
  Shift+drag, or right-drag   rotate it about its center
  Ctrl+drag, or middle-drag   pan the view;  wheel: zoom
  (Pieces box, Edit pieces on: the mouse moves and turns pieces of the section instead: step4_pieces.py)
Keys:
  arrows              nudge 5 um (Shift: 50 um)
  [  ]                rotate +0.1 / -0.1 deg (Shift: 1 deg)
  F                   flip left-right
  Page Up / Page Down previous / next section
  Ctrl+Z, Ctrl+Y      undo, redo;  Home: fit view;  Ctrl+S: export

Brightness controls only change the display; exported pixel values always
come from the original section images.

Requires the libraries neuroinfo_stack.py needs, plus Pillow (installed
automatically if missing).
"""

import copy
import faulthandler
import hashlib
import json
import math
import os
import queue
import sys
import threading
import time
import weakref
from dataclasses import asdict

import neuroinfo_stack as ns
import section_project as sp
import atlas_step5
import neuroinfo_dialogs
from section_order import OrderGrid, THUMB_W, THUMB_H
from tooltip import Tooltip, ListItemTips
import step4_level
import step4_pieces
import outline_split
from order_editor import OrderEditor, SIZES, placeholder_image

ns.ensure_packages({"PIL": "pillow"})

import tkinter as tk  # noqa: E402
from tkinter import ttk, filedialog, messagebox  # noqa: E402

import cv2  # noqa: E402
import imagecodecs  # noqa: E402
import numpy as np  # noqa: E402
from PIL import Image, ImageTk  # noqa: E402
from modal import hold_input  # noqa: E402
import tk_windows  # noqa: E402

# Brightness histograms of the section pictures (for the Auto buttons of the display levels): the pixel values 1..65535 in LEVEL_BINS bins
# equal in ratio (about 0.5 % wide each), so that the dim end, where the black point lies, is as finely resolved as the bright end.
LEVEL_BINS = 2048
_LEVEL_LN = math.log(65536.0)


def _level_bin_table():
    v = np.arange(65536, dtype=np.float64)
    v[0] = 1.0
    return np.minimum((np.log(v) / _LEVEL_LN * LEVEL_BINS).astype(np.int64), LEVEL_BINS - 1)


LEVEL_BIN_OF = _level_bin_table()


def histogram_percentile(h, q):
    """The q-th percentile (0-100) of the pixel values counted in the histogram h (LEVEL_BINS counts), or None if it is empty."""
    total = float(h.sum())
    if total <= 0:
        return None
    cum = np.cumsum(h)
    target = q / 100.0 * total
    b = min(int(np.searchsorted(cum, target)), LEVEL_BINS - 1)
    before = float(cum[b - 1]) if b else 0.0
    frac = min(max((target - before) / max(float(h[b]), 1.0), 0.0), 1.0)
    lo, hi = math.exp(b / LEVEL_BINS * _LEVEL_LN), math.exp((b + 1) / LEVEL_BINS * _LEVEL_LN)
    return lo + frac * (hi - lo)


PREVIEW_WORKERS = max(2, min(8, (os.cpu_count() or 4) - 2))   # slide scans whose sections' pictures are made at the same time: most of the
# cores, leaving two for the window and the other work, and at most 8 (each decodes a big picture, so memory and the drive limit it too)
PREVIEW_MAX_PX = ns.PREVIEW_MAX_PX   # longest side of the cached preview of each section
# The Overlay comparison mode: each section is shown in one colour, in proportion to its brightness, and the two are added. (red, green, blue) from
# 0 to 1, and the words for the colours in the Compare panel's label. This section is red and the other, the one it is compared with, grey.
OVERLAY_THIS_COLOR, OVERLAY_THIS_NAME = (1.0, 0.0, 0.0), "red"
OVERLAY_OTHER_COLOR, OVERLAY_OTHER_NAME = (0.7, 0.7, 0.7), "grey"
THUMB_MAX_PX = 1600     # longest side of the slide thumbnail as it is built (it is scaled to the left pane's width when shown)
CACHE_DIR = os.path.join(os.environ.get("LOCALAPPDATA", os.path.expanduser("~")),
                         "JhouLab", "jpx_aligner_cache")
SETTINGS_FILE = os.path.join(os.path.dirname(CACHE_DIR), "jpx_aligner_settings.json")
RECENT_MAX = 10

# The pointer over the image says what a drag would do (Tk's built-in cursor names).
CURSOR_MOVE = "fleur"          # drag moves the section
CURSOR_ROTATE = "exchange"     # Shift held: drag rotates it
CURSOR_PAN = "hand1"           # Ctrl held: drag pans the view
CURSOR_SELECT = "crosshair"    # outline selected, over empty space: drag makes a selection box
CURSOR_GRAB = "hand2"          # over a vertex (or the outline): click selects, drag moves it
CURSOR_ADD = "plus"            # over a line of the outline: double-click adds a vertex
NUDGE_UM, NUDGE_BIG_UM = 5.0, 50.0
ROT_STEP, ROT_BIG_STEP = 0.1, 1.0
# Up / Down in the section list (step_section): a step that took longer than KEY_STEP_SLOW_MS to draw drops the key repeats
# that came in meanwhile (plus KEY_STEP_SLACK_MS: from the key to the start of the drawing); quicker ones drop none
KEY_STEP_SLOW_MS, KEY_STEP_SLACK_MS = 25.0, 15.0
# Key edits (arrows, [ ], and the arrows on selected outline points) less than this many seconds apart, of the same section (and the
# same points), are one undo step: a key held down repeats ~30 times a second, and each repeat was a step of its own (key_undo)
KEY_UNDO_GAP_S = 0.75


##################################################
#
#    Previews
#
##################################################

def _cache_path(src):
    if src.lower().endswith(ns.TIFF_EXTENSIONS):      # (made in step 1 already, for finding the outlines)
        import tiff_images
        return tiff_images.reduced_file(src)
    st = os.stat(src)
    key = f"{os.path.abspath(src).lower()}|{st.st_size}|{st.st_mtime_ns}|{PREVIEW_MAX_PX}"
    if src.lower().endswith(ns.LEICA_EXTENSIONS):     # (2: those made before damaged pyramid levels were left out are not used)
        key = f"leica2|{key}"
    return os.path.join(CACHE_DIR, hashlib.sha1(key.encode()).hexdigest() + ".npz")


def source_files(section):
    """The files to ask about before a section's image is read (OneDrive): its source, or a TIFF's one per channel."""
    tiff = section.source_path.lower().endswith(ns.TIFF_EXTENSIONS)
    return ns.section_source_files(section) if tiff else [section.source_path]


def source_label(path):
    """How a section's source file is named to the user (a TIFF's with its folder, if the name alone says nothing: tiff_images)."""
    if path.lower().endswith(ns.TIFF_EXTENSIONS):
        import tiff_images
        return tiff_images.display_name(path)
    return os.path.basename(path)


def preview_is_cached(src):
    try:
        return os.path.isfile(_cache_path(src))
    except OSError:
        return False


def load_preview(src):
    """Downsampled copy of a section image: (image HxWxC uint16, kx, ky) where
    kx, ky are source pixels per preview pixel. Cached on disk."""
    path = _cache_path(src)
    if os.path.isfile(path):
        try:
            with np.load(path) as d:
                return d["img"], float(d["kx"]), float(d["ky"])
        except Exception:
            pass  # rebuild a damaged cache file
    if src.lower().endswith(ns.LEICA_EXTENSIONS):     # (a Leica image: from LAS X's reduced copies, not the image whole)
        import leica_images
        img, kx, ky = leica_images.preview(src, PREVIEW_MAX_PX)
        os.makedirs(CACHE_DIR, exist_ok=True)
        tmp = path + ".partial.npz"
        np.savez(tmp, img=img, kx=kx, ky=ky)
        os.replace(tmp, path)
        return img, kx, ky
    if src.lower().endswith(ns.TIFF_EXTENSIONS):
        import tiff_images
        return tiff_images.reduced(src)
    full = ns.read_section_image(src)
    if full.ndim == 2:
        full = full[..., None]
    h, w = full.shape[:2]
    k = max(1, math.ceil(max(h, w) / PREVIEW_MAX_PX))
    pw, ph = max(1, round(w / k)), max(1, round(h / k))
    img = np.stack([cv2.resize(full[..., c], (pw, ph), interpolation=cv2.INTER_AREA)
                    for c in range(full.shape[2])], -1)
    del full
    os.makedirs(CACHE_DIR, exist_ok=True)
    tmp = path + ".partial.npz"
    np.savez(tmp, img=img, kx=w / pw, ky=h / ph)
    os.replace(tmp, path)
    return img, w / pw, h / ph


def load_settings():
    """The settings file's contents as a dict ({} if there is none or it cannot be read)."""
    try:
        with open(SETTINGS_FILE, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


EXPORT_PARALLEL_KEY = "export_parallel"
EXPORT_PARALLEL_CHOICES = (1, 2, 3, 4, 5, 6)


def export_parallel():
    """How many sections an export renders at once, as chosen in Settings (neuroinfo_stack.EXPORT_PARALLEL if not chosen)."""
    try:
        n = int(load_settings().get(EXPORT_PARALLEL_KEY, ns.EXPORT_PARALLEL))
    except (TypeError, ValueError):
        n = ns.EXPORT_PARALLEL
    return min(max(n, 1), max(EXPORT_PARALLEL_CHOICES))


def save_settings(**changes):
    """Update the given settings in the file, keeping the others; failures to save are ignored."""
    data = load_settings()
    data.update(changes)
    try:
        os.makedirs(os.path.dirname(SETTINGS_FILE), exist_ok=True)
        with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=1)
    except OSError:
        pass


def load_recent():
    """The recently opened stacks (newest first) from the settings file; [] if there is none or it cannot be read."""
    recent = load_settings().get("recent", [])
    return [p for p in recent if isinstance(p, str)] if isinstance(recent, list) else []


def add_recent(path):
    """Put `path` first in the recent list (once, whatever the letter case), keeping RECENT_MAX; failures to save are ignored."""
    key = os.path.normcase(os.path.abspath(path))
    recent = [os.path.abspath(path)] + [p for p in load_recent() if os.path.normcase(os.path.abspath(p)) != key]
    save_settings(recent=recent[:RECENT_MAX])


def clear_recent():
    save_settings(recent=[])


def decode_frame_reduced(jpx_path, frame_box, max_px):
    """(picture, full width, full height) of a JPX frame decoded at 1/2**k, k as large as keeps its longer side at least `max_px`: only
    that part of the file is read (a few percent of the frame; see j2k_partial), not the whole frame. A codestream that is not laid out
    for it (or a decoder that does not take the short stream) is read in full, as before."""
    with open(jpx_path, "rb") as f:
        w, h, _nc = ns.codestream_size(f, frame_box)
    k = int(max(0, min(6, math.floor(math.log2(max(h, w) / max_px))))) if max(h, w) > max_px else 0
    frame = ns._Frame(source=(jpx_path, frame_box))
    for skip in range(k, -1, -1):
        try:
            try:
                img = imagecodecs.jpeg2k_decode(frame._stream(skip=skip), skipres=skip)
            except Exception:                              # (the decoder did not take the short stream: the whole layout)
                img = imagecodecs.jpeg2k_decode(frame._stream(skip=skip, truncate=False), skipres=skip)
            return ns.reduced_as_blocks(img, skip, w, h), w, h      # (as decoded it sat (2**skip - 1) / 2 px right and down)
        except Exception:
            if skip == 0:
                raise
    raise RuntimeError("unreachable")


def blank_frame_preview(stack):
    """The preview of a placeholder (a blank frame): nothing but zeros at the preview's size, the same kind of tuple as load_preview."""
    k = max(1, math.ceil(max(stack.canvas_w, stack.canvas_h) / PREVIEW_MAX_PX))
    pw, ph = max(1, round(stack.canvas_w / k)), max(1, round(stack.canvas_h / k))
    return np.zeros((ph, pw, max(stack.channels, 1)), np.uint16), stack.canvas_w / pw, stack.canvas_h / ph


def load_frame_preview(jpx_path, frame_box, index):
    """Downsampled copy of one frame of the JPX itself (the same kind of tuple as load_preview), cached on disk. Used for
    sections whose source image this tool cannot read: the frame is already on the stack canvas, so it is shown as it is."""
    st = os.stat(jpx_path)
    key = f"frame2|{os.path.abspath(jpx_path).lower()}|{st.st_size}|{st.st_mtime_ns}|{index}|{PREVIEW_MAX_PX}"
    path = os.path.join(CACHE_DIR, hashlib.sha1(key.encode()).hexdigest() + ".npz")
    if os.path.isfile(path):
        try:
            with np.load(path) as d:
                return d["img"], float(d["kx"]), float(d["ky"])
        except Exception:
            pass  # rebuild a damaged cache file
    # (decoded already reduced, 1/2**k with the longer side still at least PREVIEW_MAX_PX, so that the first picture of a big stack does
    # not wait for the whole frame to be read and decoded; w, h are the frame's full size)
    t_decode = time.time()
    full, w, h = decode_frame_reduced(jpx_path, frame_box, PREVIEW_MAX_PX)
    print(f"[aligner load] frame {index + 1} of the JPX decoded at {full.shape[1]} x {full.shape[0]} (frame {w} x {h}) in "
          f"{time.time() - t_decode:.1f} s", flush=True)
    if full.ndim == 2:
        full = full[..., None]
    fh, fw = full.shape[:2]
    k = max(1, math.ceil(max(fh, fw) / PREVIEW_MAX_PX))
    pw, ph = max(1, round(fw / k)), max(1, round(fh / k))
    img = np.stack([cv2.resize(full[..., c], (pw, ph), interpolation=cv2.INTER_AREA)
                    for c in range(full.shape[2])], -1)
    del full
    os.makedirs(CACHE_DIR, exist_ok=True)
    tmp = path + ".partial.npz"
    np.savez(tmp, img=img, kx=w / pw, ky=h / ph)
    os.replace(tmp, path)
    return img, w / pw, h / ph


def human_gb(n):
    return f"{n / 1e9:.1f} GB" if n >= 1e8 else f"{n / 1e6:.0f} MB"


##################################################
#
#    Application
#
##################################################

def shade(color, weight):
    """`color` ('#rrggbb') dimmed toward black: weight 1 = as it is, 0 = black (invisible on the black canvas)."""
    weight = min(max(float(weight), 0.0), 1.0)
    r, g, b = (int(color[i:i + 2], 16) for i in (1, 3, 5))
    return "#%02x%02x%02x" % (round(r * weight), round(g * weight), round(b * weight))


CRASH_LOG = os.path.join(os.environ.get("LOCALAPPDATA", os.path.expanduser("~")), "JhouLab", "jpx_aligner_crash.log")
_crash_file = None
EXPORT_LOG = os.path.join(os.environ.get("LOCALAPPDATA", os.path.expanduser("~")), "JhouLab", "jpx_aligner_export.log")


def open_export_log(header):
    """What an export reports to: returns (log, close). log(message) prints the message (as before) and also appends it, with the time, to
    EXPORT_LOG, which is kept from one export to the next (the older half is kept as .old once it passes 2 MB), so that how long each
    section took can be looked at afterwards, with no console open. It is called from several threads. A log that can't be written is
    left out; the export goes on."""
    lock = threading.Lock()
    try:
        os.makedirs(os.path.dirname(EXPORT_LOG), exist_ok=True)
        if os.path.exists(EXPORT_LOG) and os.path.getsize(EXPORT_LOG) > 2_000_000:
            os.replace(EXPORT_LOG, EXPORT_LOG + ".old")
        stream = open(EXPORT_LOG, "a", buffering=1, encoding="utf-8")
        stream.write(f"\n===== {time.strftime('%Y-%m-%d %H:%M:%S')} =====\n")
    except OSError:
        stream = None

    def log(message):
        print(message, flush=True)
        if stream is not None:
            with lock:
                try:
                    stream.write(f"{time.strftime('%H:%M:%S')} {message}\n")
                except (OSError, ValueError):
                    pass

    def close():
        if stream is not None:
            with lock:
                try:
                    stream.close()
                except OSError:
                    pass

    log(header)
    return log, close


def install_crash_log():
    """Keep a record of what goes wrong, in CRASH_LOG, for when the console window closes with the program: every uncaught error (in
    any thread) with its traceback, and, if the process itself dies (a fault in the image decoders, say), the Python stack of every
    thread at that moment (faulthandler). The file is added to, with the time of each start."""
    global _crash_file
    if _crash_file is not None:
        return
    try:
        os.makedirs(os.path.dirname(CRASH_LOG), exist_ok=True)
        if os.path.exists(CRASH_LOG) and os.path.getsize(CRASH_LOG) > 1_000_000:
            os.replace(CRASH_LOG, CRASH_LOG + ".old")
        _crash_file = open(CRASH_LOG, "a", buffering=1, encoding="utf-8")
        _crash_file.write(f"\n===== started {time.strftime('%Y-%m-%d %H:%M:%S')} (pid {os.getpid()}) =====\n")
        faulthandler.enable(file=_crash_file, all_threads=True)
    except Exception:
        return
    import traceback
    old_hook, old_thread_hook = sys.excepthook, threading.excepthook

    def record(kind, exc_type, exc, tb):
        try:
            _crash_file.write(f"--- {time.strftime('%H:%M:%S')} uncaught error ({kind}) ---\n")
            _crash_file.write("".join(traceback.format_exception(exc_type, exc, tb)))
        except Exception:
            pass

    def hook(exc_type, exc, tb):
        record("main thread", exc_type, exc, tb)
        old_hook(exc_type, exc, tb)

    def thread_hook(args):
        record(f"thread {getattr(args.thread, 'name', '?')}", args.exc_type, args.exc_value, args.exc_traceback)
        old_thread_hook(args)
    sys.excepthook, threading.excepthook = hook, thread_hook


UNDO_TIP = ("Undoes the last change: an alignment edit (rotation, shift, flip, leveling), a change to a section's outline (drawing, "
            "moving or deleting vertices) or a change of the order (Move up / down, a drag in the list, Thumbnails...), the most "
            "recent first. Delete is not undone. Shortcut: Ctrl+Z. (The Undo buttons under the list and in Current section are the same.)")
REDO_TIP = "Does again what Undo took back last, step by step, as long as nothing else was changed since. Shortcut: Ctrl+Y."


def left_button_down():
    """Whether the left mouse button is down now, as the system has it (not as a queued event says it was); True where this
    can't be asked (not Windows)."""
    if sys.platform != "win32":
        return True
    try:
        import ctypes
        u = ctypes.windll.user32
        vk = 0x02 if u.GetSystemMetrics(23) else 0x01      # (it reads the physical buttons: swapped (SM_SWAPBUTTON), the right one)
        return bool(u.GetAsyncKeyState(vk) & 0x8000)
    except Exception:
        return True


def polygon_contains(points, x, y):
    """Whether the point (x, y) is inside the polygon whose corners are the rows of `points` (the even-odd rule)."""
    px, py = points[:, 0], points[:, 1]
    qx, qy = np.roll(px, -1), np.roll(py, -1)
    crosses = (py > y) != (qy > y)
    with np.errstate(divide="ignore", invalid="ignore"):
        x_at = px + (y - py) * (qx - px) / (qy - py)
    return bool(np.count_nonzero(crosses & (x < x_at)) % 2)


def polygon_area(points):
    x, y = points[:, 0], points[:, 1]
    return abs(float(np.dot(x, np.roll(y, -1)) - np.dot(y, np.roll(x, -1)))) / 2.0


def distance_to_polygon(points, x, y):
    """How far the point (x, y) is from the polygon's outline (the nearest point on any of its edges)."""
    a, b = points, np.roll(points, -1, axis=0)
    ab = b - a
    length2 = np.maximum((ab ** 2).sum(axis=1), 1e-12)
    u = np.clip(((np.array([x, y]) - a) * ab).sum(axis=1) / length2, 0.0, 1.0)
    nearest = a + ab * u[:, None]
    return float(np.hypot(nearest[:, 0] - x, nearest[:, 1] - y).min())


def export_weights(stack, rerender_all):
    """{section index: its share of an export's work}, for the estimate of the time left: a section re-rendered costs a fixed part
    (reading, placing, and encoding the canvas, mostly empty) and a part that grows with the tissue in it (measured 2026-12-03 on
    sox-98D: 14 s for the smallest sections, 20 s for the largest, roughly 70% fixed); one copied unchanged costs almost nothing; a
    placeholder nothing. (With fewer channels than the opened file, every frame is encoded again.)"""
    fresh = not stack.jpx_path
    areas = {}
    for s in stack.sections:
        if not s.placeholder and (s.renderable and (fresh or rerender_all or s.dirty) or stack.frame_channels):
            areas[s.index] = polygon_area(s.case_points) if len(s.case_points) >= 3 else 0.0
    mean = (sum(areas.values()) / len(areas)) if areas else 0.0
    weights = {}
    for s in stack.sections:
        if s.index in areas:
            weights[s.index] = 0.7 + 0.3 * (areas[s.index] / mean if mean > 0 else 1.0)
        else:
            weights[s.index] = 0.0 if s.placeholder else 0.02
    return weights


class ExportProgressDialog:
    """The window shown while a JPX is written: what is being done (the text the status bar has), a bar, and a Cancel button."""

    def __init__(self, app, out, weights=None):
        self.app = app
        self.weights = weights or {}      # {section index: its share of the work} (export_weights); sections not named count 1
        self.started = {}                 # section index -> when it started
        self.done = {}                    # section index -> when its frame was ready
        dlg = self.dlg = tk.Toplevel(app.root)
        dlg.title("Exporting JPX")
        dlg.transient(app.root)
        dlg.resizable(False, False)
        body = ttk.Frame(dlg, padding=16)
        body.pack(fill=tk.BOTH, expand=True)
        ttk.Label(body, text=f"Writing {os.path.basename(out)}", font=("Segoe UI", 10, "bold")).pack(anchor="w")
        self.text = tk.StringVar(dlg, "Starting the export...")
        ttk.Label(body, textvariable=self.text, wraplength=420, justify=tk.LEFT).pack(anchor="w", pady=(8, 8))
        self.bar = ttk.Progressbar(body, length=420, mode="determinate")
        self.bar.pack(fill=tk.X)
        self.time_text = tk.StringVar(dlg, "Elapsed 0:00")
        ttk.Label(body, textvariable=self.time_text, foreground="gray30").pack(anchor="w", pady=(8, 0))
        self.t_start = time.time()
        self.t_first = None                 # when the first section was reported: the sections' rate is measured from there
        self.job = None
        self.cancel_button = ttk.Button(body, text="Cancel", command=self.cancel)
        self.cancel_button.pack(side=tk.RIGHT, pady=(14, 0))
        dlg.protocol("WM_DELETE_WINDOW", self.cancel)
        dlg.update_idletasks()
        x = app.root.winfo_rootx() + max((app.root.winfo_width() - dlg.winfo_reqwidth()) // 2, 20)
        y = app.root.winfo_rooty() + max((app.root.winfo_height() - dlg.winfo_reqheight()) // 3, 20)
        dlg.geometry(f"+{x}+{y}")
        hold_input(dlg)                  # (the stack is busy being written: nothing else to do in the main window until it is done)
        self.tick()

    @staticmethod
    def clock(seconds):
        seconds = int(max(seconds, 0) + 0.5)
        hours, rest = divmod(seconds, 3600)
        return f"{hours}:{rest // 60:02d}:{rest % 60:02d}" if hours else f"{rest // 60}:{rest % 60:02d}"

    def tick(self):
        """Twice a second: the elapsed time, and (once a section has been written) the estimated time remaining."""
        now = time.time()
        text = f"Elapsed {self.clock(now - self.t_start)}"
        left = self.estimate(now)
        if left is None:
            text += "      Estimating the time remaining..." if self.t_first is not None else ""
        else:   # (past the estimate, it says so rather than sitting at 0:00)
            text += f"      Estimated time remaining {self.clock(left)}" if left >= 1 else "      Finishing..."
        self.time_text.set(text)
        self.job = self.dlg.after(500, self.tick)

    def update(self, i, n, text):
        """Section i is starting (export_stack's progress)."""
        self.bar.config(maximum=max(n, 1), value=i)
        self.text.set(text)
        self.n = n
        now = time.time()
        if self.t_first is None:
            self.t_first = now
        self.started.setdefault(i, now)

    def section_done(self, i):
        """Section i's frame is ready (export_stack's finished)."""
        self.done[i] = time.time()
        self.started.setdefault(i, self.done[i])

    def estimate(self, now):
        """Seconds left, or None before a section is done. The work is each section's weight (export_weights); the work done is that
        of the sections finished, and the part of those under way that their time so far makes of what a section of their weight
        takes (from the finished ones). That over the time so far is the rate. Counting only the sections finished (several are
        under way at once, and they finish in bunches) made the estimate jump up at the first of a bunch and down at the rest; counting
        sections as they started made it run short."""
        if self.t_first is None or not self.done:
            return None
        w = lambda k: self.weights.get(k, 1.0)
        per = [(self.done[k] - self.started[k]) / w(k) for k in self.done if w(k) >= 0.1]
        unit = sum(per) / len(per) if per else None          # (seconds a section of weight 1 takes, start to finish)
        work = sum(w(k) for k in self.done)
        if unit:
            work += sum(w(k) * min(0.95, (now - t) / (w(k) * unit)) for k, t in self.started.items() if k not in self.done and w(k) > 0)
        total = sum(w(k) for k in range(getattr(self, "n", 0)))
        if work <= 0 or now <= self.t_first:
            return None
        return (total - work) * (now - self.t_first) / work + self.FINISH_S

    FINISH_S = 6.0      # (writing the file once every section is done, and the last sections, which run with processors idle: measured
                        # ~5-7 s on sox-98D, 31 sections, 3.8 GB)

    def cancel(self):
        """Cancel: the export stops at the next section (the one being written finishes first) and nothing is written."""
        self.app.stop_event.set()
        self.cancel_button.config(state="disabled")
        self.text.set("Canceling: the section being written finishes first...")

    def close(self):
        try:
            if self.job is not None:
                self.dlg.after_cancel(self.job)
            self.dlg.grab_release()
            self.dlg.destroy()
        except tk.TclError:
            pass


class OrderDialog:
    """The "Thumbnails..." window of the alignment tool: the sections as pictures, in a grid made and edited by the shared order editor
    (order_editor.py: drag to reorder, right-click to delete a section or insert a placeholder, Undo, Reverse, Reset, small / medium / large).
    What is done is a draft until Apply: Cancel leaves the stack as it was. The thumbnails show each section as the main view shows it now
    (aligned, at the brightness set), with its outline; a placeholder is a grey box. A double-click applies, and goes to that section."""

    def __init__(self, app):
        self.app = app
        self.stack = app.stack
        self.secs = list(self.stack.sections)                  # the sections as they are now
        self.by_frame = {sec.frame: sec for sec in self.secs}   # (and the placeholders made in this window, until Apply)
        self.closed = False
        self.skip = set()                                      # (sections with nothing to show)
        dlg = self.dlg = tk.Toplevel(app.root)
        dlg.title("Order the sections")
        dlg.transient(app.root)
        dlg.geometry(f"1000x700+{app.root.winfo_rootx() + 40}+{app.root.winfo_rooty() + 40}")
        top = ttk.Frame(dlg, padding=(12, 8))
        top.pack(fill=tk.X)
        self.text = tk.StringVar(dlg)
        self.editor = OrderEditor(dlg, self, after_draw=lambda: self.text.set(
            f"{len(self.editor.order)} sections. Drag to reorder; right-click for more; double-click applies and goes to it."))
        self.grid = self.editor.grid
        self.grid.order = [sec.frame for sec in self.secs]
        size = getattr(app, "thumb_size", "medium")          # (the size last used in this run; each run starts at medium)
        self.editor.var_size.set(size)
        self.grid.set_scale(SIZES[size])
        self.editor.reverse_button(top).pack(side=tk.RIGHT)
        self.editor.reset_button(top).pack(side=tk.RIGHT, padx=8)
        self.editor.undo_button(top).pack(side=tk.RIGHT)
        self.editor.size_buttons(top).pack(side=tk.RIGHT, padx=8)
        # (off, as in step 3: every section at one scale, the one at which the biggest just fits, so that sizes compare)
        self.var_fit = tk.BooleanVar(dlg, False)
        ttk.Checkbutton(top, text="Scale sections to fit thumbnails", variable=self.var_fit,
                        command=self.order_size_changed).pack(side=tk.RIGHT, padx=8)
        self.common_scale = None                               # (tw, th, um per thumbnail pixel shared by all), see scale_for
        ttk.Label(top, textvariable=self.text, foreground="gray30").pack(side=tk.LEFT)
        bottom = ttk.Frame(dlg, padding=10)
        bottom.pack(side=tk.BOTTOM, fill=tk.X)
        ttk.Button(bottom, text="Apply", command=self.apply).pack(side=tk.RIGHT)
        ttk.Button(bottom, text="Cancel", command=self.close).pack(side=tk.RIGHT, padx=8)
        self.grid.frame.pack(fill=tk.BOTH, expand=True)
        dlg.protocol("WM_DELETE_WINDOW", self.close)
        dlg.bind("<Escape>", lambda e: self.close())
        dlg.bind("<Control-z>", lambda e: self.editor.undo(e))
        dlg.update_idletasks()
        hold_input(dlg)
        self.grid.draw()
        self.fill()

    def close(self):
        self.closed = True
        self.app.thumb_size = self.editor.var_size.get()
        self.dlg.destroy()

    # ---- what the editor asks of its host
    def order_caption(self, frame, i):
        sec = self.by_frame[frame]
        if sec.placeholder:
            return f"{i + 1}  placeholder", "new" if ns.is_new_placeholder(sec) else ""
        scene = ns.czi_scene_if_known(sec, self.stack)
        return f"{i + 1}  {os.path.splitext(sec.name)[0]}", f"scene {scene + 1}" if scene is not None else ""   # (fitted by the grid)

    def order_double(self, frame, i):
        self.apply(frame)

    def order_status(self, text):
        self.text.set(text)

    def order_new_placeholder(self, position):
        used = [f for f in self.by_frame if f >= ns.PLACEHOLDER_FRAME_BASE]
        frame = max(used + [ns.PLACEHOLDER_FRAME_BASE - 1]) + 1
        self.by_frame[frame] = ns.placeholder_section(len(self.by_frame), frame=frame)
        return frame

    def order_restore(self, frames):
        for frame in frames:                       # (a placeholder that Reset took away comes back)
            if frame >= ns.PLACEHOLDER_FRAME_BASE and frame not in self.by_frame:
                self.by_frame[frame] = ns.placeholder_section(len(self.by_frame), frame=frame)

    def order_reset_keys(self):
        for frame in [f for f in self.by_frame if f >= ns.PLACEHOLDER_FRAME_BASE and f not in {sec.frame for sec in self.secs}]:
            del self.by_frame[frame]               # (placeholders made in this window go)
        return sorted(self.by_frame)

    def order_reset_help(self):
        return ("Puts the sections back in the order of their frames in the opened file. Any order made by dragging is lost, and so are the "
                "placeholders inserted here; deleted sections come back. (Cancel leaves everything as it was before this window.)")

    def order_size_changed(self, scale=None):
        self.common_scale = None
        self.grid.thumbs.clear()
        self.skip.clear()
        self.grid.draw()
        self.fill()

    # ---- the pictures
    def thumb(self, frame):
        """The section as the main view shows it (aligned, at the brightness set), fitted into its thumbnail with its outline."""
        app, stack = self.app, self.stack
        tw, th = self.grid.tw, self.grid.th
        sec = self.by_frame[frame]
        if sec.placeholder:
            return ImageTk.PhotoImage(Image.fromarray(placeholder_image(tw, th)), master=app.root)
        P = sec.rest_stack_points
        if not len(P):
            return None
        px = stack.pixel_um
        X, Y = P[:, 0] / px, -P[:, 1] / px
        lo, hi = np.array([X.min(), Y.min()]), np.array([X.max(), Y.max()])
        sc = self.fit_scale(lo, hi, tw, th) if self.var_fit.get() else self.shared_scale(tw, th)
        ox, oy = tw / 2 - (lo[0] + hi[0]) / 2 * sc, th / 2 - (lo[1] + hi[1]) / 2 * sc
        saved, app.view = app.view, (sc, ox, oy)
        try:
            img, _ = app.warp_section(sec, tw, th)
        finally:
            app.view = saved
        if img is None:
            return None
        rgb = (np.clip(app.colorize(img), 0, 1) * 255).astype(np.uint8)
        cv2.polylines(rgb, [np.column_stack([ox + X * sc, oy + Y * sc]).astype(np.int32)], True, (255, 212, 0), 1, cv2.LINE_AA)
        return ImageTk.PhotoImage(Image.fromarray(rgb), master=app.root)

    @staticmethod
    def fit_scale(lo, hi, tw, th):
        """The scale (thumbnail pixels per canvas pixel) at which an outline spanning lo..hi fits a thumbnail, with a margin."""
        pad = 0.08 * float((hi - lo).max()) + 4
        return min(tw / (hi[0] - lo[0] + 2 * pad), th / (hi[1] - lo[1] + 2 * pad))

    def shared_scale(self, tw, th):
        """"Scale sections to fit thumbnails" off: one scale for every section, the one at which the biggest just fits."""
        if self.common_scale is None or self.common_scale[:2] != (tw, th):
            px = self.stack.pixel_um
            scales = []
            for sec in self.by_frame.values():
                P = sec.stack_points if not sec.placeholder else ()
                if len(P):
                    X, Y = P[:, 0] / px, -P[:, 1] / px
                    scales.append(self.fit_scale(np.array([X.min(), Y.min()]), np.array([X.max(), Y.max()]), tw, th))
            self.common_scale = (tw, th, min(scales) if scales else 1.0)
        return self.common_scale[2]

    def fill(self):
        """The thumbnails are made a few at a time as the sections' pictures are loaded (they may still be coming in)."""
        if self.closed:
            return
        made = 0
        for frame in self.grid.order:
            if frame in self.grid.thumbs or frame in self.skip:
                continue
            sec = self.by_frame[frame]
            if not sec.placeholder and frame not in self.app.previews:
                continue
            try:
                ph = self.thumb(frame)
            except Exception:
                ph = None
            if ph is None:
                self.skip.add(frame)
            else:
                self.grid.thumbs[frame] = ph
            made += 1
            if made >= 12:
                break
        if made:
            self.grid.draw()
        waiting = [f for f in self.grid.order if f not in self.grid.thumbs and f not in self.skip]
        if waiting and not self.closed:
            self.dlg.after(30 if made else 300, self.fill)

    # ---- Apply
    def apply(self, go_to=None):
        app, stack = self.app, self.stack
        if stack is not app.stack:
            return self.close()
        order = list(self.grid.order)
        named = set(order)
        new = [self.by_frame[f] for f in order]
        current = self.secs[app.cur] if app.cur < len(self.secs) else None
        changed = [sec.frame for sec in new] != [sec.frame for sec in self.secs]
        self.close()
        if not changed:
            if go_to is not None:
                app.select(self.by_frame[go_to].index)
            return
        app.push_order_undo()                    # (Undo in the main window puts the order, and what this took out, back)
        stack.deleted += sum(1 for sec in self.secs if sec.frame not in named)
        stack.sections[:] = new
        for sec in new:
            if sec.placeholder and sec.frame not in app.previews:
                app.previews[sec.frame] = blank_frame_preview(stack)         # (nothing to read: a blank frame, perhaps not in the file yet)
        app.renumber()
        keep = self.by_frame[go_to] if go_to is not None else (current if current in new else None)
        app.cur = keep.index if keep is not None else min(app.cur, len(new) - 1)
        app.refresh_list()
        app.select(app.cur)
        app.var_status.set("Changed the sections' order. Export to save it.")


class Aligner:
    def __init__(self, path=None):
        install_crash_log()
        self.root = tk.Tk()
        tk_windows.keep(self.root)
        # Tk variables and images must be freed on the Tk thread: a worker thread that happens to trigger the cyclic garbage collector
        # frees the leftovers of a closed window (its variables) there, which fails ("main thread is not in main loop"). So the
        # collector is run from the poll below, on the Tk thread, and not by itself.
        tk_windows.start()
        self.gc_ticks = 0
        self.root.title("JPX aligner")
        try:        # (on the monitor the assembler's windows were last on, and remembered as that when moved)
            import screen_area
            screen_area.open_on_home(self.root, 1500, 950, "assembler")
        except Exception:
            self.root.geometry("1500x950")
        try:        # (maximized on that monitor: room for fine adjustments; un-maximized, it is the size above)
            if self.root.tk.call("tk", "windowingsystem") == "x11":
                self.root.attributes("-zoomed", True)
            else:
                self.root.state("zoomed")
        except tk.TclError:
            pass
        self.stack = None
        self.previews = {}          # section index -> (img, kx, ky)
        self.thumbs = {}            # .czi path -> (picture as a PIL image, (x0, y0, k)): the slide scan's thumbnail, for the picture above the list
        self.thumb_photos = {}      # (path, width) -> the PhotoImage of that picture at that width (it follows the left pane's width)
        self.thumb_job = None
        self.frame_previews = set()  # indices of sections whose preview is the JPX's own frame (not rendered from a source image)
        self.cur = 0
        self.undo = []              # steps, newest last: an alignment edit is a list of (section frame, Edit before the change); an outline edit is ("outline", section frame, its outline before the change); pieces: ("pieces", frame, its pieces, its outline)
        self.redo = []              # steps that Undo took back, newest last (as Undo's, the other way), while redo_mark is Undo's newest step
        self.redo_mark = None
        self.drag = None
        self.view = None            # (scale view px per canvas px, ox, oy)
        self.fitted = True          # the view is the fit-to-window one (not panned or zoomed by hand since)
        self.last_size = None       # canvas size at the last redraw, to scale the view when the window is resized
        self.sel_outline = False    # the current section's outline is selected (its vertices show as squares)
        self.image_selected = False  # what sel_outline was when the picture was last drawn (the opacity depends on it)
        self.sel_vertices = set()   # indices of the selected vertices of that outline (red squares)
        self.sel_lines = []         # the lines of it clicked (each by its first vertex), while sel_vertices are just their ends: lines_selected
        self.odrag = None           # an outline gesture in progress (moving vertices, or a rubber band)
        self.prov_sel = set()       # vertices inside the rubber band while it is being dragged
        self.last_ref = None        # the comparison section and opacity of the last redraw, for the overlay
        self.last_alpha = 0.75
        self.var_draw_info = tk.StringVar(self.root, "")
        self.var_draw_sel = tk.StringVar(self.root, "")   # second, indented line: how many vertices are selected
        self.hover = None           # ('vertex', i) or ('edge', i) under the pointer, for the current outline
        self.outside = False        # the pointer is outside the current section's outline: a plain drag there rotates it
        self.mod_shift = self.mod_ctrl = False   # Shift / Ctrl are held (for the cursor)
        self.pointer_in_canvas = False           # the pointer is over the image (for the hint in the status bar)
        self.canvas_cursor_now = None
        self.opening = False        # a stack is being opened
        self.loading_previews = False   # section images are still being loaded in the background
        self.redraw_window = None   # "Redraw outline..." (step4_redraw.RedrawWindow), while open
        self.redraw_settings = {}   # (section frame: the settings its outline was last redrawn with)
        self.level_window = None    # "Level the sections..." (step4_level.LevelWindow), while open
        self.level_preview = None   # {frame: its correction row}: sections drawn as the leveling's Apply would place them
        self.levels = []            # per channel [lo, hi] (display only)
        self.max_level = 65535.0    # the top of the brightness range (set from the stack's bit depth when it is shown, then from
                                    # the bits its pictures use: see update_level_top)
        self.peak_seen = 0          # the brightest value of the pictures loaded so far (update_level_top)
        self.level_scales = []      # the channels' black / white sliders (their top follows max_level)
        self.levels_set = False
        self.auto2_pending = False  # opened with the loader's Auto: Auto2 is applied once all the pictures have loaded
        self.level_cache = {}       # id(picture) -> (weak reference to it, its brightness histograms), see level_hist
        self._busy = False
        self.calibrating = False    # the .czi sections are being located on their slide scans
        self.locating_done = False  # that has finished (what is still not located then is shown in red)
        self.msgs = queue.Queue()
        self.stop_event = threading.Event()
        self.stop_event_verify = threading.Event()   # (set when a stack is closed or replaced: the position check ends)
        self.photo = None

        self.var_ref = tk.StringVar(self.root, "previous")
        self.var_mode = tk.StringVar(self.root, "color_grey")
        self.var_opacity = tk.DoubleVar(self.root, 0.75)
        self.var_rot = tk.StringVar(self.root, "0")
        self.var_dx = tk.StringVar(self.root, "0")
        self.var_dy = tk.StringVar(self.root, "0")
        self.var_quality = tk.StringVar(self.root, f"{ns.DEFAULT_QUALITY_DB:g}")
        self.return_to_launcher = False   # set by the start window: closing this window goes back to it, instead of ending the program
        self.back_to_ordering = False     # hidden with "Back to step 3": the start window shows the loader at the ordering tab meanwhile
        self.hidden = False               # (while hidden nothing is written to the project file: the loader owns it then)
        self.verifying = False            # the check of the sections' assumed positions is running
        self.start_verify = lambda: False # (set while a stack loads: starts that check)
        self.check_incomplete = False     # the check ended with some positions still unchecked (it could not run): export asks instead of waiting
        self.reuse_info = None            # what section_project.reuse_order needs to tell whether this window can stand for the project again
        self.timer_ids = {}         # the repeating timers (poll, autosave), to cancel when the window closes
        self.saving = None          # (the project file being written by autosave: (FileWrite, the stack_signature it has))
        sp.open_windows.add(self)   # (told when a project is renamed: project_renamed)
        self.project_path = ""      # the section project the stack came from (its edits are saved into it as you work), if it did
        self.project_obj = None
        self.saved_sig = None       # what stack_signature() was when the project was last written
        self.var_fit = tk.BooleanVar(self.root, True)          # fit the canvas to the sections when exporting a stack made in memory
        self.var_margin = tk.StringVar(self.root, "10")       # (the margin around them, %)
        self.var_half = tk.BooleanVar(self.root, False)       # export a stack made in memory at half resolution
        self.var_spacing = tk.StringVar(self.root, "")        # distance between adjacent sections (um), written into the JPX
        self.var_spacing.trace_add("write", lambda *a: self.on_spacing())
        # (off unless chosen: only the sections that were edited are rendered again on export, and the rest are copied as they are,
        # which is far quicker; the choice is kept in the settings)
        self.var_rerender = tk.BooleanVar(self.root, bool(load_settings().get("rerender_unchanged", False)))
        self.var_advanced = tk.BooleanVar(self.root, bool(load_settings().get("advanced_mode", False)))
        self.var_verify = tk.BooleanVar(self.root, bool(load_settings().get("verify_positions", True)))
        self.var_crosshair = tk.BooleanVar(self.root, True)
        self.var_follow = tk.BooleanVar(self.root, False)   # an edit also moves the sections after it (File > Options; off at each start)
        self.var_status = tk.StringVar(self.root, "Open a reconstruction.jpx to start (File > Open).")
        self.chan_vars = []         # per channel (visible BooleanVar, lo DoubleVar, hi DoubleVar)

        self.pieces = step4_pieces.PiecesTool(self)   # (Edit pieces: parts of a section moved on their own)
        self.build()
        self.root.protocol("WM_DELETE_WINDOW", self.quit)
        self.timer("poll", 100, self.poll)
        self.timer("autosave", 2000, self.autosave_tick)
        if path:
            self.root.after(200, lambda: self.open_path(path))

    # ---------------------------------------------------------------- layout

    def build(self):
        root = self.root
        menu = tk.Menu(root)
        fm = tk.Menu(menu, tearoff=0)
        fm.add_command(label="Open...", command=self.open_dialog, accelerator="Ctrl+O")
        fm.add_command(label="Save project now (also done automatically)", command=lambda: self.save_project_state(force=True))
        self.recent_menu = tk.Menu(fm, tearoff=0)
        fm.add_cascade(label="Open recent", menu=self.recent_menu)
        fm.config(postcommand=self.fill_recent_menu)   # (refreshed each time the File menu opens)
        fm.add_command(label="Export JPX...", command=self.export_dialog, accelerator="Ctrl+S")
        self.file_menu = fm
        om = tk.Menu(fm, tearoff=0)
        om.add_checkbutton(label="Check section positions in the background", variable=self.var_verify,
                           command=lambda: save_settings(verify_positions=bool(self.var_verify.get())))
        om.add_checkbutton(label="Re-render unchanged sections too when exporting (slower)", variable=self.var_rerender,
                           command=lambda: save_settings(rerender_unchanged=bool(self.var_rerender.get())))
        om.add_checkbutton(label="Edits also move subsequent sections", variable=self.var_follow)
        om.add_checkbutton(label="Advanced mode", variable=self.var_advanced, command=self.advanced_option_changed)
        fm.add_cascade(label="Options", menu=om)
        fm.add_command(label="Settings...", command=self.open_settings)
        fm.add_separator()
        fm.add_command(label="Exit", command=self.quit)
        menu.add_cascade(label="File", menu=fm)
        em = tk.Menu(menu, tearoff=0)
        em.add_command(label="Undo", command=self.do_undo, accelerator="Ctrl+Z")
        em.add_command(label="Redo", command=self.do_redo, accelerator="Ctrl+Y")
        em.add_command(label="Reset this section", command=self.reset_section)
        em.add_command(label="Reset all sections", command=self.reset_all)
        em.add_separator()
        em.add_command(label="Shift all sections across...", command=self.start_midline_pick)
        menu.add_cascade(label="Edit", menu=em)
        vm = tk.Menu(menu, tearoff=0)
        vm.add_checkbutton(label="Crosshair at the centre of the canvas", variable=self.var_crosshair, command=self.redraw)
        menu.add_cascade(label="View", menu=vm)
        tm = tk.Menu(menu, tearoff=0)
        tm.add_command(label="Analyze project", command=self.analyze_project)
        tm.add_command(label="Change the distance between sections...", command=lambda: atlas_step5.change_spacing(self))
        tm.add_command(label="Open the log folder", command=self.open_log_folder)
        menu.add_cascade(label="Tools", menu=tm)
        menu.add_command(label="\u25c4 Back to step 3: order sections", command=self.go_back_to_ordering)
        self.back_menu_index = menu.index("end")
        menu.add_command(label="Step 6: sections in the atlas (3D) ►", command=lambda: atlas_step5.open_atlas_view(self))
        self.menubar = menu
        root.config(menu=menu)

        main = ttk.Frame(root)
        main.pack(fill=tk.BOTH, expand=True)
        main.columnconfigure(0, weight=1)
        main.rowconfigure(0, weight=1)

        # The left pane and the image sit in a paned window: drag the bar between them to give the pane more room for its text
        # or the image more room. The pane keeps the width it has (text changing inside it cannot widen it).
        self.paned = tk.PanedWindow(main, orient=tk.HORIZONTAL, sashwidth=7, sashrelief=tk.RAISED, bd=0,
                                    opaqueresize=True, background="gray70")
        self.paned.grid(row=0, column=0, sticky="nsew")
        left = self.left_pane = ttk.Frame(self.paned, padding=5)
        draw = ttk.LabelFrame(left, text="Outline drawing", padding=6)
        draw.pack(side=tk.BOTTOM, fill=tk.X, pady=(6, 0))
        ttk.Label(draw, textvariable=self.var_draw_info, justify=tk.LEFT).pack(anchor="w")
        ttk.Label(draw, textvariable=self.var_draw_sel, justify=tk.LEFT).pack(anchor="w", padx=(18, 0))
        ttk.Label(draw, foreground="gray30", justify=tk.LEFT,
                  text="click an outline: select it\nthen: drag a square = move it\n"
                       "drag a line = move the line\ndrag a box = select squares\ndrag a selection = move the group\n"
                       "click a line = select it; Shift-click adds\n"
                       "double-click a line = add a vertex\nDelete = remove vertex / outline\n"
                       "click elsewhere: deselect").pack(anchor="w")
        ttk.Label(left, text="* changed since opened\n~ edited  |  F flipped", foreground="gray30",
                  justify=tk.LEFT).pack(side=tk.BOTTOM, anchor="w", pady=(4, 0))
        self.var_sections_title = tk.StringVar(self.root, "Sections")   # (shows the loading progress while images load)
        self.label_sections = ttk.Label(left, textvariable=self.var_sections_title)
        self.label_sections.pack(anchor="w")
        # Where the current section lies on the slide (for stacks whose sections come from a slide scan: their names are all
        # alike). Packed above the label when there is a picture to show.
        self.thumb_canvas = tk.Canvas(left, bg="black", highlightthickness=0)
        self.thumb_shown = False
        self.thumb_regions = []     # (section index, its outline as drawn on the slide picture), for a click on the picture to select a section
        self.thumb_canvas.bind("<Button-1>", self.on_thumb_click)
        self.thumb_canvas.bind("<Motion>", self.on_thumb_motion)
        Tooltip(self.thumb_canvas, "The slide scan. Click a section's outline to select that section.")
        # under the list (packed before it, so the list takes what is left): two rows, the second packed first (it is lowest)
        order2 = ttk.Frame(left)
        order2.pack(side=tk.BOTTOM, fill=tk.X, pady=(2, 0))
        order = ttk.Frame(left)
        order.pack(side=tk.BOTTOM, fill=tk.X, pady=(4, 0))
        for row, text, command, tip in (
                (order, "Move up", lambda: self.move_section(-1), "Move selected section earlier in the sequence order"),
                (order, "Move down", lambda: self.move_section(1), "Move selected section later in the sequence order"),
                (order, "Delete", self.delete_section, "Remove section from sequence"),
                (order, "Thumbnails...", self.order_dialog, "Put the sections in order by dragging their pictures about in a window; delete sections; insert placeholders"),
                (order2, "Level the sections...", lambda: step4_level.open_level_window(self),
                 "Level the sections: estimate how much to turn each section so that it is upright (mirror-symmetric), how far to "
                 "move it to centre it on the canvas's middle line, and how to even out up-down between neighbours, as Step 6's "
                 "\"Level the sections\" does. A window shows the estimate as charts; the sections are shown as it would place "
                 "them, and Apply places them so (one Undo step)."),
                (order2, "Undo", self.do_undo, UNDO_TIP), (order2, "Redo", self.do_redo, REDO_TIP)):
            button = ttk.Button(row, text=text, command=command)
            button.pack(side=tk.LEFT, expand=True, fill=tk.X, padx=1)
            Tooltip(button, tip)
        list_frame = ttk.Frame(left)
        list_frame.pack(fill=tk.BOTH, expand=True)
        self.list_scroll = ttk.Scrollbar(list_frame, orient=tk.VERTICAL)   # (shown only when the list is longer than its window)
        self.list_scroll_shown = False
        self.listbox = tk.Listbox(list_frame, width=30, height=12, exportselection=False, activestyle="none",
                                  font=("Segoe UI", 10), yscrollcommand=self.on_list_scroll)
        self.list_scroll.config(command=self.listbox.yview)
        self.listbox.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        self.listbox.bind("<<ListboxSelect>>", self.on_list_select)
        ListItemTips(self.listbox, self.list_item_tip)              # (a name cut off by the list's width: whole, in a note)
        self.listbox.bind("<Up>", lambda e: self.step_section(-1, e))         # (paced: see step_section; instead of the list's own)
        self.listbox.bind("<Down>", lambda e: self.step_section(1, e))
        self.listbox.bind("<Prior>", lambda e: self.step_section(-1, e))      # (one section, as everywhere else in the window)
        self.listbox.bind("<Next>", lambda e: self.step_section(1, e))
        # drag a section to a new place in the order
        self.list_drag = None
        self.listbox.bind("<ButtonPress-1>", self.list_press, add="+")
        self.list_line = None                   # (where a dragged section would go: see show_list_line)
        self.listbox.bind("<B1-Motion>", self.list_motion)          # (replaces the default, which would select what the pointer passes)
        self.listbox.bind("<ButtonRelease-1>", self.list_release, add="+")
        self.enable_file_drop(self.listbox)

        self.canvas = tk.Canvas(self.paned, bg="black", highlightthickness=0, cursor="fleur")
        self.paned.add(left, minsize=180, stretch="never")
        self.paned.add(self.canvas, minsize=300, stretch="always")
        # fix the pane's width (at least 320 px at 96 dpi: the slide thumbnail takes the width of the pane, so it is not left tiny)
        self.root.after_idle(lambda: self.paned.paneconfigure(
            left, width=max(left.winfo_reqwidth(), round(320 * self.root.winfo_fpixels("1i") / 96))))
        left.bind("<Configure>", self.on_left_resize)
        c = self.canvas
        c.bind("<Configure>", self.on_resize)
        c.bind("<ButtonPress-1>", self.on_left_press)
        c.bind("<Motion>", self.on_hover)
        c.bind("<Leave>", self.on_leave_canvas)
        c.bind("<Double-Button-1>", self.on_double_click)
        c.bind("<Triple-Button-1>", self.on_double_click)
        c.bind("<ButtonPress-3>", self.on_right_press)
        c.bind("<ButtonPress-2>", lambda e: self.press(e, "pan"))
        for b in ("<B1-Motion>", "<B2-Motion>", "<B3-Motion>"):
            c.bind(b, self.motion)
        for b in ("<ButtonRelease-1>", "<ButtonRelease-2>", "<ButtonRelease-3>"):
            c.bind(b, self.release)
        c.bind("<MouseWheel>", self.wheel)

        right = ttk.Frame(main, padding=5)
        right.grid(row=0, column=1, sticky="ns")
        self.build_right(right)

        bottom = ttk.Frame(root, padding=(5, 2))
        bottom.pack(fill=tk.X)
        self.progress = ttk.Progressbar(bottom, length=220, mode="determinate")
        self.progress.pack(side=tk.RIGHT)
        self.button_cancel = ttk.Button(bottom, text="Cancel", command=self.stop_event.set, state="disabled")
        self.button_cancel.pack(side=tk.RIGHT, padx=5)
        # The status text, or (instead of it, while there is one) a hint about what is under the pointer on the image.
        self.var_hint = tk.StringVar(self.root, "")
        # Two lines tall whatever the text is: the status is of two lines at times (while loading: "Preparing load..." for each slide scan, then one
        # line, then two again) and the hint is one, and a bar that changed height made the picture above it, which is fitted to its height, jump.
        status_box = ttk.Frame(bottom)
        status_box.pack(side=tk.LEFT, fill=tk.X, expand=True)
        probe = ttk.Label(status_box, text="x\nx")
        probe.update_idletasks()
        status_box.configure(height=probe.winfo_reqheight())
        probe.destroy()
        status_box.pack_propagate(False)
        self.status_label = ttk.Label(status_box, textvariable=self.var_status, anchor="w")
        # (the mouse hint is centred, under the picture it is about; the status text, about the program, stays at the left)
        self.hint_label = ttk.Label(status_box, textvariable=self.var_hint, anchor="center", foreground="#0050a0")
        self.status_label.pack(side=tk.TOP, fill=tk.X)

        for seq, fn in (("<Control-o>", self.open_dialog), ("<Control-s>", self.export_dialog),
                        ("<Control-z>", self.do_undo), ("<Control-y>", self.do_redo)):
            root.bind(seq, lambda e, f=fn: f())
        root.bind("<Key>", self.key)
        for key in ("Shift_L", "Shift_R", "Control_L", "Control_R"):
            root.bind(f"<KeyPress-{key}>", lambda e: self.modifier_key(e, True), add="+")
            root.bind(f"<KeyRelease-{key}>", lambda e: self.modifier_key(e, False), add="+")
        root.bind("<FocusOut>", lambda e: self.modifier_lost(), add="+")

    def build_right(self, right):
        # "Back" at the bottom right, above the status bar, where step 3's Back button is; the brightness buttons and sliders at the top
        # right, as in step 3. (Packed first at the bottom, so that the panels above fill from the top.)
        # "Step 5: Export JPX" at the very right of that row, as step 3's Next button is: the bottom right button goes on.
        atlas_row = ttk.Frame(right)     # (below the Back / Export row: step 6 comes after step 5)
        atlas_row.pack(side=tk.BOTTOM, fill=tk.X, pady=(4, 0))
        self.atlas_button = ttk.Button(atlas_row, text="Step 6: View in the atlas (3D)",
                                       command=lambda: atlas_step5.open_atlas_view(self))
        self.atlas_button.pack(side=tk.RIGHT)
        Tooltip(self.atlas_button, "Show the sections, as they are placed now, in a see-through brain in your browser, placed by "
                                   "NeuroInfo's atlas registration (its *_transforms folder). Nothing is exported or changed; "
                                   "edits made here move the sections there as you make them.")
        back_row = ttk.Frame(right)
        back_row.pack(side=tk.BOTTOM, fill=tk.X, pady=(6, 0))
        self.export_button = ttk.Button(back_row, text="Step 5: Export JPX", command=self.export_dialog)
        self.export_button.pack(side=tk.RIGHT, padx=(6, 0))
        Tooltip(self.export_button, "Write the sections, as they are placed now, to a new JPX file (File > Export JPX, Ctrl+S). "
                                    "The settings for it are in the Export settings box above.")
        self.back_button = ttk.Button(back_row, text="Back to step 3, order sections", command=self.go_back_to_ordering)
        self.back_button.pack(side=tk.RIGHT)
        self.back_button.state(["disabled"])   # (until a stack that came from the section loader is shown)
        Tooltip(self.back_button, "Back to step 3: order the sections. This window is kept as it is and comes back with Next.")
        self.chan_frame = ttk.LabelFrame(right, text="Brightness (applies to all sections, affects view only)", padding=6)
        self.chan_frame.pack(fill=tk.X, pady=(0, 6))
        ttk.Label(self.chan_frame, text="(open a stack)").pack()

        f = ttk.LabelFrame(right, text="Current section", padding=6)
        f.pack(fill=tk.X, pady=(0, 6))
        # (the choice is in File > Options; while it is on, this line says so, since an edit then moves other sections as well)
        self.follow_note = ttk.Label(f, text="Edits also move the following sections (File > Options)", foreground="#b00020")
        self.follow_note.grid(row=0, column=0, columnspan=4, sticky="w", pady=(0, 4))
        self.follow_note.grid_remove()
        self.var_follow.trace_add("write", lambda *_: self.follow_note.grid() if self.var_follow.get() else self.follow_note.grid_remove())
        # (the section's name: asks for no width of its own (width 1), so a long name can't widen the panel as the sections go by;
        # it is shortened in the middle to the width there is (fit_section_label), the whole name in its tooltip)
        self.section_full = "-"
        self.label_section = ttk.Label(f, text="-", font=("Segoe UI", 10, "bold"), width=1)
        self.label_section.grid(row=1, column=0, columnspan=4, sticky="we")
        self.label_section.bind("<Configure>", lambda e: self.fit_section_label(), add="+")
        Tooltip(self.label_section, lambda: self.section_full, wraplength=500)
        for r, (text, var) in enumerate((("Rotation (deg, clockwise)", self.var_rot), ("Shift x (um)", self.var_dx),
                                         ("Shift y (um)", self.var_dy)), start=2):
            ttk.Label(f, text=text).grid(row=r, column=0, sticky="e", pady=1)
            e = ttk.Entry(f, textvariable=var, width=10)
            e.grid(row=r, column=1, columnspan=2, sticky="w", padx=4)
            e.bind("<Return>", lambda ev: self.apply_entries())
        ab = ttk.Frame(f)   # Apply and Undo share the height the Apply button had alone
        ab.grid(row=2, column=3, rowspan=3, sticky="ns")
        ttk.Button(ab, text="Apply", command=self.apply_entries).pack(fill=tk.BOTH, expand=True)
        undo = ttk.Button(ab, text="Undo", command=self.do_undo)
        undo.pack(fill=tk.BOTH, expand=True)
        Tooltip(undo, UNDO_TIP)
        redo = ttk.Button(ab, text="Redo", command=self.do_redo)
        redo.pack(fill=tk.BOTH, expand=True)
        Tooltip(redo, REDO_TIP)
        bf = ttk.Frame(f)
        bf.grid(row=5, column=0, columnspan=4, pady=(6, 0))
        for text, deg in (("-1°", -1), ("-0.1°", -0.1), ("+0.1°", 0.1), ("+1°", 1)):   # (+ is clockwise)
            ttk.Button(bf, text=text, width=6, command=lambda d=deg: self.rotate_by(-d)).pack(side=tk.LEFT)
        bf2 = ttk.Frame(f)
        bf2.grid(row=6, column=0, columnspan=4, pady=(4, 0))
        ttk.Button(bf2, text="Flip left-right (F)", command=self.flip).pack(side=tk.LEFT, padx=2)
        reset_button = ttk.Button(bf2, text="Reset", command=self.reset_section)
        reset_button.pack(side=tk.LEFT, padx=2)
        Tooltip(reset_button, "Removes this section's rotation, shift and flip, so it goes back to its original alignment: the one NeuroInfo "
                              "gave it (recovered from its case file and reconstruction .xml), or, for sections made from slide scans in "
                              "steps 1-3, the unrotated placement at the middle of the canvas. If the file you opened was exported from here "
                              "with edits, this goes back past them too. It does not change the outline. "
                              "Undo brings the edits back.", wraplength=320)
        # (wrapped, so that a long note cannot widen the panel at the expense of the picture)
        self.label_detail = ttk.Label(f, text="", foreground="gray30", justify=tk.LEFT,
                                      wraplength=round(250 * self.root.winfo_fpixels("1i") / 96))
        self.label_detail.grid(row=7, column=0, columnspan=4, sticky="w", pady=(6, 0))

        self.pieces.build(right)

        f = ttk.LabelFrame(right, text="Compare with", padding=6)
        f.pack(fill=tk.X, pady=(0, 6))
        for text, val in (("Previous section", "previous"), ("Next section", "next"), ("Nothing", "none")):
            ttk.Radiobutton(f, text=text, value=val, variable=self.var_ref,
                            command=self.redraw).pack(anchor="w")
        self.mode_frame = ttk.Frame(f)   # the blending modes: this in true colours over the other in grey, Blend, or Overlay (red and grey)
        ttk.Separator(self.mode_frame).pack(fill=tk.X, pady=4)
        ttk.Radiobutton(self.mode_frame, text="Overlay (this = true color, other = grey)", value="color_grey", variable=self.var_mode,
                        command=self.redraw).pack(anchor="w")
        ttk.Radiobutton(self.mode_frame, text="Blend (true colors)", value="blend", variable=self.var_mode,
                        command=self.redraw).pack(anchor="w")
        ttk.Radiobutton(self.mode_frame, text=f"Overlay (this = {OVERLAY_THIS_NAME}, other = {OVERLAY_OTHER_NAME})", value="overlay",
                        variable=self.var_mode, command=self.redraw).pack(anchor="w")
        self.label_opacity = ttk.Label(f, text="Opacity of this section")
        self.label_opacity.pack(anchor="w", pady=(4, 0))
        self.mode_frame.pack(fill=tk.X, before=self.label_opacity)
        ttk.Scale(f, from_=0, to=1, variable=self.var_opacity,
                  command=lambda v: self.redraw()).pack(fill=tk.X)

        f = self.export_frame = ttk.LabelFrame(right, text="Export settings", padding=6)
        f.pack(fill=tk.X, pady=(0, 6))
        # (the quality choice is for advanced mode only; the default is the sensible one. Whether unchanged sections are rendered again
        # is in the File > Options menu)
        self.export_advanced = [
            ttk.Label(f, text="Quality (dB, max ~96)"),   # 16-bit frames: nothing above ~96 dB changes the file
            ttk.Entry(f, textvariable=self.var_quality, width=6)]
        self.export_advanced[0].grid(row=0, column=0, sticky="e")
        self.export_advanced[1].grid(row=0, column=1, sticky="w", padx=4)
        ttk.Label(f, text="Distance between sections (\u00b5m)").grid(row=2, column=0, sticky="e", pady=(4, 0))
        self.spacing_entry = ttk.Entry(f, textvariable=self.var_spacing, width=6)
        self.spacing_entry.grid(row=2, column=1, sticky="w", padx=4, pady=(4, 0))
        Tooltip(self.spacing_entry, "The distance between neighbouring sections (\u00b5m), written into the JPX. For a stack that is "
                "a JPX already, a new value (Enter, or click elsewhere) changes it in the JPX at once, after asking, and keeps "
                "Step 6's atlas alignment where it is (as Tools > Change the distance between sections...).")
        self.spacing_entry.bind("<Return>", lambda e: self.commit_spacing())
        self.spacing_entry.bind("<FocusOut>", lambda e: self.commit_spacing())
        self.fit_row = ttk.Frame(f)    # (only for a stack made in memory: one opened from a JPX keeps its canvas)
        ttk.Checkbutton(self.fit_row, text="Fit the canvas to the sections, margin", variable=self.var_fit).pack(side=tk.LEFT)
        ttk.Entry(self.fit_row, textvariable=self.var_margin, width=4).pack(side=tk.LEFT, padx=3)
        ttk.Label(self.fit_row, text="%").pack(side=tk.LEFT)
        self.fit_row.grid(row=3, column=0, columnspan=2, sticky="w", pady=(4, 0))
        self.fit_row.grid_remove()
        self.half_row = ttk.Checkbutton(f, text="Half resolution", variable=self.var_half)     # (its pixel size is added: show_stack)
        self.half_row.grid(row=4, column=0, columnspan=2, sticky="w", pady=(4, 0))
        self.half_row.grid_remove()
        Tooltip(self.half_row, "Write the JPX with pixels twice as large, each the average of 2 x 2 of the images': a quarter of the size, and "
                "quicker. Needed for very big images (the JPX can't hold a section over 4 GB). The alignment is the same, and the images "
                "themselves are not changed.")

        self.apply_advanced_mode()   # (all the widgets it shows or hides exist now)

        help_text = ("drag: move (outside the outline: rotate)\nShift/right-drag: rotate\n"
                     "Ctrl/middle-drag: pan   wheel: zoom\n"
                     "arrows: nudge (image focused)  [ ]: rotate  F: flip\n"
                     "PgUp/PgDn: section   Home: fit view")
        ttk.Label(right, text=help_text, foreground="gray30", justify=tk.LEFT).pack(anchor="w")

    def build_channel_controls(self):
        for w in self.chan_frame.winfo_children():
            w.destroy()
        self.chan_vars = []
        self.level_scales = []
        self.chan_frame.columnconfigure(2, weight=1)
        # buttons above the sliders that set the black and white points of all the channels at once
        bar = ttk.Frame(self.chan_frame)
        bar.grid(row=0, column=0, columnspan=3, sticky="ew", pady=(0, 6))
        for c in range(3):
            bar.columnconfigure(c, weight=1, uniform="levelbtn")
        for c, (text, how, tip) in enumerate((
                ("Auto1", "current", "Set each channel's black point to the 1st percentile and its white point to the 99.7th percentile of "
                                     "the pixel values (ignoring empty pixels) in the current section only."),
                ("Auto2", "all", "The same, but the percentiles are taken over all the sections whose pictures have loaded."),
                ("Full", "full", "Full scale: set every channel's black point to 0 and its white point to the top of the file's range "
                                 "(65535 for 16-bit pixel values, 255 for 8-bit). No analysis of the pictures."))):
            b = ttk.Button(bar, text=text, command=lambda how=how: self.set_levels(how))
            b.grid(row=0, column=c, sticky="ew", padx=(0 if c == 0 else 2, 0))
            Tooltip(b, tip)
        for i, ch in enumerate(self.stack.channel_info):
            lo, hi = self.levels[i]
            vis = tk.BooleanVar(self.root, True)
            vlo = tk.DoubleVar(self.root, lo)
            vhi = tk.DoubleVar(self.root, hi)
            self.chan_vars.append((vis, vlo, vhi))
            hexcol = "#%02x%02x%02x" % tuple(ch.color)
            # One grid for all the channels, so that the squares and the sliders line up whatever the names' widths: each channel
            # has two rows, the square (with the channel's name under it) at the left and the two sliders beside it.
            row = self.chan_frame
            row.columnconfigure(2, weight=1)
            sq_col = ttk.Frame(row)
            sq_col.grid(row=1 + 2 * i, column=0, rowspan=2, sticky="nw", padx=(0, 4), pady=(4 if i else 0, 0))
            # The colored square is the show/hide checkbox: while the channel is shown, two thin lines join its opposite corners
            # (black, or white on a very dark color so that they can be seen); while it is hidden the square goes grey and has no lines.
            dark = 0.299 * ch.color[0] + 0.587 * ch.color[1] + 0.114 * ch.color[2] < 60
            size = round(22 * self.root.winfo_fpixels("1i") / 96)
            square = tk.Canvas(sq_col, width=size, height=size, bg=hexcol, cursor="hand2", highlightthickness=1,
                               highlightbackground="gray40")
            square.pack(anchor="w")

            def toggle(event=None, vis=vis):
                vis.set(not vis.get())
                self.redraw()

            def show_x(*_, vis=vis, square=square, size=size, line="white" if dark else "black", hexcol=hexcol):
                square.delete("x")
                square.configure(bg=hexcol if vis.get() else "#8c8c8c")   # (a channel that is off goes grey)
                if vis.get():
                    m = 1   # (the lines run from corner to corner of the square, inside its 1-pixel border)
                    square.create_line(m, m, size, size, fill=line, tags="x")
                    square.create_line(m, size, size, m, fill=line, tags="x")

            vis.trace_add("write", show_x)
            show_x()
            square.bind("<Button-1>", toggle)
            Tooltip(square, "Show / hide this channel")
            name = ttk.Label(sq_col, text=ch.name, cursor="hand2")
            name.pack(anchor="w")
            name.bind("<Button-1>", toggle)
            for r, (text, var) in enumerate((("black", vlo), ("white", vhi))):
                pad = (4 if i and r == 0 else 0, 0)
                ttk.Label(row, text=text).grid(row=1 + 2 * i + r, column=1, sticky="w", padx=(0, 4), pady=pad)
                sc = ttk.Scale(row, from_=0, to=self.max_level, variable=var, command=lambda v: self.redraw())
                sc.grid(row=1 + 2 * i + r, column=2, sticky="ew", pady=pad)
                self.level_scales.append(sc)

    # ---------------------------------------------------------------- busy cursor

    @property
    def busy(self):
        """Something is running that rules out editing: an export. (The section images load in the background, while one edits.)"""
        return self._busy

    @busy.setter
    def busy(self, value):
        self._busy = value

    def apply_advanced_mode(self):
        """Show the features meant for experienced users only in advanced mode (and use the plain ones otherwise)."""
        if self.var_advanced.get():
            for w in self.export_advanced:
                w.grid()
        else:
            # what is hidden goes back to its default, so nothing unseen keeps affecting the picture or the export
            for w in self.export_advanced:
                w.grid_remove()
            self.var_quality.set(f"{ns.DEFAULT_QUALITY_DB:g}")

    def advanced_option_changed(self):
        save_settings(advanced_mode=bool(self.var_advanced.get()))
        self.apply_advanced_mode()
        if self.stack:
            self.redraw()

    def update_cursor(self):
        """The hourglass over the whole window (the image canvas has a cursor of its own, so it is set too) while a stack is
        opening, its section images are loading or an export is running; the normal cursors otherwise."""
        busy = self.opening or self.busy
        self.root.config(cursor="watch" if busy else "")
        self.canvas_cursor_now = None
        self.canvas.config(cursor="watch" if busy else self.canvas_cursor())
        self.canvas_cursor_now = None if busy else self.canvas.cget("cursor")

    def canvas_cursor(self):
        """The cursor for the image for the current state: Shift and Ctrl show what they change (rotating, panning); with an
        outline selected a drag no longer moves the section, so the cursor is a crosshair (selection box) or, over the
        outline, a hand (a vertex) or a plus (a line, where a double-click adds a vertex)."""
        if getattr(self, "midline_pick", False):
            return "sb_h_double_arrow"  # (Edit > Shift all sections across: a click picks the midline)
        if self.redrawing() and not self.mod_shift and not self.mod_ctrl:
            return "hand2"
        if self.pieces.active():
            return CURSOR_PAN if self.mod_ctrl else self.pieces.cursor()
        if self.mod_shift:
            return CURSOR_ROTATE
        if self.mod_ctrl:
            return CURSOR_PAN
        if self.hover is not None:
            return CURSOR_ADD if self.hover[0] == "edge" else CURSOR_GRAB
        if self.sel_outline:
            return CURSOR_SELECT
        if self.outside:                # (a plain drag outside the outline rotates: fewer trips to the Shift key)
            return CURSOR_ROTATE
        return CURSOR_MOVE

    def refresh_canvas_cursor(self):
        """Set the image's cursor to match the state (nothing is done while the hourglass is showing, or when it is already right)."""
        if self.opening or self.busy:
            return
        self.update_hint()
        name = self.canvas_cursor()
        if name != self.canvas_cursor_now:
            self.canvas_cursor_now = name
            self.canvas.config(cursor=name)

    # The mouse hints in the status bar while the pointer is over the image (hint_text below: edit the wording there), each
    # followed by this (the keys that work wherever the pointer is). The panel at the right lists all the keys (help_text).
    HINT_KEYS = "Arrows: nudge  ·  PgUp/PgDn: previous/next section"

    def hint_text(self):
        """What the pointer is over on the image and what can be done there ("" when not over the image or no stack)."""
        if not self.stack or not self.pointer_in_canvas or self.busy:
            return ""
        if self.redrawing():
            return "Click a region to take it into the new outline, or leave it out  ·  Drag: pans  ·  Esc: cancel"
        if self.pieces.active():
            return self.pieces.hint()
        if self.pieces.parts() is not None and not (self.mod_shift or self.mod_ctrl or self.sel_outline or self.hover is not None):
            return ("Click a part of the outline to select it  ·  Drag: moves the whole section" if self.pieces.parts()["sel"] is None else
                    "Click the red outline to edit its points  ·  DEL takes the red part out of the outline  ·  Edit pieces: to move it  ·  Esc: deselect")
        if self.mod_shift:
            text = ("Click without dragging to add this to the selection (two lines: Split outline cuts through them); drag to rotate the section"
                    if self.sel_outline and self.hover is not None else "Drag to rotate the section")
        elif self.mod_ctrl:
            text = "Drag to pan the view"
        elif self.hover is not None:
            n = len(self.drag_set(self.hover))
            what = f"the {n} highlighted points" if n > 2 else "this line" if self.hover[0] == "edge" else "this point"
            if self.hover[0] == "vertex":
                text = (f"Drag to move {what}; DEL deletes the selected points" if self.sel_outline else
                        "Click to select this point, or drag it")
            else:
                text = (f"Click to select this line (Shift-click: one more), drag to move {what}; double-click to add a point"
                        if self.sel_outline else
                        "Click to select the outline, or drag this line; double-click to add a point")
        elif self.sel_outline:
            text = "Drag a box to select several points, then drag any of them to move them all; click empty space to deselect"
        elif self.outside:
            text = "Drag to rotate the section (outside its outline)  ·  Click the outline to edit it"
        else:
            text = "Drag to move the section  ·  Click the outline to edit it"
        return f"{text}    ·    {self.HINT_KEYS}"

    def update_hint(self):
        """Show the hint in the status bar in place of the status text (and bring the status text back when there is none)."""
        text = self.hint_text()
        self.var_hint.set(text)
        if text and not self.hint_label.winfo_ismapped():
            self.status_label.pack_forget()
            self.hint_label.pack(side=tk.TOP, fill=tk.X)
        elif not text and self.hint_label.winfo_ismapped():
            self.hint_label.pack_forget()
            self.status_label.pack(side=tk.TOP, fill=tk.X)

    def modifier_lost(self):
        """The window lost the keyboard focus: any key released elsewhere is not seen, so forget Shift and Ctrl."""
        if self.mod_shift or self.mod_ctrl:
            self.mod_shift = self.mod_ctrl = False
            self.refresh_canvas_cursor()

    def modifier_key(self, event, down):
        """Shift or Ctrl pressed or released (the pointer need not move for the cursor to change)."""
        if event.keysym.startswith("Shift"):
            self.mod_shift = down
        else:
            self.mod_ctrl = down
        self.refresh_canvas_cursor()

    # ---------------------------------------------------------------- opening

    # ---------------------------------------------------------------- the project file

    def stack_signature(self):
        """Something that changes when anything the project file keeps does: each section's edit, outline, pivot and source, in order."""
        st = self.stack
        if st is None:
            return None
        return (len(st.sections), st.z_spacing_um, tuple(
            (s.frame, s.czi_assumed, s.czi_origin, s.name, s.source_path, tuple(asdict(s.edit).values()), len(s.case_points), round(float(s.case_points.sum()), 3),
             round(float(s.pivot_src.sum()), 3), round(float(s.t.sum()), 3), ns.pieces_key(s.pieces)) for s in st.sections))

    def update_spacing_entry(self):
        """(The field was read-only for a JPX once; it is always editable now: commit_spacing.)"""
        if getattr(self, "spacing_entry", None) is not None:
            self.spacing_entry.config(state="normal")

    def _spacing_is_jpx(self):
        st = getattr(self, "stack", None)
        return st is not None and bool(st.jpx_path) and os.path.isfile(st.jpx_path)

    def on_spacing(self):
        """The distance between sections typed here is the stack's at once (and so the project's, at the next autosave), not only
        the JPX's at export: step 3 may have left it blank for this. A blank or bad entry changes nothing. For a stack that is a
        JPX, nothing happens while typing: commit_spacing, on Enter or leaving the field, changes the JPX and Step 6's work."""
        try:
            spacing = float(self.var_spacing.get())
        except ValueError:
            return
        if spacing > 0 and getattr(self, "stack", None) is not None and not self._spacing_is_jpx():
            self.stack.z_spacing_um = spacing

    def commit_spacing(self):
        """Enter in the distance field, or leaving it: for a stack that is a JPX, a new value is put into the JPX, the project
        and Step 6's work (atlas_step5.change_spacing, which asks first); refused or canceled, the field shows the distance
        the stack has again."""
        if getattr(self, "committing_spacing", False) or not self._spacing_is_jpx():
            return
        old = float(self.stack.z_spacing_um or 0.0)
        try:
            new = float(self.var_spacing.get())
        except ValueError:
            new = 0.0
        if new > 0 and abs(new - old) < 1e-9:
            return
        self.committing_spacing = True              # (the dialogs take the focus away from the field: not asked twice)
        try:
            if new <= 0 or not atlas_step5.change_spacing(self, new):
                self.var_spacing.set(f"{old:g}" if old > 0 else "")
        finally:
            self.committing_spacing = False

    def end_saving(self, wait):
        """The autosave's write in the background, once it is done (waited for, or not): noted as saved, or why not said (it is tried again
        at the next autosave). False if it is still going on."""
        if self.saving is None:
            return True
        write, sig = self.saving
        if not wait and not write.done:
            return False
        write.wait()
        self.saving = None
        if write.error is not None:
            self.save_failed(write.error)
        elif write.path == self.project_path:
            self.saved_sig = sig
        return True

    def save_failed(self, e):
        self.var_status.set(f"Couldn't save the project file: {e}")
        if _crash_file is not None:     # (caught, so not recorded by itself: kept, to tell later what went wrong)
            try:
                import traceback
                _crash_file.write(f"--- {time.strftime('%H:%M:%S')} couldn't save the project file {self.project_path} ---\n"
                                  + "".join(traceback.format_exception(e)))
            except Exception:
                pass

    def save_project_state(self, force=False, background=False):
        """Write the stack's alignment into the project file it came from (nothing if it did not come from one). True if the file
        holds the current state afterwards. background (autosave): the file is written by a thread, and this returns at once: on a busy
        server the window was frozen for most of a minute (user, 2026-12-30)."""
        if not self.end_saving(wait=not background):
            return False
        if not self.project_path or self.stack is None:
            return True
        sig = self.stack_signature()
        if not force and sig == self.saved_sig:
            return True
        try:
            proj = self.project_obj or sp.Project.load(self.project_path)
            if proj.is_jpx:
                proj.jpx_order = [s.frame for s in self.stack.sections]       # (the order made here is the project's now)
            else:
                # Outlines edited here are the project's outlines now, so step 1 shows them; and the order of the sections here (a placeholder
                # inserted, sections moved or deleted) is the project's order, so step 3 shows it. This window still stands for the project.
                changed = bool(sp.write_back_outlines(proj, self.stack))
                new_order = sp.order_from_stack(proj, self.stack)
                if new_order is not None and [tuple(e) for e in new_order] != [tuple(e) for e in (proj.order or proj.default_order())]:
                    proj.order = new_order
                    changed = True
                    self.root.after_idle(self.warn_order_vs_step6)
                if changed and self.reuse_info is not None:
                    self.reuse_info = sp.reuse_info(proj, self.stack)
            if self.stack.z_spacing_um > 0:
                proj.z_spacing_um = self.stack.z_spacing_um          # (entered here, or in step 3)
            proj.alignment = ns.stack_json(ns.full_resolution(self.stack), self.project_path)      # (the JPX may be at half resolution)
            proj.alignment_key = proj.fingerprint()
            write = proj.save(self.project_path, background=background)
            self.project_obj = proj
            if background:
                self.saving = (write, sig)
                return False
            self.saved_sig = sig
            return True
        except Exception as e:
            self.save_failed(e)
            return False

    def project_renamed(self, old, new):
        """A project file was renamed (section_project.rename_project): if it is the one open here (also while this window is
        hidden, step 3 showing), it is saved under the new name."""
        if self.project_path and os.path.normcase(self.project_path) == os.path.normcase(old):
            self.project_path = new
            if self.project_obj is not None:
                self.project_obj.path = new
            self.root.title(self.root.title().replace(os.path.basename(old), os.path.basename(new)))

    def autosave_tick(self):
        if not self.busy and not self.opening and not self.hidden:
            self.save_project_state(background=True)
        self.timer("autosave", 2000, self.autosave_tick)

    def timer(self, name, ms, fn):
        self.timer_ids[name] = self.root.after(ms, fn)

    def confirm_discard(self):
        if self.project_path and self.save_project_state():
            return True      # (what was done is in the project file: nothing to lose)
        if self.stack is not None and self.stack.changed:
            return messagebox.askyesno("Unsaved changes",
                                       "Some sections have changes that haven't been exported.\n"
                                       "Discard them?", parent=self.root)
        return True

    def fill_recent_menu(self):
        """The recently opened stacks as menu entries (newest first), then a way to clear the list."""
        menu = self.recent_menu
        menu.delete(0, tk.END)
        recent = load_recent()
        for n, path in enumerate(recent):
            folder = os.path.basename(os.path.dirname(path.rstrip("/\\")))
            label = f"{n + 1}  {os.path.basename(path)}" + (f"   ({folder})" if folder else "")
            menu.add_command(label=label, command=lambda p=path: self.open_recent(p))
        if not recent:
            menu.add_command(label="(no recent files)", state="disabled")
        else:
            menu.add_separator()
            menu.add_command(label="Clear list", command=clear_recent)

    def open_recent(self, path):
        if self.busy or self.opening or not self.confirm_discard():
            return
        if not os.path.exists(path):
            messagebox.showerror("Can't open", f"This file or folder no longer exists:\n{path}", parent=self.root)
            return
        self.open_path(path)

    def enable_file_drop(self, widget):
        """Let a .jpx or a section project be dragged from Windows Explorer onto `widget` (the list of sections) to open it, as Open does. Needs
        tkinterdnd2 (installed if it is missing); without it the list does not take drops and Open still works."""
        try:
            try:
                from tkinterdnd2 import DND_FILES, TkinterDnD
            except ImportError:
                ns.ensure_packages({"tkinterdnd2": "tkinterdnd2"}, exit_on_failure=False)
                from tkinterdnd2 import DND_FILES, TkinterDnD
            TkinterDnD._require(self.root)
            widget.drop_target_register(DND_FILES)
            widget.dnd_bind("<<Drop>>", self.files_dropped)
            self.can_drop = True
        except Exception as e:
            self.can_drop = False
            print(f"Dragging files onto the list is not available ({e}); use Open instead.", flush=True)

    def files_dropped(self, event):
        """A file dropped on the list of sections: a JPX or a section project is opened (after the usual question about unsaved work); only one
        can be, so with several the first is opened and the rest are named."""
        dropped = [os.path.normpath(p) for p in self.root.tk.splitlist(event.data)]
        usable = [p for p in dropped if os.path.isfile(p) and (sp.is_jpx(p) or sp.is_project_path(p))]
        if not usable:
            messagebox.showinfo("Can't open", "Only a .jpx stack or a section project (" + sp.PROJECT_SUFFIX + ") can be opened here:"
                                + "\n\n" + "\n".join(os.path.basename(p) or p for p in dropped[:8]), parent=self.root)
            return event.action
        if self.busy or self.opening:
            self.var_status.set("Busy: drop the file again when this is finished.")
            return event.action
        if len(usable) > 1:
            messagebox.showinfo("One file at a time", "Only one file can be open at a time. Opening " + os.path.basename(usable[0]) + "; not opened:"
                                + "\n\n" + "\n".join(os.path.basename(p) for p in usable[1:8]), parent=self.root)
        self.root.after(10, lambda: self.open_dropped(usable[0]))        # (after the drop is over: the questions that may follow need the window free)
        return event.action

    def open_dropped(self, path):
        if self.busy or self.opening or not self.confirm_discard():
            return
        self.open_path(path)

    def open_dialog(self):
        if self.busy or self.opening or not self.confirm_discard():
            return
        path = self.ask_stack()
        if path:
            self.open_path(path)

    def ask_stack(self):
        """The two-panel open dialog of the other steps (open_file_dialog): the recent stacks and section projects (the File >
        Recent list), or one browsed for, typed or dragged in. Returns the path, or None."""
        from open_file_dialog import ask_open_file
        norm = lambda p: os.path.normcase(os.path.abspath(p))

        def details(path):
            now = sp.resolve_recent_project(path)          # (a project renamed in its folder: found again, the list changed to it)
            return {"kind": "Section project" if sp.is_project_path(now) else "JPX stack",
                    "when": time.strftime("%Y-%m-%d %H:%M", time.localtime(os.path.getmtime(now))),
                    **({"moved_to": now} if now != path else {})}

        def forget(path):
            save_settings(recent=[p for p in load_recent() if norm(p) != norm(path)])

        while True:
            result = ask_open_file(
                self.root, load_recent(), title="Open a reconstruction: a JPX stack or a section project", noun="stack",
                filetypes=[("JPX stacks and section projects", "*.jpx *" + sp.PROJECT_SUFFIX + " *" + sp.OLD_PROJECT_SUFFIX), ("JPX stacks", "*.jpx"),
                           ("Section projects (from the step that finds the sections)", "*" + sp.PROJECT_SUFFIX + " *" + sp.OLD_PROJECT_SUFFIX),
                           ("All files", "*.*")],
                columns=[("name", "Stack or project", 280, "w", True), ("kind", "Kind", 120, "w", False),
                         ("folder", "Folder", 380, "w", True), ("when", "Modified", 150, "w", False)],
                details=details, on_rename=sp.rename_project, rename_ending=sp.project_ending,
                on_remove=forget, drop=getattr(self, "can_drop", False),
                initial_dir=self.stack.folder if self.stack else None)
            if not result:
                return None
            path, from_list = result
            if os.path.exists(path):
                return path
            messagebox.showerror("Can't open", f"This {'no longer exists' if from_list else 'was not found'}:\n{path}", parent=self.root)
            if from_list:
                forget(path)

    def locate_file(self, kind, expected, folder, candidates, reason="missing", default=None, notes=None):
        """Ask which NeuroInfo file to use (see neuroinfo_dialogs.locate_file). Returns the path, or None if the user declines."""
        return neuroinfo_dialogs.locate_file(self.root, kind, expected, folder, candidates, reason, default, notes)

    def open_project(self, path):
        """A section project (step 1 of the workflow): its sections become an in-memory stack, rendered from the slide scans."""
        self.opening = True
        self.update_cursor()
        self.root.update()
        try:
            project = sp.Project.load(path)
            missing = [s.path for s in project.slides if not os.path.isfile(s.path)]
            if missing:
                raise FileNotFoundError("These slide scans weren't found:\n\n" + "\n".join(missing[:6]))
            stack = sp.open_jpx_stack(project, locate=self.locate_file) if project.is_jpx else sp.build_stack(project)
            self.pending_project = project
        except Exception as e:
            self.opening = False
            self.update_cursor()
            messagebox.showerror("Can't open", str(e), parent=self.root)
            return
        self.opening = False
        self.update_cursor()
        self.open_seconds = 0.0
        self.show_stack(stack, path)

    def open_path(self, path, read_only=False):
        """Open a JPX (or a section project; `read_only`: the JPX with no alignment data, to look at). A JPX's NeuroInfo files are read in a thread, so that the window stays alive and can say
        what is happening (a big stack takes some seconds to read); a dialog asking for one of those files is made by the window itself."""
        if sp.is_project_path(path):
            return self.open_project(path)
        self.opening = True
        self.update_cursor()
        self.var_status.set("Preparing for load...")
        self.root.update()
        t_open = time.time()

        def ask(*args, **kwargs):
            """locate_file for the thread: the dialog is made, and waited for, by the window's own thread."""
            done, answer = threading.Event(), {}

            def run():
                try:
                    answer["value"] = self.locate_file(*args, **kwargs)
                except BaseException as e:
                    answer["error"] = e
                done.set()

            self.msgs.put(("call", run))
            done.wait()
            if "error" in answer:
                raise answer["error"]
            return answer["value"]

        def work():
            try:
                stack = ns.open_stack(path, locate=ask, read_only=read_only)
            except BaseException as e:
                self.msgs.put(("opened", (path, None, e, t_open)))
            else:
                self.msgs.put(("opened", (path, stack, None, t_open)))

        threading.Thread(target=work, daemon=True).start()

    def opened(self, path, stack, error, t_open):
        """The NeuroInfo files of a JPX have been read (or not): the questions that can come before the stack is shown."""
        self.open_seconds = time.time() - t_open   # (includes any dialog asking for the NeuroInfo files)
        self.opening = False
        self.update_cursor()
        if isinstance(error, ns.NoAlignmentData):         # (a file it needs was not found or not chosen: it can still be looked at)
            self.var_status.set("")
            if messagebox.askyesno("Open read-only?", str(error) + "\n\nOpen the JPX read-only, with its pictures but no alignment? "
                                   "Nothing in it can then be edited or exported.", parent=self.root):
                self.open_path(path, read_only=True)
            return
        if error is not None:
            self.var_status.set("")
            messagebox.showerror("Can't open", str(error) or type(error).__name__, parent=self.root)
            return
        missing = [s.name for s in stack.sections if not s.source_path and not s.placeholder] if not stack.read_only else []
        if missing:
            if not messagebox.askokcancel(
                    "Source images not found",
                    "These section images weren't found, so they can't be shown or re-rendered "
                    "(their current images in the JPX are kept as they are):\n\n" + "\n".join(missing)
                    + "\n\nOK opens the stack anyway; Cancel doesn't open it.",
                    icon="warning", parent=self.root):
                self.var_status.set("")
                return
        if stack.source_pixel_um and abs(stack.source_pixel_um / stack.pixel_um - 1) > 0.01:
            answer = messagebox.askyesnocancel(
                    "Pixel size doesn't match the source images",
                    f"This reconstruction is labelled with a pixel size of {stack.pixel_um:g} um, "
                    f"but its source images have {stack.source_pixel_um:g} um (from CaseFile.H5).\n\n"
                    f"Correct the pixel size to {stack.source_pixel_um:g} um?\n\n"
                    "If Yes, the next "
                    "export writes the corrected pixel size into the JPX's metadata. reconstruction.xml is not changed.",
                    icon="warning", parent=self.root)
            if answer is None:   # Cancel: don't open the stack at all
                self.var_status.set("")
                return
            if answer:
                stack.apply_pixel_size(stack.source_pixel_um)
        def other_format(s):
            return bool(s.source_path) and not s.renderable and not s.source_path.lower().endswith(".czi")
        unreadable = sorted({os.path.basename(s.source_path) for s in stack.sections if other_format(s)})
        if unreadable:
            messagebox.showinfo(
                "Source images this tool can't read",
                f"{sum(1 for s in stack.sections if other_format(s))} of the {len(stack.sections)} sections "
                "come from source images that are not JPEG 2000, JPEG, PNG, TIFF or Zeiss .czi files:\n\n"
                + "\n".join(unreadable[:6]) + ("\n..." if len(unreadable) > 6 else "")
                + "\n\nFor those sections the picture is the JPX's own frame, their alignment can't be edited here, and "
                "their outlines can. Exporting copies their frames unchanged.", parent=self.root)
        czi_online = sorted({s.source_path for s in stack.sections
                             if s.source_path.lower().endswith(".czi") and ns.is_online_only(s.source_path)})
        if czi_online and not messagebox.askyesno(
                "Download from OneDrive?",
                f"{len(czi_online)} slide scan(s) ({human_gb(sum(os.path.getsize(p) for p in czi_online))}) are online-only in "
                "OneDrive and must be downloaded to show and re-render their sections. Continue?", parent=self.root):
            self.var_status.set("")
            return
        need = [s for s in stack.sections if s.renderable and not preview_is_cached(s.source_path)]
        online = [s for s in need if any(ns.is_online_only(f) for f in source_files(s))]
        if online:
            size = sum(os.path.getsize(f) for s in online for f in source_files(s) if ns.is_online_only(f))
            if not messagebox.askyesno(
                    "Download from OneDrive?",
                    f"{len(online)} section image(s) ({human_gb(size)}) are online-only in OneDrive and "
                    "must be downloaded to build previews. Continue?", parent=self.root):
                self.var_status.set("")
                return
        self.show_stack(stack, path)

    def show_stack(self, stack, path=None):
        """Make `stack` the one being edited. `path` is the file it came from: a JPX, or a section project (the stack is then in
        memory only, and its first export writes a new JPX). With no path the stack is in memory with nothing behind it."""
        self.stack = stack
        self.level_preview = None            # (the leveling window was for the stack before: it closes itself)
        self.previews = {}
        self.frame_previews = set()
        self.locating_done = False
        self.thumbs = {}
        self.thumb_photos = {}
        self.draw_thumbnail()
        self.undo, self.redo = [], []
        self.sel_outline, self.sel_vertices, self.odrag = False, set(), None
        self.cur = 0
        self.view = None
        self.max_level = float((1 << min(max(stack.bit_depth, 1), 16)) - 1)      # the top of the brightness range: 255 for an 8-bit JPX, 65535 for 16
        self.peak_seen = 0                                                        # (until a picture shows fewer bits: update_level_top)
        self.levels = [[0.0, self.max_level] for _ in range(stack.channels)]
        self.levels_set = False
        self.auto2_pending = False
        self.build_channel_controls()
        self.var_spacing.set(f"{stack.z_spacing_um:g}" if stack.z_spacing_um > 0 else "")
        self.update_spacing_entry()
        if stack.jpx_path:
            self.fit_row.grid_remove()
        else:
            self.fit_row.grid()
        self.var_half.set(False)
        if ns.can_halve(stack):
            self.half_row.config(text=f"Half resolution ({stack.pixel_um * 2:.4g} \u00b5m per pixel)")
            self.half_row.grid()
        else:
            self.half_row.grid_remove()
        # (a stack is shown with a .json only when it was made from a section project: its file, even when its name lacks the usual
        # ending, as a renamed one may; without this, nothing done here was saved into it, with no word said until the window closed)
        self.project_path = os.path.abspath(path) if path and (sp.is_project_path(path) or path.lower().endswith(".json")) else ""
        self.back_button.state(["!disabled"] if self.project_path else ["disabled"])   # (only a stack from the section loader can go back)
        self.project_obj = getattr(self, "pending_project", None) if self.project_path else None
        self.pending_project = None
        self.saved_sig = self.stack_signature() if (self.project_obj is not None and self.project_obj.alignment) else None
        for label in ("Export JPX...", "Save project now (also done automatically)"):
            self.file_menu.entryconfig(label, state="disabled" if stack.read_only else "normal")
        if stack.read_only:
            self.root.title(f"JPX aligner - {os.path.basename(path or stack.jpx_path)} (read-only: no alignment data)")
        elif stack.jpx_path:
            self.root.title(f"JPX aligner - {os.path.basename(path or stack.jpx_path)}")
        else:
            self.root.title(f"JPX aligner - unsaved project from {len(stack.sections)} sections"
                            + (f" ({os.path.basename(path)})" if path else ""))
        if path:
            add_recent(path)
            if sp.is_project_path(path):
                sp.add_recent_project(path)
        self.refresh_list()
        self.update_controls()
        self.redraw(fit_if_needed=True)
        self.canvas.focus_set()   # so the arrow keys nudge the image right away (click the list to move through sections)
        self.start_preview_loading()

    def start_preview_loading(self):
        stack = self.stack
        todo = list(stack.sections)
        self.progress.config(maximum=max(len(todo), 1), value=0)
        self.loading_previews = bool(todo)
        t_start = time.time()   # (the loading proper: after the questions asked when opening)
        open_seconds = getattr(self, "open_seconds", 0.0)
        first = []
        self.calibrating = any(s.source_path.lower().endswith(".czi") and s.czi_origin is None for s in todo)
        self.locating_done = not self.calibrating
        self.update_cursor()
        self.refresh_list()   # (sections not loaded yet are grey)
        self.update_sections_title()
        # load the current section and its neighbors first
        todo.sort(key=lambda s: abs(s.index - self.cur))

        czi_paths = sorted({s.source_path for s in todo if s.source_path.lower().endswith(".czi")})
        first_scan = todo[0].source_path if todo and todo[0].source_path.lower().endswith(".czi") else None
        if first_scan in czi_paths:
            czi_paths.remove(first_scan)
            czi_paths.insert(0, first_scan)      # (the overview of the current section's scan first: its section is shown before the rest)
        early = getattr(stack, "prelocate", None)         # (the loader may have made some of the pictures already: see start_prelocate)
        marks = {}   # seconds after the start at which each phase of the loading was done, for the "Loaded ..." line
        thumbs_done = threading.Event()
        thumb_ready = {path: threading.Event() for path in czi_paths}      # (each scan's overview picture is made, or could not be)
        if czi_paths:
            max_px = THUMB_MAX_PX   # (large; the picture is scaled to the left pane's width as it is drawn)

            def thumbs():
                ns.lower_thread_priority()
                try:
                    if early is not None and "thumbs_done" in early:
                        # the loader is making the overview pictures (one scan after the other): each is shown as it appears. They are not
                        # made again here, which would only make the two threads wait for each other's scans
                        sent = set()
                        while self.stack is stack:
                            finished = early["thumbs_done"].wait(0.2)
                            for path in czi_paths:
                                made = early["thumbs"].get(path)
                                if made is not None and path not in sent:
                                    sent.add(path)
                                    self.msgs.put(("thumb", (stack, path, made[0], made[1])))
                            if finished:
                                break
                    else:
                        for path in czi_paths:
                            try:
                                made = early["thumbs"].get(path) if early is not None else None
                                img, geometry = made if made is not None else ns.czi_slide_thumbnail(path, max_px)
                            except Exception:
                                thumb_ready[path].set()
                                continue   # (the picture is only a convenience)
                            self.msgs.put(("thumb", (stack, path, img, geometry)))
                            thumb_ready[path].set()
                finally:
                    for event in thumb_ready.values():
                        event.set()
                    thumbs_done.set()
                    marks[f"scan overviews ({len(czi_paths)}) all made after"] = time.time() - t_start

            threading.Thread(target=thumbs, daemon=True).start()
        else:
            thumbs_done.set()

        # (the previews the loader made ahead of time, while the order was being chosen, are used as they are: see start_prelocate)
        posted = set()
        lock = early["lock"] if early is not None else threading.Lock()
        czi_scenes = early["scenes"] if early is not None else {}

        def post(s, pv, is_frame):
            """Hand a section's picture to the window (once), which shows it and un-greys the section."""
            if not is_frame:
                pv = (ns.pick_channels(pv[0], stack), pv[1], pv[2])      # (its source image can have more channels than the stack)
            with lock:
                if s.frame in posted:
                    return
                posted.add(s.frame)
                n = len(posted)
                if not first:
                    first.append(time.time() - t_start)
                    print(f"[aligner load] first section ready {first[0]:.1f} s after the start "
                          f"({'its own frame in the JPX' if is_frame else 'rendered from ' + os.path.basename(s.source_path)})", flush=True)
            try:
                self.level_hist(pv[0], s, pv)   # (ready for the Auto buttons of the display levels, which then need no time)
            except Exception:
                pass
            self.msgs.put(("preview", (stack, s.frame, pv, n, is_frame)))

        def czi_picture(s):
            key = (s.source_path, ns.czi_scene_of(s, stack))
            with lock:
                pv = czi_scenes.get(key)
            if pv is None:
                pv = ns.czi_preview(s, stack, PREVIEW_MAX_PX)
                with lock:
                    czi_scenes[key] = pv
            return pv

        def located(s):
            """A .czi section was just located on its scan: its picture can be shown now, before the others are done."""
            try:
                post(s, czi_picture(s), False)
            except Exception as e:
                self.msgs.put(("status", f"Couldn't read the scan of section {s.index + 1}: {e}"))

        locate_seconds = [0.0]
        verify_wanted = bool(self.var_verify.get())   # (read here: Tk variables are for the main thread only)
        verify_stop = threading.Event()   # (a stack opened later ends the check of this one)
        self.stop_event_verify.set()
        self.stop_event_verify = verify_stop

        def verify():
            """Check, one by one, the sections that were given their scan's origin against their own frames."""
            ns.lower_thread_priority()
            t_v = time.time()
            n_assumed = sum(1 for s in stack.sections if s.czi_assumed)
            try:
                summary = ns.verify_czi_origins(stack, progress=lambda i, n, text: self.msgs.put(("status", text)),
                                                stop=verify_stop)
            except BaseException as e:
                self.check_incomplete = True
                self.verifying = False
                self.msgs.put(("status", f"Couldn't check the section positions: {e}"))
                return
            self.check_incomplete = any(s.czi_assumed for s in stack.sections)    # (e.g. no rasterio: nothing could be checked)
            self.verifying = False
            parts = [f"{summary['checked']} checked in {time.time() - t_v:.0f} s"]
            if summary["corrected"]:
                parts.append(f"{len(summary['corrected'])} had a position of their own (> 3 px from the scan's) and were moved to it: "
                             + ", ".join(f"{n} ({dx:+.1f}, {dy:+.1f} px)" for n, dx, dy in summary["corrected"][:12]))
            if summary["unverified"]:
                parts.append(f"{len(summary['unverified'])} could not be checked (no good match; kept the scan's position): "
                             + ", ".join(str(n) for n in summary["unverified"][:12]))
            print(f"Checked the section positions of {os.path.basename(stack.jpx_path)}: " + "; ".join(parts), flush=True)
            self.msgs.put(("verified", (stack, summary)))

        def start_verify():
            """Start the check of the unchecked positions (once, and only if there are any); True if one is running."""
            nonlocal verify_stop
            if self.verifying:
                return True
            if self.stack is not stack or not any(s.czi_assumed for s in stack.sections):
                return False
            if verify_stop.is_set():     # (stopped for an export that was then not made: this stack is still the current one)
                verify_stop = threading.Event()
                self.stop_event_verify = verify_stop
            self.verifying = True
            threading.Thread(target=verify, daemon=True).start()
            return True

        self.start_verify = start_verify


        def work():
            ns.lower_thread_priority()   # (the window stays responsive while the images load)
            # a slide scan can be read by one thread at a time, and locating, checking and loading its sections keeps it busy for minutes: the
            # overview pictures above the list (a few seconds in all) go first, or they would not appear until those are done with the scan
            # The current section first, before the overview pictures of all the scans (23 scans took 14 s, and every section waited for
            # them): it needs only its own scan, whose overview is read first. Only when the sections already have their positions on
            # the scan (otherwise they must be located first, below). Pictures the loader made ahead of time are used as they are.
            if not self.calibrating and todo and todo[0].renderable and first_scan is not None:
                t_first = time.time()
                try:
                    post(todo[0], czi_picture(todo[0]), False)
                    marks["current section's picture took"] = time.time() - t_first
                except Exception:
                    pass                      # (tried again, with its message, in the loop below)
            if early is None:
                # (with the loader's thread making them, the sections do not wait for the overview pictures: only a convenience)
                # (only the first section's scan is waited for; each other scan waits for its own overview before it is looked at, which is
                # made by then or soon: they are made one after the other, and a scan's overview is read before the sections are, so that the
                # locating of that scan does not keep the picture waiting)
                self.msgs.put(("status", "Preparing for load: reading the slide scan's overview picture..."))
                if first_scan in thumb_ready:
                    thumb_ready[first_scan].wait(30)
                    marks["the first scan's overview"] = time.time() - t_start
            frame_boxes = None
            pre = getattr(stack, "prelocate", None)
            if pre is not None:
                # the loader (step 3) started locating the sections while the order was being chosen: wait for what is left, showing the
                # sections as they are located
                stack.prelocate = None
                self.msgs.put(("status", "Preparing for load: locating the sections on the slide scans (started while you ordered them)..."))
                seen = 0
                n_czi = sum(1 for s in todo if s.source_path.lower().endswith(".czi"))
                while True:
                    finished = pre["calibrated"].wait(0.3)
                    if self.stack is not stack:
                        return
                    while seen < len(pre["located"]):
                        located(pre["located"][seen])
                        seen += 1
                    if finished:
                        break
                    self.msgs.put(("status", "Preparing for load: locating the sections on the slide scans (started while you ordered them)... "
                                   f"{seen} of {n_czi} located" + ("\n" + pre["text"] if pre["text"] else "")))
                self.msgs.put(("czi_ready", (stack, dict(pre["problems"]))))
            elif any(s.source_path.lower().endswith(".czi") and s.czi_origin is None for s in todo):
                self.msgs.put(("status", "Preparing for load: starting the Zeiss .czi reader (installed first if it is missing)..."))
                t_locate = time.time()
                try:
                    problems = ns.calibrate_stack_czi(stack, progress=lambda i, n, text: self.msgs.put(("status", text)),
                                                      on_located=located,
                                                      before_scan=lambda path: thumb_ready[path].wait(30) if path in thumb_ready else None)
                except BaseException as e:   # (a failed install of the reader library, for one)
                    problems = {"the .czi scans": str(e) or type(e).__name__}
                locate_seconds[0] = time.time() - t_locate
                self.msgs.put(("czi_ready", (stack, {k: v for k, v in problems.items() if v})))
            marks["sections located"] = time.time() - t_start
            if verify_wanted:         # (also for a stack made from a saved alignment: a position still unchecked there is checked now)
                start_verify()
            # the .czi sections' pictures: the slide scans in parallel (the sections of one scan one after the other: a scan is read by one thread at
            # a time), those the loader made ahead of time being used as they are
            czi_todo = [s for s in todo if s.renderable and s.source_path.lower().endswith(".czi") and s.frame not in posted]
            if czi_todo:
                if early is not None:
                    early["stop"].set()                  # (this takes over from the loader's thread)
                stop_now = threading.Event()

                def got(s, pv, err):
                    if self.stack is not stack:
                        stop_now.set()
                        return
                    if err is not None:
                        self.msgs.put(("status", f"Couldn't read section {s.index + 1}: {err}"))
                        return
                    self.msgs.put(("status", f"Loading section {s.index + 1} of {len(stack.sections)}..."))
                    post(s, pv, False)

                ns.render_czi_previews(stack, czi_todo, czi_scenes, lock, on_done=got, stop=stop_now, workers=PREVIEW_WORKERS)
            for s in todo:
                if self.stack is not stack:
                    return
                if s.frame in posted:
                    continue
                is_frame = not s.renderable
                try:
                    if not is_frame and s.source_path.lower().endswith(".czi"):
                        self.msgs.put(("status", f"Loading section {s.index + 1} of {len(stack.sections)}..."))
                        pv = czi_picture(s)
                    elif s.placeholder:
                        pv = blank_frame_preview(stack)          # (nothing to read: a blank frame, perhaps not in the JPX yet)
                    elif is_frame:
                        if frame_boxes is None:
                            t_boxes = time.time()
                            frame_boxes = [b for b in ns.read_boxes(stack.jpx_path) if b.kind == b"jp2c"]
                            marks[f"finding the {len(frame_boxes)} frames in the JPX took"] = time.time() - t_boxes
                        self.msgs.put(("status", f"Loading section {s.index + 1} of {len(stack.sections)}..."))
                        t_pic = time.time()
                        pv = load_frame_preview(stack.jpx_path, frame_boxes[s.frame], s.frame)
                        if "first frame picture took" not in marks:
                            marks["first frame picture took"] = time.time() - t_pic
                    else:
                        cached = preview_is_cached(s.source_path)
                        self.msgs.put(("status", f"{'Loading' if cached else 'Building (first time only)'} section {s.index + 1} of {len(stack.sections)}..."))
                        pv = load_preview(s.source_path)
                        pv = (pv[0], pv[1] / stack.source_reduction, pv[2] / stack.source_reduction)    # (in the stack's pixels)
                except Exception as e:
                    self.msgs.put(("status", f"Couldn't read section {s.index + 1}: {e}"))
                    continue
                post(s, pv, is_frame)
            total = time.time() - t_start
            n = max(len(posted), 1)
            print(f"Loaded {os.path.basename(stack.jpx_path)}: {len(posted)} of {len(todo)} sections in {open_seconds + total:.1f} s "
                  f"(reading the NeuroInfo files {open_seconds:.1f} s; the first section was ready {first[0] if first else 0:.1f} s "
                  f"after that" + (f"; locating the sections on the slide scans {locate_seconds[0]:.1f} s" if locate_seconds[0] else "")
                  + "; [" + ", ".join(f"{k} {v:.1f} s" for k, v in marks.items()) + "]"
                  + f"; {total / n:.2f} s per section, not counting dialogs you answered)", flush=True)
            damaged = ""
            leica = [s.source_path for s in todo if (s.source_path or "").lower().endswith(ns.LEICA_EXTENSIONS)]
            if leica:
                import leica_images
                damaged = leica_images.damage_note(leica)
            self.msgs.put(("loaded", (stack, f"Ready. {len(posted)} of {len(todo)} sections loaded." + (f" {damaged}" if damaged else ""))))

        threading.Thread(target=work, daemon=True).start()

    def poll(self):
        self.gc_ticks = tk_windows.tick(self.gc_ticks, 20)       # (every two seconds)
        try:
            while True:
                kind, payload = self.msgs.get_nowait()
                if kind == "call":
                    payload()
                elif kind == "opened":
                    self.opened(*payload)
                elif kind == "status":
                    self.var_status.set(payload)
                    for item in self.canvas.find_withtag("loadtext"):   # (the message in the middle of the picture follows it)
                        self.canvas.itemconfig(item, text=payload)
                elif kind == "loaded":
                    stack, text = payload
                    if stack is self.stack:   # (a stack opened since has its own loading under way)
                        self.loading_previews = False
                        self.update_cursor()
                        self.update_sections_title()
                        self.refresh_list()
                        self.update_controls()
                        self.var_status.set(text)
                        if self.auto2_pending:    # (opened with the loader's Auto: now that every picture is here, Auto2)
                            self.set_levels("all")
                elif kind == "thumb":
                    stack, path, img, geometry = payload
                    if stack is self.stack:
                        self.thumbs[path] = (Image.fromarray(img), geometry)
                        self.draw_thumbnail()
                elif kind == "verified":
                    stack, summary = payload
                    if stack is self.stack:
                        n_bad = len(summary["corrected"]) + len(summary["unverified"])
                        self.var_status.set(f"Section positions checked: {summary['checked'] - n_bad} confirmed, "
                                            f"{len(summary['corrected'])} corrected, {len(summary['unverified'])} unchecked.")
                        self.redraw()
                elif kind == "czi_ready":
                    stack, problems = payload
                    if stack is self.stack:
                        self.calibrating = False
                        self.locating_done = True
                        self.refresh_list()
                        self.update_controls()
                        if problems:
                            few = sum(1 for s in stack.sections if s.source_path.lower().endswith(".czi") and not s.renderable)
                            messagebox.showwarning(
                                "Some sections couldn't be located on the slide scan",
                                f"{few} of {len(stack.sections)} sections {'shows' if few == 1 else 'show'} the JPX's own "
                                f"{'frame, so its alignment' if few == 1 else 'frames, so their alignment'} can't be edited "
                                f"({'its outline' if few == 1 else 'their outlines'} can):\n\n"
                                + "\n".join(f"{k}: {v}" for k, v in problems.items()), parent=self.root)
                elif kind == "preview":
                    stack, idx, pv, n, is_frame = payload
                    if stack is self.stack:
                        self.previews[idx] = pv
                        if is_frame:
                            self.frame_previews.add(idx)
                        self.progress.config(value=n)
                        self.update_level_top(pv[0])
                        if not self.levels_set:
                            self.auto_levels(pv[0], self.by_frame(idx), pv)
                        self.update_sections_title()
                        sec = self.by_frame(idx)
                        if sec is not None:
                            self.refresh_list_item(sec.index)
                            if sec.index == self.cur:
                                self.update_controls()
                        # (redrawing is the costly part: only when the new picture is one of those on view)
                        if sec is not None and abs(sec.index - self.cur) <= 1:
                            self.redraw()
                elif kind == "export_section_done":
                    if getattr(self, "export_progress", None) is not None:
                        self.export_progress.section_done(payload)
                elif kind == "progress":
                    i, n, text = payload
                    self.progress.config(maximum=n, value=i)
                    self.var_status.set(text)
                    if getattr(self, "export_progress", None) is not None:
                        self.export_progress.update(i, n, text)
                    for item in self.canvas.find_withtag("loadtext"):
                        self.canvas.itemconfig(item, text=text)
                elif kind == "export_done":
                    self.export_finished(*payload)
        except queue.Empty:
            pass
        self.timer("poll", 100, self.poll)

    def update_level_top(self, img):
        """The top of the brightness range (Full, the sliders) from the bits the pictures use: a JPX or a Leica scan keeps a 12-bit
        camera's values (0..4095) in 16 bits, and 65535 left them in the bottom 6 %. The bits the brightest value so far needs (with
        a little slack, as a JPX's lossy coding overshoots: 4104 is still 12 bits), no more than the stack's own; it only rises."""
        try:
            peak = int(np.asarray(img).max())
        except ValueError:
            return
        if peak <= self.peak_seen:
            return
        self.peak_seen = peak
        bits = min(max(self.stack.bit_depth, 1), 16) if self.stack else 16
        if bits > 8:
            bits = min(bits, max(8, int(peak / 1.1).bit_length()))
        top = float((1 << bits) - 1)
        if top != self.max_level:
            self.max_level = top
            for sc in self.level_scales:
                try:
                    sc.configure(to=top)
                except tk.TclError:
                    pass

    def tissue_mask(self, sec, pv):
        """The section's tissue in its preview (H x W bool), or None: the Auto levels count only these pixels, so a slide's
        background that isn't 0 (a Leica scan's isn't) doesn't set them. The pixels inside its outline; without one (or one that
        covers under 2 % of the picture), the tissue found in the picture (step4_pieces.found_tissue: Otsu); None if neither."""
        if pv is None:
            return None
        m = self.outline_mask(sec, pv)
        if m is None:
            try:
                m = step4_pieces.found_tissue(pv[0])
            except Exception:
                m = None
        return m

    def outline_mask(self, sec, pv):
        """The preview pixels inside the section's outline (H x W bool), or None (no outline, or one under 2 % of the picture)."""
        if sec is None or self.stack is None or len(sec.case_points) < 3:
            return None
        img, kx, ky = pv
        ph, pw = img.shape[:2]
        try:
            px = self.stack.pixel_um
            if sec.frame in self.frame_previews:
                M = np.eye(3)
            else:
                R, t = sec.effective()
                M = np.vstack([ns.canvas_to_source_matrix(R, t, px), [0, 0, 1]])        # canvas px -> source px
                M[:2, 2] += ns.section_source_offset(sec, self.stack)
            P = np.array([[1 / kx, 0, 0.5 / kx - 0.5], [0, 1 / ky, 0.5 / ky - 0.5], [0, 0, 1]])   # source px -> preview px
            pts = sec.stack_points
            cvp = np.column_stack([pts[:, 0] / px, -pts[:, 1] / px, np.ones(len(pts))])  # stack um -> canvas px
            pp = (P @ M @ cvp.T).T[:, :2]
        except Exception:
            return None
        mask = np.zeros((ph, pw), np.uint8)
        cv2.fillPoly(mask, [np.round(pp * 16).astype(np.int32)], 1, shift=4)
        mask = mask.astype(bool)
        return mask if mask.sum() >= 0.02 * mask.size else None

    def auto_levels(self, img, sec=None, pv=None):
        mask = self.tissue_mask(sec, pv)
        for c in range(min(img.shape[2], len(self.levels))):
            keep = img[..., c] > 0
            if mask is not None:
                keep &= mask
            v = img[..., c][keep]
            if v.size:
                # (the white point is raised by half, so that the brightest 0.3 % are at two thirds: the first section alone tends to show
                # brighter than the stack as a whole, which the Auto2 button, once everything has loaded, gets right)
                self.levels[c] = [float(np.percentile(v, 1)), min(float(np.percentile(v, 99.7)) * 1.5, self.max_level)]
                self.chan_vars[c][1].set(self.levels[c][0])
                self.chan_vars[c][2].set(self.levels[c][1])
        self.levels_set = True

    def set_levels(self, how):
        """The Auto1 / Auto2 / Full buttons: "current" = percentiles (1 and 99.7) of the current section's picture, "all" = of all
        the pictures loaded so far, "full" = 0 and the top of the range the pictures use (max_level: 4095 for 12-bit values held in 16 bits), with no analysis.
        Only the pixels inside each section's outline count (else those that aren't empty, 0): see level_hist. View only."""
        self.auto2_pending = False                # (a choice made here, by the user or by the start setting, ends any waiting for Auto2)
        if not self.stack or not self.stack.sections:
            return
        if how == "full":
            pvs = []
        elif how == "current":
            f = self.stack.sections[self.cur].frame
            pvs = [(f, self.previews.get(f))]
        else:
            pvs = list(self.previews.items())
        pvs = [(self.by_frame(f), pv) for f, pv in pvs if pv is not None]
        if how != "full" and not pvs:
            self.var_status.set("The picture isn't loaded yet.")
            return
        for c in range(len(self.levels)):
            if how == "full":
                lo, hi = 0.0, self.max_level
            else:
                hs = [self.level_hist(pv[0], sec, pv)[c] for sec, pv in pvs if c < pv[0].shape[2]]
                if not hs:
                    continue
                h = np.sum(hs, axis=0)
                lo, hi = histogram_percentile(h, 1), histogram_percentile(h, 99.7)
                if lo is None:
                    continue
            self.levels[c] = [lo, hi]
            self.chan_vars[c][1].set(lo)
            self.chan_vars[c][2].set(hi)
        self.levels_set = True                    # (the automatic setting from the first picture must not override this)
        self.redraw()

    def set_start_brightness(self, mode):
        """Open with the brightness the loader's thumbnails were set to: "full" (Full scale) is Full now; "auto" is Auto2, which needs all
        the pictures, so it is applied when they have loaded (until then the first picture's automatic setting shows). Anything else
        leaves the usual behaviour."""
        if mode == "full":
            self.set_levels("full")
        elif mode == "auto":
            self.auto2_pending = self.loading_previews
            if not self.loading_previews:
                self.set_levels("all")

    def level_hist(self, img, sec=None, pv=None):
        """The brightness histograms of a section picture, one per channel (channels x LEVEL_BINS counts; empty pixels, 0, are left
        out, and with the section's outline (sec, pv: see tissue_mask) those outside it). Made once per picture and outline: the
        loading thread asks for it as each picture arrives, so that the Auto buttons only have to add up what is there."""
        sig = ((len(sec.case_points), round(float(sec.case_points.sum()), 3), sec.edit, sec.frame in self.frame_previews)
               if sec is not None else ("no section",)) if pv is not None else None
        hit = self.level_cache.get(id(img))
        if hit is not None and hit[0]() is img and hit[2] == sig:
            return hit[1]
        mask = self.tissue_mask(sec, pv)
        h = np.zeros((img.shape[2], LEVEL_BINS), np.float64)
        for c in range(img.shape[2]):
            v = img[..., c] if mask is None else img[..., c][mask]
            if v.dtype != np.uint16:
                v = np.clip(v, 0, 65535).astype(np.uint16)
            counts = np.bincount(v.ravel(), minlength=65536).astype(np.float64)
            counts[0] = 0
            h[c] = np.bincount(LEVEL_BIN_OF, weights=counts, minlength=LEVEL_BINS)
        try:
            self.level_cache[id(img)] = (weakref.ref(img), h, sig)
        except TypeError:
            pass
        if len(self.level_cache) > 4 * max(len(self.previews), 64):       # (forget those of pictures that are gone)
            self.level_cache = {k: v for k, v in self.level_cache.items() if v[0]() is not None}
        return h

    # ---------------------------------------------------------------- list / controls

    def scene_note(self, s):
        """" (scene N)" for a section whose scene on its slide scan is known (as in the section list), else nothing: it tells apart the
        sections of one slide in a message."""
        try:
            scene = ns.czi_scene_if_known(s, self.stack) if self.stack is not None else None
        except Exception:
            scene = None
        return f" (scene {scene + 1})" if scene is not None else ""

    def section_label(self, s):
        marks = ("*" if s.changed else " ") + ("~" if not s.edit.is_identity() else " ") + \
                ("F" if s.edit.flip else " ")
        # "(scene N)": the scene of the slide scan that holds the section (as in the scan, counted from 1; it is not a position)
        scene = ns.czi_scene_if_known(s, self.stack) if self.stack is not None else None
        where = f"  (scene {scene + 1})" if scene is not None else ""
        return f"{marks}  {s.index + 1}. {os.path.splitext(s.name)[0]}{where}"

    def refresh_list(self):
        self.listbox.delete(0, tk.END)
        if not self.stack:
            return
        for s in self.stack.sections:
            self.listbox.insert(tk.END, self.section_label(s))
            self.style_list_item(s)
        self.listbox.selection_clear(0, tk.END)
        self.listbox.selection_set(self.cur)
        self.listbox.see(self.cur)

    def on_left_resize(self, event=None):
        """The left pane was resized (its bar dragged, or the window): the slide thumbnail follows its width."""
        if self.thumbs:
            if self.thumb_job is not None:
                self.root.after_cancel(self.thumb_job)
            self.thumb_job = self.root.after(60, self.draw_thumbnail)

    def draw_thumbnail(self):
        """The slide scan's picture above the section list, with the outlines of the located sections (the current one bright):
        the sections can be told apart by where they lie on the slide."""
        c = self.thumb_canvas
        sec = self.stack.sections[self.cur] if self.stack and self.stack.sections else None
        path = sec.source_path if sec is not None and sec.source_path in self.thumbs else next(iter(self.thumbs), None)
        if not self.stack or path is None:
            if self.thumb_shown:
                c.pack_forget()
                self.thumb_shown = False
            return
        picture, (gx0, gy0, k) = self.thumbs[path]
        # as wide as the left pane allows (less its padding), but not so tall that the list is squeezed out, nor larger than the picture
        pane_w = max(150, self.left_pane.winfo_width() - 14)
        pane_h = self.left_pane.winfo_height()
        width = min(pane_w, picture.width, int(0.5 * pane_h * picture.width / picture.height) if pane_h > 300 else pane_w)
        width = max(width, 100)
        photo = self.thumb_photos.get((path, width))
        if photo is None:
            if len(self.thumb_photos) > 12:
                self.thumb_photos.clear()
            small = picture.resize((width, max(1, round(picture.height * width / picture.width))), Image.LANCZOS)
            photo = self.thumb_photos[(path, width)] = ImageTk.PhotoImage(small, master=self.root)
        k = k * picture.width / width     # (source pixels per pixel of the picture as it is shown)
        if not self.thumb_shown:
            c.pack(before=self.label_sections, anchor="w", pady=(0, 6))
            self.thumb_shown = True
        c.config(width=photo.width(), height=photo.height())
        c.delete("all")
        c.create_image(0, 0, image=photo, anchor="nw")
        self.thumb_regions = []
        for s in self.stack.sections:
            if s.source_path != path or s.czi_origin is None or not len(s.case_points):
                continue
            X = s.case_points[:, 0] / self.stack.pixel_um + s.czi_origin[0]
            Y = -s.case_points[:, 1] / self.stack.pixel_um + s.czi_origin[1]
            pts = np.column_stack([(X - gx0) / k, (Y - gy0) / k])
            self.thumb_regions.append((s.index, pts))
            here = s is sec
            c.create_polygon(*pts.ravel().tolist(), outline="#ff3030" if here else "#a08000", fill="", width=2 if here else 1)
            if here:
                cx, cy = pts.mean(0)
                c.create_text(cx, cy, text=str(s.index + 1), fill="#ff3030", font=("Segoe UI", 11, "bold"))

    THUMB_NEAR_PX = 10      # a click this close to a section's outline (outside it) still picks it

    def thumb_section_at(self, x, y):
        """The index of the section whose outline is under the point (x, y) of the slide picture: the smallest one that contains it (they can lie
        one in another); else the nearest outline within THUMB_NEAR_PX; None if there is none."""
        inside = [(polygon_area(pts), i) for i, pts in self.thumb_regions if len(pts) >= 3 and polygon_contains(pts, x, y)]
        if inside:
            return min(inside)[1]
        near = [(distance_to_polygon(pts, x, y), i) for i, pts in self.thumb_regions if len(pts) >= 2]
        near = [n for n in near if n[0] <= self.THUMB_NEAR_PX]
        return min(near)[1] if near else None

    def on_thumb_click(self, event):
        """A click on the slide picture selects the section whose outline is there."""
        i = self.thumb_section_at(event.x, event.y)
        if i is not None and self.stack and 0 <= i < len(self.stack.sections) and i != self.cur:
            self.select(i)

    def on_thumb_motion(self, event):
        """A hand over a section that a click would select."""
        hand = self.thumb_section_at(event.x, event.y) is not None
        self.thumb_canvas.config(cursor="hand2" if hand else "")

    def update_sections_title(self):
        """"Sections", with how many pictures have been loaded while they are loading."""
        text = "Sections"
        if self.stack and self.loading_previews:
            text += f" (loaded {sum(1 for s in self.stack.sections if self.loaded(s))} of {len(self.stack.sections)})"
        self.var_sections_title.set(text)

    def loaded(self, s):
        """The section's picture has been loaded."""
        return s.frame in self.previews

    def on_list_scroll(self, first, last):
        """The list's view changed: move the scroll bar, which is only there when not all of the list fits."""
        self.list_scroll.set(first, last)
        needed = float(first) > 0.0 or float(last) < 1.0
        if needed != self.list_scroll_shown:
            self.list_scroll_shown = needed
            if needed:
                self.list_scroll.pack(side=tk.RIGHT, fill=tk.Y, before=self.listbox)
            else:
                self.list_scroll.pack_forget()

    def style_list_item(self, s):
        """Red: a slide-scan section that could not be located on its scan (its frame is shown as it is). Grey: no source
        image (only its frame can be shown), or its picture has not been loaded yet."""
        failed = self.locating_done and s.source_path.lower().endswith(".czi") and s.czi_origin is None
        grey = not s.source_path or (self.loading_previews and not self.loaded(s))
        self.listbox.itemconfig(s.index, foreground="#c00000" if failed else "gray60" if grey else "")

    def refresh_list_item(self, i):
        sel = self.listbox.curselection()
        self.listbox.delete(i)
        self.listbox.insert(i, self.section_label(self.stack.sections[i]))
        self.style_list_item(self.stack.sections[i])
        if sel:
            self.listbox.selection_set(sel[0])

    def step_section(self, delta, event):
        """Up / Down in the section list (Page Up / Page Down on the picture): one section on, drawn and on the screen
        before the next key is handled. Held down, the key repeats faster than a section can be drawn once its colours are
        no longer cached: the repeats that came in while this one was drawn are dropped (event.time: when each came), so
        the sections go by one at a time, each shown, as fast as they can be drawn, instead of the keys piling up and the
        view freezing, then jumping several at once, and going on after the key is let go."""
        t = getattr(event, "time", 0) or 0
        last = getattr(self, "key_step", None)
        if last is not None and 0 <= t - last[0] < last[1]:
            return "break"
        t0 = time.perf_counter()
        self.select(self.cur + delta)
        self.root.update_idletasks()                     # (drawn on the screen now: Tk would otherwise wait until it is idle)
        took = (time.perf_counter() - t0) * 1000
        self.key_step = (t, took + KEY_STEP_SLACK_MS if took > KEY_STEP_SLOW_MS else 0)
        return "break"

    def on_list_select(self, _event=None):
        sel = self.listbox.curselection()
        if sel and self.stack:
            self.select(sel[0])

    def select(self, i):
        if not self.stack:
            return
        i = max(0, min(len(self.stack.sections) - 1, i))
        if i != self.cur:
            self.sel_outline, self.sel_vertices, self.odrag, self.hover = False, set(), None, None
        self.cur = i
        self.listbox.selection_clear(0, tk.END)
        self.listbox.selection_set(i)
        self.listbox.see(i)
        self.listbox.activate(i)                         # (the list's own keys, e.g. Page Up, go on from here)
        self.update_controls()
        self.redraw()

    def list_item_tip(self, i):
        """The note for entry i of the section list: the section's whole name, when the list is too narrow to show all of it."""
        if not self.stack or not 0 <= i < len(self.stack.sections):
            return None
        import tkinter.font as tkfont
        font = getattr(self, "list_font", None)
        if font is None:
            font = self.list_font = tkfont.Font(root=self.root, font=self.listbox.cget("font"))
        room = self.listbox.winfo_width() - 2 * (int(self.listbox.cget("borderwidth")) + int(self.listbox.cget("highlightthickness"))) - 6
        if font.measure(self.listbox.get(i)) <= room:
            return None
        s = self.stack.sections[i]
        return f"{i + 1}. {s.name}{self.scene_note(s)}"

    def fit_section_label(self):
        """The current section's name under "Current section", shortened in the middle ("start…end") to the label's width."""
        import tkinter.font as tkfont
        lab, text = self.label_section, self.section_full
        width = lab.winfo_width()
        if width <= 1:                                    # (not laid out yet: shown whole, fitted at its first <Configure>)
            lab.config(text=text)
            return
        font = getattr(self, "section_font", None)
        if font is None:
            font = self.section_font = tkfont.Font(root=self.root, font=lab.cget("font"))
        room = width - 4
        if font.measure(text) <= room:
            shown = text
        else:
            lo, hi = 0, len(text)                         # (the most characters kept, half from each end, that fit with the "…")
            while lo < hi:
                k = (lo + hi + 1) // 2
                if font.measure(text[:(k + 1) // 2] + "\u2026" + text[len(text) - k // 2:]) <= room:
                    lo = k
                else:
                    hi = k - 1
            shown = text[:(lo + 1) // 2] + "\u2026" + (text[len(text) - lo // 2:] if lo // 2 else "")
        if str(lab.cget("text")) != shown:
            lab.config(text=shown)

    def update_controls(self):
        if not self.stack:
            return
        self.draw_thumbnail()
        s = self.stack.sections[self.cur]
        self.section_full = f"{self.cur + 1}. {s.name}"
        self.fit_section_label()
        self.pieces.update_box()
        e = s.edit
        self.var_rot.set(f"{-e.rotation_deg:.3f}")   # shown clockwise-positive; the Edit itself stays counterclockwise-positive
        self.var_dx.set(f"{e.dx_um:.1f}")
        self.var_dy.set(f"{e.dy_um:.1f}")
        base = "mirrored" if np.linalg.det(s.R) < 0 else "not mirrored"
        self.label_detail.config(
            text=f"Edit is relative to NeuroInfo's alignment\n(base: {base}).\n"
                 f"Net: rotation {-s.rotation_deg:+.2f}° (clockwise), {'mirrored' if s.mirrored else 'not mirrored'}"
                 + ("" if s.renderable else
                    "\nPlaceholder: a blank frame that keeps the spacing even where a section is missing. Nothing to edit." if s.placeholder else
                    "\nRead-only: this JPX has no alignment data." if self.stack.read_only else
                    "\nSource image not found: can't edit." if not s.source_path else
                    "\nStill loading: can't edit yet." if self.loading_previews else
                    ("\nCouldn't be located on the slide scan" if s.source_path.lower().endswith(".czi")
                     else "\nSource image is not a JPEG 2000 file")
                    + ": the picture is the JPX's own frame; alignment can't be edited, the outline can."))

    # ---------------------------------------------------------------- editing

    def refuse_read_only(self, what):
        """True (saying so) when the stack is read-only, so `what` cannot be done."""
        if self.stack is not None and self.stack.read_only:
            self.var_status.set(f"This JPX is open read-only (it has no alignment data): can't {what}.")
            return True
        return False

    def redrawing(self, sec=None):
        """Whether the picture shows the Redraw outline window's work (on section `sec`, if given)."""
        w = self.redraw_window
        return w is not None and w.active() and (sec is None or w.sec is sec)

    def editable(self):
        if not self.stack or self.busy or self.stack.read_only:
            return None
        s = self.stack.sections[self.cur]
        if not s.renderable or not self.loaded(s):
            return None
        if self.calibrating and self.var_follow.get() and any(
                f.source_path.lower().endswith(".czi") and f.czi_origin is None for f in self.stack.sections[s.index + 1:]):
            self.var_status.set("Following sections are still being located: wait, or turn off \"Edits also move subsequent sections\" (File > Options).")
            return None
        return s

    def followers(self, s):
        """The sections after `s` whose alignment can be edited (their source image was found and can be read)."""
        return [f for f in self.stack.sections[s.index + 1:] if f.renderable]

    def push_undo(self, s):
        """Remember the edit of `s` (and, with "Edits also move subsequent sections" on, of the sections after it, which an edit
        of `s` will move too) as one undo step."""
        step = [(s.frame, copy.copy(s.edit))]
        if self.var_follow.get():
            step += [(f.frame, copy.copy(f.edit)) for f in self.followers(s)]
        self.undo.append(step)
        if len(self.undo) > 500:
            self.undo.pop(0)

    def key_undo(self, kind, push):
        """An undo step for a key edit: `push` makes one, unless the last key edit was of the same `kind` (section, and points),
        less than KEY_UNDO_GAP_S ago, and its step is still the last one: then the edits so far and this one are one step."""
        now = time.monotonic()
        g = getattr(self, "key_group", None)
        if g is not None and g[0] == kind and now - g[2] < KEY_UNDO_GAP_S and self.undo and self.undo[-1] is g[1]:
            self.key_group = (kind, g[1], now)
            return
        push()
        self.key_group = (kind, self.undo[-1] if self.undo else None, now)

    def start_state(self, s):
        """What the sections look like before an edit of `s` begins: its own and its followers' placements."""
        return {"eff": s.effective(),
                "followers": [(f, f.effective()) for f in self.followers(s)] if self.var_follow.get() else []}

    def edit_for_effective(self, sec, R, t):
        """The Edit that gives section `sec` the placement (R, t): inverse of Section.effective()."""
        E = R @ np.linalg.inv(sec.R)
        flip = bool(np.linalg.det(E) < 0)
        pure = E @ ns.FLIP_X if flip else E
        angle = math.degrees(math.atan2(pure[1, 0], pure[0, 0]))
        c = sec.center
        d = t - c - E @ (sec.t - c)
        return ns.Edit(angle, float(d[0]), float(d[1]), flip)

    def set_edit(self, s, edit, start=None):
        """Give section `s` the edit. With "Edits also move subsequent sections" on, every later section is moved by the same rigid
        change that took `s` from its placement in `start` (the state before the edit began; taken now if not given) to its
        new one, so the sections after it keep their positions relative to it. With it off only `s` changes; the sections'
        transforms are independent of each other, so nothing needs to be undone on the others."""
        if start is None:
            start = self.start_state(s)
        s.edit = edit
        if not start["followers"]:
            return
        R0, t0 = start["eff"]
        R1, t1 = s.effective()
        Rd = R1 @ np.linalg.inv(R0)       # the change of s's placement, as a map of the stack plane: p -> Rd p + td
        td = t1 - Rd @ t0
        for f, (Rf, tf) in start["followers"]:
            f.edit = self.edit_for_effective(f, Rd @ Rf, Rd @ tf + td)
            self.refresh_list_item(f.index)

    def changed(self, s):
        self.refresh_list_item(s.index)
        self.update_controls()
        self.redraw()

    def apply_entries(self):
        s = self.editable()
        if not s:
            return
        try:
            rot_deg, dx, dy = float(self.var_rot.get()), float(self.var_dx.get()), float(self.var_dy.get())
        except ValueError:
            messagebox.showerror("Not a number", "Rotation and shifts must be numbers.", parent=self.root)
            return
        self.push_undo(s)
        self.set_edit(s, ns.Edit(-rot_deg, dx, dy, s.edit.flip))   # (typed clockwise-positive)
        self.changed(s)

    def rotate_by(self, deg):
        s = self.editable()
        if s:
            self.key_undo(("place", s.frame, bool(self.var_follow.get())), lambda: self.push_undo(s))
            self.set_edit(s, ns.Edit(s.edit.rotation_deg + deg, s.edit.dx_um, s.edit.dy_um, s.edit.flip))
            self.changed(s)

    def nudge(self, dx, dy):
        s = self.editable()
        if s:
            self.key_undo(("place", s.frame, bool(self.var_follow.get())), lambda: self.push_undo(s))
            self.set_edit(s, ns.Edit(s.edit.rotation_deg, s.edit.dx_um + dx, s.edit.dy_um + dy, s.edit.flip))
            self.changed(s)

    def flip(self):
        """Mirror left-right as currently seen: F*Rot(a)*F^f = Rot(-a)*F^(f+1)."""
        s = self.editable()
        if s:
            self.push_undo(s)
            self.set_edit(s, ns.Edit(-s.edit.rotation_deg, s.edit.dx_um, s.edit.dy_um, not s.edit.flip))
            self.changed(s)

    def reset_section(self):
        s = self.editable()
        if s and not s.edit.is_identity():
            self.push_undo(s)
            self.set_edit(s, ns.Edit())
            self.changed(s)

    def reset_all(self):
        if not self.stack or self.busy or self.stack.read_only:
            return
        if not messagebox.askyesno("Reset all", "Remove the edits from every section?", parent=self.root):
            return
        for s in self.stack.sections:
            if not s.edit.is_identity():
                self.undo.append([(s.frame, copy.copy(s.edit))])
                s.edit = ns.Edit()
        self.refresh_list()
        self.update_controls()
        self.redraw()

    # ---------------------------------------------------------------- Edit > Shift all sections across

    def start_midline_pick(self):
        """Edit > Shift all sections across: the next click on the image picks the current section's midline, and every section
        moves across by the same amount, so that the midline lands on the canvas's vertical centre line (the crosshair). For a stack
        whose midline left the centre (a canvas fitted before the fitting kept the centre line), or was never put on it."""
        if not self.stack or self.busy or self.stack.read_only or not self.view:
            return
        self.midline_pick = True
        if not self.var_crosshair.get():
            self.var_crosshair.set(True)
            self.redraw()
        self.update_cursor()
        self.canvas.focus_set()
        self.var_status.set("Click on this section's midline: every section moves across by the same amount, so that the point "
                            "clicked comes onto the centre line (the crosshair). Esc cancels.")

    def end_midline_pick(self, status=""):
        self.midline_pick = False
        self.update_cursor()
        if status:
            self.var_status.set(status)

    def finish_midline_pick(self, event):
        st = self.stack
        if st is None or self.view is None:
            return self.end_midline_pick()
        s, ox, _oy = self.view
        px = st.pixel_um
        d = st.canvas_w / 2 * px - (event.x - ox) / s * px          # (um: from the point clicked to the centre line, across)
        self.end_midline_pick()
        if abs(d) < px:
            self.var_status.set("That point is already on the centre line: nothing moved.")
            return
        movable = [sec for sec in st.sections if not sec.placeholder and sec.renderable]
        fixed = [sec for sec in st.sections if not sec.placeholder and not sec.renderable]
        text = (f"Move every section {abs(d):.0f} µm to the {'right' if d > 0 else 'left'}, so that the point clicked is on the "
                f"centre line?\n\nEach section's own alignment to the others stays as it is. Undo (Ctrl+Z) puts them all back.")
        if fixed:
            text += (f"\n\n{len(fixed)} section{'s' if len(fixed) > 1 else ''} can't be moved (the picture is the JPX's own frame) "
                     "and will stay where {} {}.".format("they" if len(fixed) > 1 else "it", "are" if len(fixed) > 1 else "is"))
        jpx = st.jpx_path or atlas_step5.planned_jpx_of(self)
        if jpx and any(atlas_step5.step6_work_of(jpx)):
            text += ("\n\nStep 6 has atlas work for this stack, made with the sections where they are now: after the move it "
                     "will be off by the same amount, and the atlas alignment needs redoing.")
        if not messagebox.askyesno("Shift all sections across", text, parent=self.root):
            return
        self.undo.append([(sec.frame, copy.copy(sec.edit)) for sec in movable])
        for sec in movable:
            e = copy.copy(sec.edit)
            e.dx_um += d
            sec.edit = e
        self.refresh_list()
        self.update_controls()
        self.redraw()
        self.var_status.set(f"Moved {len(movable)} sections {abs(d):.0f} µm to the {'right' if d > 0 else 'left'}. "
                            "Export to write them there.")

    def do_undo(self):
        if not self.stack or self.busy or not self.undo:
            return
        if not self.can_redo():                              # (something was done since the last Undo: what that took back is past)
            self.redo = []
        step = self.undo.pop()
        self.redo.append(self.opposite(step))
        self.redo_mark = self.undo[-1] if self.undo else None
        self.apply_step(step)

    def can_redo(self):
        return bool(self.redo) and (self.undo[-1] if self.undo else None) is self.redo_mark

    def do_redo(self):
        """Redo (Ctrl+Y): what Undo took back last, done again. Nothing once something else was done since."""
        if not self.stack or self.busy:
            return
        if not self.can_redo():
            self.redo = []
            self.var_status.set("Nothing to redo.")
            return
        step = self.redo.pop()
        self.undo.append(self.opposite(step))
        self.redo_mark = self.undo[-1]
        self.apply_step(step, redo=True)

    def opposite(self, step):
        """The step that takes back applying `step`: the same things as they are now."""
        if isinstance(step, list):
            return [(s.frame, copy.copy(s.edit)) for s in (self.by_frame(f) for f, _e in step) if s is not None]
        if step[0] == "order":
            st = self.stack
            return ("order", list(st.sections), st.sections[self.cur].frame if st.sections else None, st.deleted)
        s = self.by_frame(step[1])
        if step[0] == "pieces":
            return ("pieces", step[1], [p.copy() for p in s.pieces] if s else [], s.case_points.copy() if s else np.zeros((0, 2)))
        return ("outline", step[1], s.case_points.copy() if s else np.zeros((0, 2)))

    def apply_step(self, step, redo=False):
        """What an Undo (or Redo) step holds, put back."""
        if isinstance(step, tuple) and step[0] == "order":   # a change of the order: the sections as they were
            self.undo_order_step(step, redo)
            return
        if isinstance(step, tuple) and step[0] == "pieces":  # pieces moved, made or removed: the section's pieces as they were
            self.pieces.undo_step(step)
            return
        if isinstance(step, tuple):                         # an outline edit: the section's outline as it was
            self.undo_outline_step(step)
            return
        done = []
        for frame, e in step:
            s = self.by_frame(frame)
            if s is not None:
                s.edit = e
                self.refresh_list_item(s.index)
                done.append(s)
        if not done:
            return
        if done[0].index != self.cur:
            self.select(done[0].index)
        self.changed(done[0])

    def push_order_undo(self):
        """Remember the order as it is, before a change to it (Move up / down, a drag in the list, Thumbnails... Apply), as a step
        of the one Undo history: ("order", the sections, the current one's frame, how many were deleted then)."""
        st = self.stack
        cur = st.sections[self.cur].frame if st.sections else None
        self.undo.append(("order", list(st.sections), cur, st.deleted))
        if len(self.undo) > 500:
            self.undo.pop(0)

    def undo_order_step(self, step, redo=False):
        """Undo of an order change: the sections back in the order they had (sections Thumbnails... took out come back,
        placeholders it inserted go; sections deleted with Delete since stay deleted: Delete takes them out of these steps)."""
        _tag, secs, cur, deleted = step
        st = self.stack
        now = {id(s) for s in st.sections}
        back = sum(1 for s in secs if id(s) not in now and not s.placeholder)
        was = {id(s) for s in secs}
        lost = [s for s in st.sections if id(s) not in was and not s.placeholder]   # (never expected: kept, at the end)
        if redo:                                             # (the change done again: what it took out goes again)
            lost, back = [], 0
        st.sections[:] = list(secs) + lost
        st.deleted = deleted if redo else max(0, st.deleted - back)
        for sec in st.sections:
            if sec.placeholder and sec.frame not in self.previews:
                self.previews[sec.frame] = blank_frame_preview(st)
        self.renumber()
        self.update_sections_title()
        keep = self.by_frame(cur) if cur is not None else None
        self.cur = keep.index if keep is not None else min(self.cur, len(st.sections) - 1)
        self.refresh_list()
        self.select(self.cur)
        self.var_status.set(("Redid" if redo else "Undid") + " the change of order" + (f" ({back} section{'s' if back > 1 else ''} back)" if back else "")
                            + ". Export to save it.")

    def move_section(self, delta):
        """Move the current section up (-1) or down (+1) in the stack."""
        if not self.stack or self.busy or self.refuse_read_only("change the order"):
            return
        i, j = self.cur, self.cur + delta
        if not 0 <= j < len(self.stack.sections):
            return
        self.move_to(i, j)

    def move_to(self, i, j):
        """Take section i out of the order and put it back at position j (the others shift), and show it selected."""
        secs = self.stack.sections
        self.push_order_undo()
        secs.insert(j, secs.pop(i))
        self.renumber()
        self.select(j)
        self.refresh_list()
        self.var_status.set(f"Moved section {i + 1} to position {j + 1}. Export to save the new order.")

    def list_press(self, event):
        """The start of a possible drag of a row of the section list (a plain click selects it, as before)."""
        if self.stack is not None and self.stack.read_only:
            return
        i = self.listbox.nearest(event.y)
        if self.stack and not self.busy and 0 <= i < len(self.stack.sections):
            self.list_drag = {"from": i, "y0": event.y, "moved": False, "slot": None}
        else:
            self.list_drag = None

    def list_motion(self, event):
        d = self.list_drag
        if d is None:
            return "break"
        if not d["moved"]:
            if abs(event.y - d["y0"]) < 5:
                return "break"
            if not left_button_down():
                # (a late motion: the click's redraw kept the window busy, and the button was let go meanwhile; the motions
                # queued up then must not be taken for a drag, as they were, moving the section after a plain click)
                self.list_drag = None
                return "break"
            d["moved"] = True
            self.listbox.config(cursor="sb_v_double_arrow")
        h = self.listbox.winfo_height()
        if event.y < 0:                                  # (the pointer is above or below the list: it scrolls)
            self.listbox.yview_scroll(-1, "units")
        elif event.y > h:
            self.listbox.yview_scroll(1, "units")
        d["slot"] = self.list_slot(event.y, d["from"])
        self.show_list_line(d["slot"])
        return "break"

    def list_slot(self, y, i):
        """Where section i goes if dropped at height y of the list: 0 .. the number of sections, before that row (the upper half of a row:
        before it; the lower half: after it); None if that is where it is already."""
        k = max(0, min(self.listbox.nearest(y), len(self.stack.sections) - 1))
        box = self.listbox.bbox(k)
        if not box:
            return None
        slot = k + (y > box[1] + box[3] / 2)
        return None if slot in (i, i + 1) else slot

    def show_list_line(self, slot):
        """A line between the rows of the list where a dragged section would go (None: no line)."""
        n = len(self.stack.sections) if self.stack else 0
        box, below = None, False
        if slot is not None and n:
            box = self.listbox.bbox(slot) if slot < n else None
            if not box and slot > 0:                        # (after the last row, or the last one in view: at that row's bottom)
                box, below = self.listbox.bbox(slot - 1), True
        if self.list_line is None:
            self.list_line = tk.Frame(self.listbox, height=3, background="#1f5fa8")
        if not box:
            self.list_line.place_forget()
            return
        y = box[1] + (box[3] if below else 0) - 1
        self.list_line.place(x=0, y=max(0, min(y, self.listbox.winfo_height() - 4)), relwidth=1)

    def list_release(self, event):
        d, self.list_drag = self.list_drag, None
        if d is None or not d["moved"]:
            return
        self.listbox.config(cursor="")
        self.show_list_line(None)
        i, slot = d["from"], d["slot"]
        if slot is not None and self.stack and not self.busy and slot <= len(self.stack.sections):
            self.move_to(i, slot - (slot > i))              # (the sections after it move up as it is taken out)

    def order_dialog(self):
        """A window with a picture of every section, to put them in order by dragging, delete sections from the order and insert placeholders
        (the same editor as step 3's ordering tab). Apply makes the new order; Cancel leaves things as they were."""
        if not self.stack or self.busy or self.opening or self.refuse_read_only("change the order"):
            return
        OrderDialog(self)

    def delete_section(self):
        """Remove the current section from the stack (after asking); the exported JPX will not contain it."""
        if not self.stack or self.busy or self.refuse_read_only("delete sections"):
            return
        secs = self.stack.sections
        if len(secs) <= 1:
            messagebox.showinfo("Delete", "A stack needs at least one section.", parent=self.root)
            return
        s = secs[self.cur]
        if not messagebox.askyesno(
                "Delete section", f"Delete section {s.index + 1} from the stack?\n\n"
                "The source image and the original JPX are not touched, but the deletion "
                "can't be undone here (reopen the file to get it back).", icon="warning", parent=self.root):
            return
        i = self.cur
        del secs[i]
        self.stack.deleted += 1
        self.previews.pop(s.frame, None)
        self.frame_previews.discard(s.frame)
        kept = []
        for step in self.undo:
            if isinstance(step, tuple) and step[0] == "order":     # (an order step: without it, so that Undo can't bring it back)
                kept.append((step[0], [x for x in step[1] if x is not s], step[2], step[3]))
            elif isinstance(step, tuple):                   # (an outline step: ("outline", frame, points))
                if step[1] != s.frame:
                    kept.append(step)
            else:
                step = [(f, e) for f, e in step if f != s.frame]
                if step:
                    kept.append(step)
        self.undo, self.redo = kept, []
        self.renumber()
        self.update_sections_title()
        self.cur = min(i, len(secs) - 1)
        self.sel_outline, self.sel_vertices, self.odrag, self.hover = False, set(), None, None
        self.refresh_list()
        self.update_controls()
        self.redraw()
        self.var_status.set(f"Deleted section {i + 1}. Export to save the stack without it.")

    def renumber(self):
        for i, sec in enumerate(self.stack.sections):
            sec.index = i

    def by_frame(self, frame):
        """The section with that frame of the opened JPX (None if it was deleted)."""
        return next((s for s in self.stack.sections if s.frame == frame), None)

    # ---------------------------------------------------------------- mouse / keys

    def press(self, event, mode):
        self.canvas.focus_set()
        s = self.editable() if mode != "pan" else None
        if mode != "pan" and not s:
            mode = "pan"
        self.drag = {"mode": mode, "x": event.x, "y": event.y, "view": self.view}
        if s:
            self.push_undo(s)
            self.drag["edit"] = copy.copy(s.edit)
            self.drag["start"] = self.start_state(s)
            if mode == "rotate":
                cx, cy = self.um_to_view(s.center + [s.edit.dx_um, s.edit.dy_um])
                self.drag["pivot"] = (cx, cy)
                self.drag["a0"] = math.atan2(-(event.y - cy), event.x - cx)

    def motion(self, event):
        if self.pieces.drag is not None and self.pieces.on_motion(event):
            return
        if self.odrag:
            self.outline_motion(event)
            return
        d = self.drag
        if not d or not self.view:
            return
        if d.get("add") is not None or d.get("part") is not None:    # (Shift- or Ctrl-press on the selected outline, or a press
            if math.hypot(event.x - d["x"], event.y - d["y"]) <= 4:    # on a split one: a click unless it moves)
                return
            d["add"] = d["part"] = None
        if d["mode"] == "pan":
            s, ox, oy = d["view"]
            self.view = self.clamp_view((s, ox + event.x - d["x"], oy + event.y - d["y"]))
            self.fitted = False
            self.request_redraw()
            return
        sec = self.stack.sections[self.cur]
        e0 = d["edit"]
        if d["mode"] == "move":
            scale = self.view[0]
            dx_um = (event.x - d["x"]) / scale * self.stack.pixel_um
            dy_um = -(event.y - d["y"]) / scale * self.stack.pixel_um
            self.set_edit(sec, ns.Edit(e0.rotation_deg, e0.dx_um + dx_um, e0.dy_um + dy_um, e0.flip), d["start"])
        else:
            cx, cy = d["pivot"]
            a = math.atan2(-(event.y - cy), event.x - cx)
            self.set_edit(sec, ns.Edit(e0.rotation_deg + math.degrees(a - d["a0"]), e0.dx_um, e0.dy_um, e0.flip), d["start"])
        self.update_controls()
        self.request_redraw()

    def request_redraw(self):
        """A redraw once the events waiting now are handled: while dragging, panning or zooming the mouse sends events faster
        than the view can be drawn, and drawing each would fall further and further behind; the latest is drawn instead."""
        if not getattr(self, "redraw_pending", False):
            self.redraw_pending = True
            self.root.after_idle(self.pending_redraw)

    def pending_redraw(self):
        self.redraw_pending = False
        self.redraw()

    def release(self, _event):
        self.root.after_idle(self.refresh_canvas_cursor)   # (after the release has been handled)
        if self.pieces.on_release(_event):
            return
        if self.odrag:
            self.outline_release(_event)
            return
        d, self.drag = self.drag, None
        if d and d.get("add") is not None:
            self.toggle_selected(d["add"])
        if d and d.get("part") is not None:
            (self.redraw_window.clicked if self.redrawing() else self.pieces.part_clicked)(*d["part"])     # (no drag: a part of the outline selected)
        if d and "edit" in d:
            s = self.stack.sections[self.cur]
            if s.edit.same_as(d["edit"]):
                self.undo.pop()  # a click without a drag
            self.refresh_list_item(s.index)

    def wheel(self, event):
        if not self.view:
            return
        s, ox, oy = self.view
        f = 1.2 ** (event.delta / 120)
        u, v = (event.x - ox) / s, (event.y - oy) / s
        s2 = min(max(s * f, 0.005), 8.0)
        self.view = self.clamp_view((s2, event.x - u * s2, event.y - v * s2))
        self.fitted = False
        self.request_redraw()

    def key(self, event):
        if isinstance(event.widget, (tk.Entry, ttk.Entry)) or not self.stack:
            return
        k = event.keysym
        if k == "Escape" and getattr(self, "midline_pick", False):
            self.end_midline_pick("Shift all sections across: canceled.")
            return "break"
        if self.redrawing() and k in ("Escape", "Delete"):
            if k == "Escape":
                self.redraw_window.close()
            return "break"
        if self.pieces.active() and self.pieces.on_key(event) == "break":
            return "break"
        if self.pieces.parts() is not None and (k == "Escape" or k == "Delete" and event.widget is self.canvas):
            if k == "Delete":
                if self.sel_outline and self.sel_vertices:
                    self.delete_selection()                    # (points of the part being edited)
                else:
                    self.pieces.remove_part()
            elif self.sel_outline:
                self.sel_outline, self.sel_vertices = False, set()      # (first out of editing the part)
                self.draw_overlay()
            else:
                self.pieces.deselect_part()
            return "break"
        if event.widget is self.canvas and self.sel_outline:   # (with an outline selected on the image)
            if k == "Delete":
                self.delete_selection()
                return "break"
            if k == "Escape":
                self.sel_outline, self.sel_vertices = False, set()
                self.draw_overlay()
                return "break"
            if k in ("Left", "Right", "Up", "Down") and self.sel_vertices:   # the arrows move the selected vertices
                step = NUDGE_BIG_UM if event.state & 0x1 else NUDGE_UM
                self.nudge_vertices({"Left": -step, "Right": step}.get(k, 0), {"Up": step, "Down": -step}.get(k, 0))
                return "break"
        # The arrow keys nudge the image only while the focus is on the image itself; anywhere else (the section list, say)
        # they are left to the widget that has the focus, so in the list they just change the selection. The list's own
        # Home / End do the same there, so they must not also act from here (its Page Up / Down are bound to step_section).
        if k in ("Left", "Right", "Up", "Down") and event.widget is not self.canvas:
            return
        if event.widget is self.listbox and k in ("Prior", "Next", "Home", "End"):
            return
        shift = bool(event.state & 0x1)
        step = NUDGE_BIG_UM if shift else NUDGE_UM
        rstep = ROT_BIG_STEP if shift else ROT_STEP
        if k == "Left":
            self.nudge(-step, 0)
        elif k == "Right":
            self.nudge(step, 0)
        elif k == "Up":
            self.nudge(0, step)
        elif k == "Down":
            self.nudge(0, -step)
        elif k in ("bracketleft", "braceleft"):
            self.rotate_by(rstep)
        elif k in ("bracketright", "braceright"):
            self.rotate_by(-rstep)
        elif k in ("f", "F"):
            self.flip()
        elif k == "Prior":
            return self.step_section(-1, event)
        elif k == "Next":
            return self.step_section(1, event)
        elif k == "Home":
            self.view = None
            self.redraw(fit_if_needed=True)
        else:
            return
        return "break"

    # ---------------------------------------------------------------- drawing

    def um_to_view(self, p):
        s, ox, oy = self.view
        px = self.stack.pixel_um
        return ox + p[0] / px * s, oy - p[1] / px * s

    def view_bounds(self):
        """The part of the plane the view may show, in canvas pixels (x0, y0, x1, y1): the canvas, and beyond it whatever
        outlines hang over its edge (so that an overhang can be seen, and never blank space that is not needed). Where an outline does
        hang over, the view may go out a little further, to 105% of the outlines and canvas together, so that the vertices at the very
        edge can be reached for editing; with none over the edge it is the canvas (100%)."""
        st = self.stack
        cw, ch = float(st.canvas_w), float(st.canvas_h)
        x0, y0, x1, y1 = 0.0, 0.0, cw, ch
        for sec in st.sections:
            P = sec.stack_points
            if len(P):
                u, v = P[:, 0] / st.pixel_um, -P[:, 1] / st.pixel_um
                x0, y0 = min(x0, float(u.min())), min(y0, float(v.min()))
                x1, y1 = max(x1, float(u.max())), max(y1, float(v.max()))
        if (x0, y0, x1, y1) != (0.0, 0.0, cw, ch):
            dx, dy = 0.025 * (x1 - x0), 0.025 * (y1 - y0)
            x0, y0, x1, y1 = x0 - dx, y0 - dy, x1 + dx, y1 + dy
        return x0, y0, x1, y1

    def fit_view(self):
        w, h = max(self.canvas.winfo_width(), 50), max(self.canvas.winfo_height(), 50)
        x0, y0, x1, y1 = self.view_bounds()
        s = min(w / (x1 - x0), h / (y1 - y0))
        self.view = (s, (w - (x1 - x0) * s) / 2 - x0 * s, (h - (y1 - y0) * s) / 2 - y0 * s)
        self.fitted = True

    def clamp_view(self, view, w=None, h=None):
        """`view` (scale, ox, oy) kept so that there is never blank space around the picture that could be avoided: it is not
        zoomed out beyond the whole of view_bounds() fitting the window, and an axis along which that is larger than the window
        cannot be panned past its edge (along one that is smaller, it is centred)."""
        w = w or max(self.canvas.winfo_width(), 50)
        h = h or max(self.canvas.winfo_height(), 50)
        x0, y0, x1, y1 = self.view_bounds()
        s, ox, oy = view
        s = max(s, min(w / (x1 - x0), h / (y1 - y0)))
        out = []
        for size, lo, hi, o in ((w, x0, x1, ox), (h, y0, y1, oy)):
            extent = (hi - lo) * s
            out.append((size - extent) / 2 - lo * s if extent <= size else min(-lo * s, max(o, size - hi * s)))
        return (s, out[0], out[1])

    def on_resize(self, event):
        """The window was resized: a fitted view is fitted again; one the user has panned or zoomed is scaled about the
        centre of the canvas, so the same part of the image stays at the centre (where the crosshair is)."""
        w, h = event.width, event.height
        old = self.last_size
        self.last_size = (w, h)
        if old == (w, h) and self.view is not None:
            return                       # (a layout change that left the canvas as it was: the picture does not need drawing again)
        if self.view is not None and old and old != (w, h) and w > 20 and h > 20:
            if self.fitted:
                self.view = None   # redraw fits it to the new size
            else:
                s, ox, oy = self.view
                ratio = min(w / old[0], h / old[1])
                u, v = (old[0] / 2 - ox) / s, (old[1] / 2 - oy) / s   # the image point at the old centre
                self.view = self.clamp_view((s * ratio, w / 2 - u * s * ratio, h / 2 - v * s * ratio), w, h)
        self.redraw(fit_if_needed=True)

    def preview_to_view(self, sec):
        """The 2x3 inverse map (view pixel -> preview pixel) of a section's preview in the view, or None (no preview)."""
        pv = self.previews.get(sec.frame)
        if pv is None:
            return None
        _img, kx, ky = pv
        s, ox, oy = self.view
        A = np.array([[1 / s, 0, -ox / s], [0, 1 / s, -oy / s], [0, 0, 1]])        # view -> canvas px
        if sec.frame in self.frame_previews:   # the JPX's own frame: already on the canvas, so canvas px = frame px
            M = np.eye(3)
        else:
            R, t = self.shown(sec).effective()
            M = np.vstack([ns.canvas_to_source_matrix(R, t, self.stack.pixel_um), [0, 0, 1]])  # -> source px
            M[:2, 2] += ns.section_source_offset(sec, self.stack)   # (a .czi's preview is of its scene, not of the slide)
        P = np.array([[1 / kx, 0, 0.5 / kx - 0.5], [0, 1 / ky, 0.5 / ky - 0.5], [0, 0, 1]])  # -> preview px
        return (P @ M @ A)[:2]

    # The view is drawn from each section's preview coloured once (at the brightness set) into 8-bit RGB, plus its luminance for
    # the overlay mode, kept until the brightness changes: a redraw then only warps and blends 8-bit pictures (colouring the
    # view's raw values at every redraw took ~100 ms a section, which made zooming and dragging lag). Zoomed out, the preview is
    # first shrunk to about the view's size and that is coloured (display_factor): colouring the whole 2500 px preview
    # took ~160 ms a section, whatever the zoom. While a section is looked at, its neighbours are coloured ahead (prefetch_display),
    # so that Page Up / Down to them only warps.
    DISPLAY_CACHE = 16                     # (coloured or grey previews kept, one per section, kind and size: the current one, its neighbours, ...)
    DISPLAY_FACTORS = (1, 1.25, 1.5, 2, 2.5, 3, 4, 5, 6, 8)    # (a few steps, so that a zoom does not colour a new size at every notch)

    def display_factor(self, T):
        """How much the preview is shrunk before it is coloured, for the inverse map T (view -> preview): the largest of
        DISPLAY_FACTORS that still leaves at least one preview pixel per view pixel."""
        try:
            ratio = float(np.sqrt(abs(np.linalg.det(np.asarray(T, float)[:2, :2]))))      # (preview pixels per view pixel)
        except Exception:
            return 1
        return max(f for f in self.DISPLAY_FACTORS if f <= max(ratio, 1))

    @staticmethod
    def shrink_map(full_shape, small_shape):
        """3x3: preview pixels -> pixels of the preview shrunk to small_shape (cv2.resize's: pixel centres kept in place)."""
        fy, fx = full_shape[0] / small_shape[0], full_shape[1] / small_shape[1]
        return np.array([[1 / fx, 0, 0.5 / fx - 0.5], [0, 1 / fy, 0.5 / fy - 0.5], [0, 0, 1]])

    def display_key(self):
        return tuple((bool(vis.get()), float(vlo.get()), float(max(vhi.get(), vlo.get() + 1)), tuple(self.stack.channel_info[c].color))
                     for c, (vis, vlo, vhi) in enumerate(self.chan_vars) if c < len(self.stack.channel_info))

    def display_layer(self, sec, kind, f=1):
        """The section's preview, shrunk by f (display_factor), coloured ("rgb": HxWx3 uint8) or as luminance ("lum": HxW uint8), at
        the brightness set; cached."""
        pv = self.previews.get(sec.frame)
        if pv is None:
            return None
        img = pv[0]
        key = (id(img), img.shape, kind, self.display_key())
        cache = self.__dict__.setdefault("display_cache", {})
        slot = (sec.frame, kind, f)                 # (colour and grey kept apart: a section is one when current, the other as the neighbour)
        hit = cache.get(slot)
        if hit is not None and hit[0] == key:
            cache[slot] = cache.pop(slot)                             # (most recently used: last to go)
            return hit[1]
        settings = key[3]
        if f > 1:                                   # (shrunk first, averaging: fewer pixels to colour, and no shimmer from skipped ones)
            h, w = img.shape[:2]
            size = (max(1, round(w / f)), max(1, round(h / f)))
            if img.ndim == 3 and img.shape[2] > 4:
                img = np.dstack([cv2.resize(np.ascontiguousarray(img[..., c]), size, interpolation=cv2.INTER_AREA) for c in range(img.shape[2])])
            else:
                img = cv2.resize(img, size, interpolation=cv2.INTER_AREA)
                if img.ndim == 2:
                    img = img[..., None]
        if img.dtype == np.uint16:
            # (lookup tables over every 16-bit value: one indexing per channel instead of float arithmetic on every pixel)
            v = np.arange(65536, dtype=np.float32)
            if kind == "rgb":
                acc = np.zeros(img.shape[:2] + (3,), np.uint16)
                for c, (vis, lo, hi, color) in enumerate(settings):
                    if vis and c < img.shape[2]:
                        lut = np.round(np.clip((v - lo) / (hi - lo), 0, 1)[:, None] * np.array(color, np.float32)).astype(np.uint16)
                        acc += lut[img[..., c]]
                out = np.minimum(acc, 255).astype(np.uint8)
            else:
                out = np.zeros(img.shape[:2], np.uint8)
                for c, (vis, lo, hi, _color) in enumerate(settings):
                    if vis and c < img.shape[2]:
                        lut = np.round(np.clip((v - lo) / (hi - lo), 0, 1) * 255).astype(np.uint8)
                        np.maximum(out, lut[img[..., c]], out=out)
        else:                                                         # (any other kind of picture: as before, once)
            f = img.astype(np.float32)
            out = (np.clip(self.colorize(f) if kind == "rgb" else self.luminance(f), 0, 1) * 255).astype(np.uint8)
        out = np.ascontiguousarray(out)
        if len(cache) >= self.DISPLAY_CACHE and slot not in cache:
            cache.pop(next(iter(cache)))
        cache[slot] = (key, out)
        return out

    def note_display(self):
        """The brightness and the channels shown, as set now, are remembered for this stack (a moment after the last change), so
        that Step 6 opened on its own from the start window shows the JPX as it was seen here (it has no settings of its own)."""
        if not self.stack or not self.chan_vars:
            return
        key = (self.stack.jpx_path, self.display_key())
        if key == getattr(self, "display_noted", None):
            return
        self.display_noted = key
        old = self.timer_ids.get("display_save")
        if old is not None:
            try:
                self.root.after_cancel(old)
            except tk.TclError:
                pass
        self.timer("display_save", 1500, self.save_display)

    def save_display(self):
        jpx = self.stack.jpx_path or atlas_step5.planned_jpx_of(self) if self.stack else ""
        if not jpx:
            return
        known = load_settings().get("display_levels", {})
        known = known if isinstance(known, dict) else {}
        k = os.path.normcase(os.path.abspath(jpx))
        known.pop(k, None)
        known[k] = [[bool(vis.get()), float(lo.get()), float(max(hi.get(), lo.get() + 1))] for vis, lo, hi in self.chan_vars]
        while len(known) > 200:                                   # (the oldest go)
            known.pop(next(iter(known)))
        save_settings(display_levels=known)

    def warp_display(self, sec, kind, vw, vh):
        """The section's display layer (display_layer) in the view, outside it black; or None."""
        T = self.preview_to_view(sec)
        if T is None:
            return None
        f = self.display_factor(T)
        layer = self.display_layer(sec, kind, f)
        if layer is None:
            return None
        S = None
        if f > 1:
            S = self.shrink_map(self.previews[sec.frame][0].shape, layer.shape)
            T = (S @ np.vstack([T, [0, 0, 1]]))[:2]
        out = cv2.warpAffine(layer, T, (vw, vh), flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP, borderValue=0)
        return self.pieces.draw_into(sec, layer, out, S) if sec.pieces else out

    def display_kinds(self, i):
        """[(section, kind)] that drawing section i as the current one needs (itself, and the one it is compared with)."""
        secs = self.stack.sections
        overlay = self.var_mode.get() == "overlay"
        need = [(secs[i], "lum" if overlay else "rgb")]
        j = i - 1 if self.var_ref.get() == "previous" else i + 1 if self.var_ref.get() == "next" else None
        if j is not None and 0 <= j < len(secs):
            need.append((secs[j], "rgb" if self.var_mode.get() not in ("overlay", "color_grey") else "lum"))
        return need

    def prefetch_display(self):
        """After a section is drawn: its neighbours (the next first, then the one before) coloured ahead, one at a time when Tk is
        idle (a key pressed meanwhile is handled in between), so that stepping to them only warps."""
        old = self.timer_ids.pop("prefetch", None)
        if old is not None:
            try:
                self.root.after_cancel(old)
            except tk.TclError:
                pass
        if not self.stack or not self.view or self.hidden:
            return
        n = len(self.stack.sections)
        todo = [x for i in (self.cur + 1, self.cur - 1) if 0 <= i < n for x in self.display_kinds(i)]

        def one():
            self.timer_ids.pop("prefetch", None)
            while todo:
                sec, kind = todo.pop(0)
                T = self.preview_to_view(sec)
                if T is None or not sec.renderable:
                    continue
                try:
                    self.display_layer(sec, kind, self.display_factor(T))
                except Exception:
                    return
                break
            if todo:
                self.timer_ids["prefetch"] = self.root.after(15, one)
        self.timer_ids["prefetch"] = self.root.after(60, one)

    def warp_section(self, sec, vw, vh):
        """(image vh x vw x C float32 in raw units, coverage mask) of a section in the view."""
        T = self.preview_to_view(sec)
        if T is None:
            return None, None
        img = self.previews[sec.frame][0]
        flags = cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP
        out = np.stack([cv2.warpAffine(img[..., c], T, (vw, vh), flags=flags, borderValue=0)
                        for c in range(img.shape[2])], -1).astype(np.float32)
        mask = cv2.warpAffine(np.ones(img.shape[:2], np.uint8), T, (vw, vh),
                              flags=cv2.INTER_NEAREST | cv2.WARP_INVERSE_MAP, borderValue=0) > 0
        return out, mask

    def colorize(self, img):
        rgb = np.zeros(img.shape[:2] + (3,), np.float32)
        for c, (vis, vlo, vhi) in enumerate(self.chan_vars):
            if c >= img.shape[2] or not vis.get():
                continue
            lo, hi = vlo.get(), max(vhi.get(), vlo.get() + 1)
            v = np.clip((img[..., c] - lo) / (hi - lo), 0, 1)
            rgb += v[..., None] * (np.array(self.stack.channel_info[c].color, np.float32) / 255)
        return np.clip(rgb, 0, 1)

    def luminance(self, img):
        lum = np.zeros(img.shape[:2], np.float32)
        for c, (vis, vlo, vhi) in enumerate(self.chan_vars):
            if c < img.shape[2] and vis.get():
                lo, hi = vlo.get(), max(vhi.get(), vlo.get() + 1)
                lum = np.maximum(lum, np.clip((img[..., c] - lo) / (hi - lo), 0, 1))
        return lum

    def redraw(self, fit_if_needed=False):
        c = self.canvas
        c.delete("all")
        if not self.stack:
            return
        atlas_step5.after_redraw(self)    # (step 6's 3D view, if open, follows edits and the current section)
        vw, vh = c.winfo_width(), c.winfo_height()
        if vw < 20 or vh < 20:
            return
        if self.view is None:
            if not fit_if_needed:
                return
            self.fit_view()
        secs = self.stack.sections
        cur = secs[self.cur]
        ref = None
        if self.var_ref.get() == "previous" and self.cur > 0:
            ref = secs[self.cur - 1]
        elif self.var_ref.get() == "next" and self.cur < len(secs) - 1:
            ref = secs[self.cur + 1]

        alpha = self.effective_opacity()
        self.image_selected = self.sel_outline
        if self.var_mode.get() == "overlay":
            cur_l = self.warp_display(cur, "lum", vw, vh)
            ref_l = self.warp_display(ref, "lum", vw, vh) if ref else None
            chans = []
            for k in range(3):                     # (this section in its colour, the other in its own, each weighted, summed)
                a = OVERLAY_THIS_COLOR[k] * alpha * 2
                b = OVERLAY_OTHER_COLOR[k] * (1 - alpha) * 2
                if cur_l is not None and ref_l is not None:
                    chans.append(cv2.addWeighted(cur_l, a, ref_l, b, 0))
                elif cur_l is not None or ref_l is not None:
                    chans.append(cv2.convertScaleAbs(cur_l if cur_l is not None else ref_l, alpha=a if cur_l is not None else b))
                else:
                    chans.append(np.zeros((vh, vw), np.uint8))
            rgb = np.dstack(chans)
        else:
            cc = self.warp_display(cur, "rgb", vw, vh)
            if self.var_mode.get() == "color_grey":        # (the other section in grey: its luminance, as Overlay has it)
                rl = self.warp_display(ref, "lum", vw, vh) if ref else None
                rc = cv2.cvtColor(rl, cv2.COLOR_GRAY2RGB) if rl is not None else None
            else:
                rc = self.warp_display(ref, "rgb", vw, vh) if ref else None
            # A true cross-fade in which the empty space outside a section counts as black (the warp leaves it black): where this
            # section is absent the other one is only (1 - opacity) strong, so at 90% a larger neighbouring section is mostly
            # hidden, not shown at full strength around this one.
            if rc is not None and cc is not None:
                rgb = cv2.addWeighted(cc, alpha, rc, 1 - alpha, 0)
            elif cc is not None:
                rgb = cc
            elif rc is not None:
                rgb = cv2.convertScaleAbs(rc, alpha=1 - alpha)
            else:
                rgb = np.zeros((vh, vw, 3), np.uint8)
        rgb = np.ascontiguousarray(rgb)
        if self.var_crosshair.get():
            self.draw_crosshair(rgb)
        # (one Tk image, the new picture copied into it: making a new one each time, and dropping the old, took ~8 ms more at full
        # screen; a new one only when the size changes)
        pic = Image.fromarray(rgb)
        if self.photo is not None and (self.photo.width(), self.photo.height()) == pic.size:
            self.photo.paste(pic)
        else:
            self.photo = ImageTk.PhotoImage(pic, master=self.root)
        c.create_image(0, 0, image=self.photo, anchor="nw")
        self.note_display()

        self.last_ref, self.last_alpha = ref, alpha
        self.draw_overlay()
        self.prefetch_display()

    OUTLINE_EDIT_MIN_OPACITY = 0.9

    def effective_opacity(self):
        """The opacity slider's value, except that while an outline is selected for editing it is at least 90% for the time being
        (the neighbouring section then does not clutter the view); the slider itself is not moved."""
        alpha = float(self.var_opacity.get())
        return max(alpha, self.OUTLINE_EDIT_MIN_OPACITY) if self.sel_outline else alpha

    def sync_picture_to_selection(self):
        """Selecting or deselecting an outline changes the opacity the picture is drawn with: redraw it when that matters.
        Returns True if it redrew (which also redrew the overlay)."""
        if self.sel_outline == self.image_selected or not self.stack or not self.view:
            return False
        if float(self.var_opacity.get()) >= self.OUTLINE_EDIT_MIN_OPACITY:
            self.image_selected = self.sel_outline   # (already at least 90%: nothing changes)
            return False
        self.redraw()
        return True

    def draw_overlay(self):
        """Everything drawn over the picture (canvas edge, outlines, pivot cross, vertex squares); can be redrawn alone."""
        if self.sync_picture_to_selection():
            return
        c = self.canvas
        c.delete("overlay")
        if not self.stack or not self.view:
            return
        vw, vh = c.winfo_width(), c.winfo_height()
        cur, ref, alpha = self.stack.sections[self.cur], self.last_ref, self.last_alpha
        st = self.stack
        x0, y0 = self.um_to_view((0, 0))
        x1, y1 = self.um_to_view((st.canvas_w * st.pixel_um, -st.canvas_h * st.pixel_um))
        c.create_rectangle(x0, y0, x1, y1, outline="gray50", dash=(4, 4), tags="overlay")
        # The outlines (and the pivot cross) fade with their section's opacity: the canvas has no transparency, so each is drawn
        # in its colour dimmed toward the black background by the same weight the image gets (this section: the opacity
        # slider's value, the other one: its complement; with nothing to compare with, this section is at full strength).
        cur_color = shade("#ffe000", alpha if ref is not None else 1.0)
        if ref is not None:
            self.draw_outline(ref, shade("#00e5ff", 1 - alpha), dash=(5, 3))
        if self.redrawing():
            self.redraw_window.draw(cur_color)
        else:
            self.draw_outline(cur, cur_color)
        shown = self.shown(cur)
        px, py = self.um_to_view(cur.center + [shown.edit.dx_um, shown.edit.dy_um])
        c.create_line(px - 8, py, px + 8, py, fill=cur_color, tags="overlay")
        c.create_line(px, py - 8, px, py + 8, fill=cur_color, tags="overlay")
        self.draw_vertex_marks()
        if not self.redrawing():
            self.pieces.draw_overlay(cur)
        if cur.frame not in self.previews and self.loading_previews:
            box = c.create_text(vw / 2, vh / 2, text="Loading preview...", fill="white", font=("Segoe UI", max(10, min(28, int((vw - 80) / 11))), "bold"), tags="overlay")
            x0, y0, x1, y1 = c.bbox(box)
            c.create_rectangle(x0 - 30, y0 - 18, x1 + 30, y1 + 18, fill="#202020", outline="#808080", tags="overlay")
            c.tag_raise(box)
            c.create_text(vw / 2, y1 + 50, text=self.var_status.get(), fill="white", font=("Segoe UI", 14), width=max(vw - 40, 200),
                          justify="center", tags=("overlay", "loadtext"))

    # ---------------------------------------------------------------- outline editing

    HIT_PX = 8   # how close (screen pixels) a click must be to a vertex or an edge of the outline

    def edited_points(self, sec):
        """The points the mouse and keys edit: the section's outline, or, while it is in parts (Split outline), the part selected."""
        part = self.pieces.selected_part(sec)
        return sec.case_points if part is None else part

    def set_edited_points(self, sec, pts):
        if self.pieces.selected_part(sec) is None:
            sec.case_points = pts
        else:
            self.pieces.set_selected_part(sec, pts)

    def outline_view_points(self, sec):
        """The outline's vertices (edited_points) in canvas pixels, an (n, 2) array."""
        part = self.pieces.selected_part(sec)
        if part is not None:
            return self.pieces.part_view(sec, self.pieces.part) if len(part) and self.view else np.zeros((0, 2))
        P = sec.stack_points
        if not len(P) or not self.view:
            return np.zeros((0, 2))
        s, ox, oy = self.view
        px = self.stack.pixel_um
        return np.column_stack([ox + P[:, 0] / px * s, oy - P[:, 1] / px * s])

    def view_to_source(self, sec, x, y):
        """A canvas pixel as a point in the section's source coordinates (um), of the part of its outline being edited."""
        s, ox, oy = self.view
        px = self.stack.pixel_um
        stack_pt = np.array([(x - ox) / s * px, -(y - oy) / s * px])
        R, t = self.pieces.edit_base(sec)
        return np.linalg.solve(R, stack_pt - t)

    def stack_delta_to_source(self, sec, dx_um, dy_um):
        R, _ = self.pieces.edit_base(sec)
        return np.linalg.solve(R, np.array([dx_um, dy_um]))

    def hit_test(self, x, y):
        """('vertex', i) or ('edge', i, (x, y) nearest point on the edge from vertex i to the next) for a click at canvas pixel
        (x, y) near the current section's outline, else None. A vertex wins over an edge."""
        sec = self.stack.sections[self.cur]
        V = self.outline_view_points(sec)
        n = len(V)
        if not n or not self.on_shown_outline(sec, x, y):
            return None
        d = np.hypot(V[:, 0] - x, V[:, 1] - y)
        i = int(np.argmin(d))
        if d[i] <= self.HIT_PX:
            return ("vertex", i)
        best = None
        for j in range(n if n > 2 else 1):
            a, b = V[j], V[(j + 1) % n]
            ab = b - a
            L2 = float(ab @ ab)
            u = 0.0 if L2 == 0 else min(max(float((np.array([x, y]) - a) @ ab) / L2, 0.0), 1.0)
            q = a + u * ab
            dist = math.hypot(q[0] - x, q[1] - y)
            if dist <= self.HIT_PX - 2 and (best is None or dist < best[0]):
                best = (dist, j, (float(q[0]), float(q[1])))
        return ("edge", best[1], best[2]) if best else None

    def push_outline_undo(self, sec):
        """Remember the section's outline as it is, before a change to it, as a step of the one Undo history (with the alignment edits)."""
        if self.pieces.selected_part(sec) is not None:           # (a part of it, which is a piece)
            self.pieces.push_undo(sec)
            return
        self.undo.append(("outline", sec.frame, sec.case_points.copy()))
        if len(self.undo) > 500:
            self.undo.pop(0)

    def undo_outline_step(self, step):
        """Undo of an outline edit: put the section's outline back as it was, and show that section."""
        _tag, frame, points = step
        sec = self.by_frame(frame)
        if sec is None:
            return
        i = sec.index
        sec.case_points = points
        self.sel_outline, self.sel_vertices, self.odrag = False, set(), None
        if i != self.cur:
            self.select(i)
        self.refresh_list_item(i)
        self.draw_overlay()

    def drag_set(self, hit):
        """The outline's vertices a drag starting on `hit` (('vertex', i) or ('edge', i, ...)) would move: a point or line that is
        part of the selection moves the whole selection (with the line's two ends); one that is not moves alone."""
        sec = self.stack.sections[self.cur] if self.stack else None
        n = len(self.edited_points(sec)) if sec is not None else 0
        if hit is None or not n or hit[1] >= n:
            return []
        ends = {hit[1]} if hit[0] == "vertex" else {hit[1], (hit[1] + 1) % n}
        sel = self.sel_vertices if self.sel_outline else set()
        return sorted(sel | ends) if ends & sel else sorted(ends)

    def select_lines(self, lines):
        """Lines of the current outline (each by its first vertex) selected: their end points are the selected points."""
        n = len(self.edited_points(self.stack.sections[self.cur]))
        self.sel_lines = list(lines)
        self.sel_vertices = {v for k in lines for v in (k, (k + 1) % n)}

    def lines_selected(self):
        """The lines clicked, while they are still what is selected (another selection of points takes their place)."""
        sec = self.stack.sections[self.cur] if self.stack else None
        n = len(self.edited_points(sec)) if sec is not None else 0
        ends = {v for k in self.sel_lines for v in (k, (k + 1) % n)} if n else set()
        return self.sel_lines if self.sel_outline and self.sel_vertices and ends == self.sel_vertices else []

    def cut_lines(self):
        """The pair of places Split outline cuts through, ([line, ...], [line, ...]), or None (it finds the narrowest itself): two lines
        clicked, or a selection of points (a box dragged over a neck) that makes two runs of lines."""
        if not self.sel_outline or not self.sel_vertices:
            return None
        lines = self.lines_selected()
        if lines:
            return ([lines[0]], [lines[1]]) if len(lines) == 2 else None
        runs = outline_split.runs(len(self.edited_points(self.stack.sections[self.cur])), self.sel_vertices)
        return tuple(runs) if len(runs) == 2 else None

    def toggle_selected(self, hit):
        """Shift-click on the selected outline: that line or point added to the selection, or taken out of it."""
        if hit[0] == "edge":
            lines = self.lines_selected()
            same = outline_split.same_line(self.edited_points(self.stack.sections[self.cur]), hit[1])      # (a merge's line, there and back: both)
            self.select_lines([k for k in lines if k not in same] if hit[1] in lines else lines + [k for k in same if k not in lines])
        else:
            self.sel_vertices = self.sel_vertices ^ {hit[1]}
        self.draw_overlay()

    def draw_vertex_marks(self, provisional=None):
        """White squares on the current outline's vertices while it is selected or the pointer is within reach of it (the
        preview of what a click would select); selected vertices are red, the one under the pointer is orange and larger.
        `provisional` replaces the selection while a rubber band is being dragged. Also updates the Drawing panel's text
        (two lines, so the panel never needs to be wider)."""
        self.refresh_canvas_cursor()   # (the selection or the hover changed)
        if self.sync_picture_to_selection():
            return
        c = self.canvas
        c.delete("vmarks")
        sec = self.stack.sections[self.cur] if self.stack else None
        n = len(self.edited_points(sec)) if sec is not None else 0
        hover = self.hover if (sec is not None and n and self.hover is not None) else None
        if sec is not None and n and (self.sel_outline or hover is not None):
            selected = self.sel_vertices if provisional is None else provisional
            V = self.outline_view_points(sec)
            # (under the pointer: everything a drag from there would move, highlighted, its lines included)
            grab = set(self.drag_set(hover)) if hover is not None and provisional is None else set()
            for k in range(n if n > 1 else 0):
                if k in grab and (k + 1) % n in grab:
                    a, b = V[k], V[(k + 1) % n]
                    c.create_line(a[0], a[1], b[0], b[1], fill="white", width=3, tags=("overlay", "vmarks"))
            pair = self.cut_lines() if provisional is None else None
            for k in {k for run in pair for k in run} if pair else self.lines_selected() if provisional is None else ():
                a, b = V[k], V[(k + 1) % n]                  # (the lines selected; what Split outline would cut through)
                c.create_line(a[0], a[1], b[0], b[1], fill="red", width=3, tags=("overlay", "vmarks"))
            away = self.away_vertices(sec, V) if not self.sel_outline and self.pieces.parts() is None else ()
            for i, (x, y) in enumerate(V):
                if i in away:
                    continue
                red = i in selected
                over = i in grab
                half = 6 if over else 4
                c.create_rectangle(x - half, y - half, x + half, y + half,
                                   fill="red" if red else "#ff9900" if over else "white", outline="black",
                                   tags=("overlay", "vmarks"))
        if sec is None:
            info, sel_text = "", ""
        elif not n:
            d = self.pieces.parts()
            info, sel_text = f"Outline in {len(d['keys'])} parts" if d is not None else "This section has no outline.", ""
        elif not self.sel_outline:
            info, sel_text = f"Outline: {n} vertices", ""
        else:
            sel = len(self.sel_vertices if provisional is None else provisional)
            lines = len(self.lines_selected()) if provisional is None else 0
            info = f"Outline selected: {n} vertices"
            sel_text = f"{lines} line{'s' if lines != 1 else ''} selected" if lines else f"{sel} selected" if sel else ""
        self.var_draw_info.set(info)
        self.var_draw_sel.set(sel_text)

    def on_hover(self, event):
        """The pointer moved over the image (no button down): note whether it is within reach of the current outline's vertex
        or edge, and redraw the squares when that changes."""
        if self.odrag or self.drag or not self.stack or not self.view:
            return
        self.mod_shift, self.mod_ctrl = bool(event.state & 0x1), bool(event.state & 0x4)
        self.pointer_in_canvas = True
        if self.redrawing():
            self.hover = None
            self.refresh_canvas_cursor()
            return
        if self.pieces.active():
            self.pieces.on_hover(event)
            self.refresh_canvas_cursor()
            return
        sec = self.stack.sections[self.cur]
        hit = self.hit_test(event.x, event.y) if len(sec.case_points) else None
        hover = None if hit is None else (hit[0], hit[1])
        self.outside = self.outside_outline(event.x, event.y)
        if hover != self.hover:
            self.hover = hover
            self.draw_vertex_marks()
        self.refresh_canvas_cursor()

    def away_vertices(self, sec, V):
        """The vertices (V: in canvas pixels) of the outline's parts that are pieces moved or hidden: not marked, and not to be hit, until
        the outline is selected (the whole of it is shown then)."""
        gone = [self.pieces.src_to_view(sec, p.points).astype(np.float32).reshape(-1, 1, 2)
                for p in sec.pieces if p.placed and len(p.points) >= 3]
        return {i for i, (x, y) in enumerate(V) if any(cv2.pointPolygonTest(Q, (float(x), float(y)), True) > -1.0 for Q in gone)}

    def rest_view_points(self, sec):
        """The outline as shown (without its pieces moved or hidden), in canvas pixels."""
        P = self.shown(sec).rest_stack_points
        return np.array([self.um_to_view(p) for p in P]).reshape(-1, 2)

    def on_shown_outline(self, sec, x, y):
        """Whether (x, y) is by the outline as shown: a part of it moved or hidden is not there to be clicked."""
        if self.sel_outline or self.pieces.parts() is not None or sec.rest_points is sec.case_points:
            return True
        V = self.rest_view_points(sec).astype(np.float32)
        return len(V) >= 3 and abs(cv2.pointPolygonTest(V.reshape(-1, 1, 2), (float(x), float(y)), True)) <= self.HIT_PX + 2

    def outside_outline(self, x, y):
        """Whether canvas pixel (x, y) is outside the current section's outline (False when it has none: the whole picture is it)."""
        sec = self.stack.sections[self.cur] if self.stack else None
        if sec is None or len(sec.case_points) < 3 or not self.view:
            return False
        inside = self.pieces.in_parts(x, y)
        if inside is not None:
            return not inside
        V = self.rest_view_points(sec).astype(np.float32)
        return len(V) >= 3 and cv2.pointPolygonTest(V.reshape(-1, 1, 2), (float(x), float(y)), False) < 0

    def on_leave_canvas(self, _event=None):
        self.pointer_in_canvas = False
        self.outside = False
        if self.hover is not None:
            self.hover = None
            if self.stack and self.view:
                self.draw_vertex_marks()
        self.refresh_canvas_cursor()

    def on_left_press(self, event):
        """A plain left press: with the current outline selected, or on it, this works on the outline; anywhere else it moves
        the section as before (Shift rotates and Ctrl pans, so those never touch the outline)."""
        if getattr(self, "midline_pick", False):
            self.finish_midline_pick(event)
            return "break"
        if self.redrawing() and not event.state & 0x5:
            self.press(event, "pan")
            self.drag["part"] = (event.x, event.y)               # (a click, not a drag: a region taken in or left out)
            return
        if self.redrawing():
            return self.press(event, "rotate" if event.state & 0x1 else "pan")
        if self.pieces.active():
            return self.pieces.on_press(event)
        mode = "rotate" if event.state & 0x1 else "pan" if event.state & 0x4 else "move"
        if not self.stack or not self.view or mode != "move":
            self.press(event, mode)
            if self.sel_outline and self.stack and self.view:       # (a click, not a drag, on the outline: one more line or point)
                self.drag["add"] = self.hit_test(event.x, event.y)
            return
        sec = self.stack.sections[self.cur]
        if not len(sec.case_points):
            return self.press(event, mode)
        hit = self.hit_test(event.x, event.y)
        if not self.sel_outline and hit is None:
            # (outside the outline a plain drag rotates the section, as Shift-drag does; inside it moves it)
            self.press(event, "rotate" if self.outside_outline(event.x, event.y) else mode)
            if self.pieces.parts() is not None:                      # (a click, not a drag: that part of the split outline selected)
                self.drag["part"] = (event.x, event.y)
            return
        self.canvas.focus_set()
        ctx = {"x0": event.x, "y0": event.y, "moved": False, "kind": "none"}
        if hit is not None and hit[0] == "vertex":
            i = hit[1]
            if not self.sel_outline:
                self.sel_outline, self.sel_vertices = True, {i}
            elif i not in self.sel_vertices:
                self.sel_vertices = {i}
            ctx.update(kind="vertex", clicked=i, start=self.edited_points(sec).copy(), idx=sorted(self.sel_vertices))
        elif hit is not None and hit[0] == "edge":
            # (on a line: a click selects the outline; a drag moves the line, its two end points together, and with them the
            # selected points when the line is one of theirs: drag_set)
            if not self.sel_outline:
                self.sel_outline, self.sel_vertices = True, set()
            else:
                ctx["line"] = hit[1]                                 # (a click: this line selected)
            ctx.update(kind="edge", start=self.edited_points(sec).copy(), idx=self.drag_set(hit))
        elif hit is None:
            ctx.update(kind="rubber")
            self.prov_sel = set()
        self.odrag = ctx
        self.draw_vertex_marks()

    def on_double_click(self, event):
        """Double-click on a line of the current outline: add a vertex there."""
        if self.redrawing():
            return self.on_left_press(event)
        if self.pieces.active():
            return self.pieces.on_double(event)
        if not self.stack or not self.view or event.state & 0x5:
            return self.on_left_press(event)
        sec = self.stack.sections[self.cur]
        hit = self.hit_test(event.x, event.y) if len(sec.case_points) else None
        if hit is None or hit[0] != "edge":
            return self.on_left_press(event)
        j, (qx, qy) = hit[1], hit[2]
        self.push_outline_undo(sec)
        pts = self.edited_points(sec)
        self.set_edited_points(sec, np.insert(pts, j + 1, self.view_to_source(sec, qx, qy), axis=0))
        self.sel_outline, self.sel_vertices, self.odrag = True, {j + 1}, None
        self.canvas.focus_set()
        self.refresh_list_item(sec.index)
        self.draw_overlay()

    def outline_motion(self, event):
        d = self.odrag
        sec = self.stack.sections[self.cur]
        if not d["moved"] and math.hypot(event.x - d["x0"], event.y - d["y0"]) > 4:
            d["moved"] = True
            if d["kind"] in ("vertex", "edge"):
                self.push_outline_undo(sec)
                self.set_edited_points(sec, d["start"].copy())
        if not d["moved"]:
            return
        if d["kind"] in ("vertex", "edge"):
            s = self.view[0]
            px = self.stack.pixel_um
            delta = self.stack_delta_to_source(sec, (event.x - d["x0"]) / s * px, -(event.y - d["y0"]) / s * px)
            pts = d["start"].copy()
            pts[d["idx"]] += delta
            self.set_edited_points(sec, pts)
            self.draw_overlay()
        elif d["kind"] == "rubber":
            self.canvas.delete("rubber")
            self.canvas.create_rectangle(d["x0"], d["y0"], event.x, event.y, outline="white", dash=(3, 3),
                                         tags=("overlay", "rubber"))
            V = self.outline_view_points(sec)
            lo_x, hi_x = sorted((d["x0"], event.x))
            lo_y, hi_y = sorted((d["y0"], event.y))
            inside = (V[:, 0] >= lo_x) & (V[:, 0] <= hi_x) & (V[:, 1] >= lo_y) & (V[:, 1] <= hi_y)
            self.prov_sel = set(int(i) for i in np.flatnonzero(inside))
            self.draw_vertex_marks(provisional=self.prov_sel)

    def outline_release(self, event):
        d, self.odrag = self.odrag, None
        sec = self.stack.sections[self.cur]
        if d["kind"] == "vertex":
            if not d["moved"]:
                self.sel_vertices = {d["clicked"]}   # a click on a vertex: just that one
            else:
                self.refresh_list_item(sec.index)
        elif d["kind"] == "edge" and d["moved"]:
            self.refresh_list_item(sec.index)
        elif d["kind"] == "edge" and "line" in d:
            self.select_lines(outline_split.same_line(self.edited_points(sec), d["line"]))      # (a merge's line, there and back: both)
        elif d["kind"] == "rubber":
            self.canvas.delete("rubber")
            if d["moved"]:
                self.sel_vertices = set(self.prov_sel)   # the outline stays selected
            else:
                self.sel_outline, self.sel_vertices = False, set()   # a click on empty image: back to moving the section
                self.pieces.part_clicked(d["x0"], d["y0"])   # (in parts: on another part, that one selected)
        self.prov_sel = set()
        self.draw_overlay()

    def on_right_press(self, event):
        """A right press on a selected vertex of the outline opens a menu to delete it (as in NeuroInfo); anywhere else it
        starts a rotation, as before."""
        if self.redrawing():
            return self.press(event, "rotate")
        if self.pieces.active():
            return self.pieces.on_press(event, right=True)
        if self.stack and self.view and self.sel_outline and self.sel_vertices and not self.odrag and not self.drag:
            sec = self.stack.sections[self.cur]
            hit = self.hit_test(event.x, event.y) if len(sec.case_points) else None
            if hit is not None and hit[0] == "vertex" and hit[1] in self.sel_vertices:
                self.canvas.focus_set()
                n = len(self.sel_vertices)
                menu = tk.Menu(self.root, tearoff=0)
                menu.add_command(label=f"Delete {'point' if n == 1 else f'{n} points'} (can also use DEL key)",
                                 command=self.delete_selection)
                try:
                    menu.tk_popup(event.x_root, event.y_root)
                finally:
                    menu.grab_release()
                return "break"
        return self.press(event, "rotate")

    def delete_selection(self):
        """Delete: the selected vertices, or, with only the outline selected, the whole outline (after asking)."""
        sec = self.stack.sections[self.cur]
        n = len(self.edited_points(sec))
        if not (self.sel_outline and n):
            return
        if self.pieces.parts() is not None and (not self.sel_vertices or n - len(self.sel_vertices) < 3):
            self.pieces.remove_part()                       # (split: the whole of the part selected)
            return
        whole, asked = not self.sel_vertices, False
        if self.sel_vertices and n - len(self.sel_vertices) < 3:
            if not messagebox.askyesno(
                    "Delete the outline?", f"Deleting these {len(self.sel_vertices)} vertices would leave fewer than 3, "
                    "which is no longer an outline. Delete the whole outline instead?", icon="warning", parent=self.root):
                return
            whole, asked = True, True   # (that question already was the warning)
        if whole and not asked and not messagebox.askyesno(
                "Delete the whole outline?", f"Delete the entire outline of section {sec.index + 1} ({n} vertices)?"
                "\n\nUndo (Ctrl+Z) can bring it back.", icon="warning", parent=self.root):
            return
        self.push_outline_undo(sec)
        if whole:
            sec.case_points = np.zeros((0, 2))
            self.sel_outline = False
        else:
            keep = [i for i in range(n) if i not in self.sel_vertices]
            self.set_edited_points(sec, self.edited_points(sec)[keep])
        self.sel_vertices = set()
        self.refresh_list_item(sec.index)
        self.draw_overlay()

    def nudge_vertices(self, dx_um, dy_um):
        sec = self.stack.sections[self.cur]
        self.key_undo(("points", sec.frame, frozenset(self.sel_vertices)), lambda: self.push_outline_undo(sec))
        pts = self.edited_points(sec).copy()
        pts[sorted(self.sel_vertices)] += self.stack_delta_to_source(sec, dx_um, dy_um)
        self.set_edited_points(sec, pts)
        self.refresh_list_item(sec.index)
        self.draw_overlay()

    def draw_crosshair(self, rgb):
        """One-pixel dashed vertical and horizontal lines meeting at the centre of the stack canvas (so they move with the image
        when it is panned or zoomed, and may be out of view), blended into the picture at 50% white (the canvas cannot draw
        see-through lines, so they are put into the image itself)."""
        h, w = rgb.shape[:2]
        s, ox, oy = self.view
        cx, cy = int(round(ox + self.stack.canvas_w / 2 * s)), int(round(oy + self.stack.canvas_h / 2 * s))
        dash = 3   # pixels on, then as many off
        if 0 <= cx < w:
            on_y = (np.arange(h) // dash) % 2 == 0
            rgb[on_y, cx] = (rgb[on_y, cx] // 2 + 128).astype(np.uint8)
        if 0 <= cy < h:
            on_x = (np.arange(w) // dash) % 2 == 0
            rgb[cy, on_x] = (rgb[cy, on_x] // 2 + 128).astype(np.uint8)

    def shown(self, sec):
        """The section as drawn: itself, or, while the leveling's preview is on, a copy placed as its Apply would place it (only
        the picture, its outline and its pivot cross; editing works on the section as it is)."""
        row = self.level_preview.get(sec.frame) if self.level_preview else None
        if row is None:
            return sec
        s = copy.copy(sec)
        s.edit = step4_level.corrected_edit(sec, row)
        return s

    def draw_outline(self, sec, color, dash=None):
        if self.stack and sec is self.stack.sections[self.cur] and self.pieces.parts() is not None:
            self.pieces.draw_parts(sec, color)
            return
        sec = self.shown(sec)       # (the whole outline while it is selected for editing; else without its pieces moved or hidden)
        pts = sec.stack_points if self.sel_outline and sec.index == self.cur else sec.rest_stack_points
        if len(pts) < 2:
            return
        coords = []
        for p in np.vstack([pts, pts[:1]]):
            coords.extend(self.um_to_view(p))
        self.canvas.create_line(*coords, fill=color, width=2, dash=dash, tags="overlay")
        if sec.index != self.cur:                           # (its pieces that were moved, where they are now)
            for p in sec.pieces:
                if p.placed and not p.hidden and len(p.points) >= 3:
                    Q = sec.piece_points(p)
                    self.canvas.create_line(*[v for q in np.vstack([Q, Q[:1]]) for v in self.um_to_view(q)], fill=color, width=2,
                                            dash=dash, tags="overlay")

    # ---------------------------------------------------------------- export

    def origin_agreement(self, unchecked):
        """How closely the sections located directly on the scans of `unchecked` sections agree on their origin: the largest difference
        (px, in x or y) among them within any one of those scans, or None if no scan has two such sections."""
        spread = None
        for path in {s.source_path for s in unchecked}:
            origins = np.array([s.czi_origin for s in self.stack.sections
                                if s.source_path == path and s.czi_origin is not None and not s.czi_assumed], float)
            if len(origins) >= 2:
                d = float(np.ptp(origins, axis=0).max())
                spread = d if spread is None else max(spread, d)
        return spread

    def ask_channels(self):
        """Which channels to export: a window with a box for each, those shown on the screen now ticked (user, 2026-12-31). Their numbers;
        None: canceled. A stack of one channel isn't asked about."""
        n = self.stack.channels
        shown = [bool(vis.get()) for vis, _lo, _hi in self.chan_vars][:n]
        shown += [True] * (n - len(shown))
        if n < 2:
            return tuple(range(n))
        dlg = tk.Toplevel(self.root)
        dlg.withdraw()
        dlg.title("Export JPX")
        dlg.resizable(False, False)
        dlg.transient(self.root)
        body = ttk.Frame(dlg, padding=16)
        body.pack(fill=tk.BOTH, expand=True)
        ttk.Label(body, text="Channels to export").pack(anchor=tk.W, pady=(0, 6))
        boxes, answer = [], [None]

        def changed():
            go.configure(state="normal" if any(v.get() for v in boxes) else "disabled")
        for c in range(n):
            ch = self.stack.channel_info[c] if c < len(self.stack.channel_info) else ns.ChannelInfo(f"channel {c}", (255, 255, 255))
            row = ttk.Frame(body)
            row.pack(anchor=tk.W, pady=1)
            boxes.append(tk.BooleanVar(dlg, shown[c]))
            ttk.Checkbutton(row, variable=boxes[c], command=changed).pack(side=tk.LEFT)
            tk.Frame(row, width=14, height=14, bg="#%02x%02x%02x" % tuple(ch.color[:3]), highlightthickness=1,
                     highlightbackground="gray40").pack(side=tk.LEFT, padx=(0, 6))
            name = ttk.Label(row, text=ch.name)
            name.pack(side=tk.LEFT)
            name.bind("<Button-1>", lambda e, v=boxes[c]: (v.set(not v.get()), changed()))
        ttk.Label(body, text="Those shown on the screen are ticked. The pixel values are\nwritten as they are, whatever the brightness sliders say.",
                  foreground="gray30", justify=tk.LEFT).pack(anchor=tk.W, pady=(8, 0))
        bar = ttk.Frame(body)
        bar.pack(fill=tk.X, pady=(12, 0))

        def done():
            if any(v.get() for v in boxes):
                answer[0] = tuple(c for c, v in enumerate(boxes) if v.get())
                dlg.destroy()
        ttk.Button(bar, text="Cancel", command=dlg.destroy).pack(side=tk.RIGHT)
        go = ttk.Button(bar, text="Continue...", command=done)
        go.pack(side=tk.RIGHT, padx=8)
        changed()
        dlg.bind("<Escape>", lambda e: dlg.destroy())
        dlg.bind("<Return>", lambda e: done())
        dlg.geometry(f"+{self.root.winfo_rootx() + 60}+{self.root.winfo_rooty() + 60}")      # (on the window's own monitor)
        dlg.deiconify()
        hold_input(dlg)
        go.focus_set()
        self.root.wait_window(dlg)
        return answer[0]

    def export_dialog(self):
        if not self.stack or self.busy or self.refuse_read_only("export"):
            return
        # (Step 6 closes once the export is written: cells being found there, or not saved, asked about first)
        if not atlas_step5.ok_to_stop_detection(self.root, (getattr(self, "atlas", None) or {}).get("sia"), cells=True):
            return
        stop_check = False      # (the check of the positions is stopped for the export, once the file is chosen)
        unchecked = [s for s in self.stack.sections if s.czi_assumed]
        if unchecked:
            # A section's position on its scan can be one that was only assumed (the scan's shared origin): the picture exported is rendered
            # from the scan at that position, so an unchecked one could be a few pixels off. The export waits until they are checked.
            running = False if self.check_incomplete else self.start_verify()
            if running:
                spread = self.origin_agreement(unchecked)
                agree = (f"The sections that were located directly on those scans agree on their origin to within {spread:.1f} px, "
                         if spread is not None else "The sections that were located directly on those scans agree on their origin, ")
                if not messagebox.askyesno(
                        "Section positions are still being checked",
                        f"The positions of {len(unchecked)} section(s) on their slide scans haven't been checked against their own frames "
                        "yet. The check is running (see the status line).\n\n"
                        "These sections were given the origin that the others on their scan agree on. " + agree +
                        "so a scan's origin appears highly consistent between its sections, and the positions are probably right: it is "
                        "probably fine to export now.\n\n"
                        "If you export now, the check is stopped and these positions are saved as unchecked; they are checked when the "
                        "exported file is opened. A position the check would have moved by more than 3 px is not corrected in the export "
                        "until then.\n\nExport now? (No: wait for the check to finish, and export again.)", parent=self.root):
                    return
                stop_check = True
            elif not messagebox.askyesno(
                    "Section positions not checked",
                    f"The positions of {len(unchecked)} section(s) on their slide scans haven't been checked, and can't be checked "
                    "now (the check is off in File > Options, or it couldn't run). An exported picture is rendered from the scan at the "
                    "assumed position, so it could be a few pixels off.\n\nExport anyway?", icon="warning", parent=self.root):
                return
        print("Preparing for JPX export", flush=True)   # (the checks and questions below can take a few seconds to appear)
        st = self.stack
        try:
            quality = float(self.var_quality.get())
        except ValueError:
            messagebox.showerror("Quality", "Quality must be a number of dB, e.g. 60.", parent=self.root)
            return
        try:
            spacing = float(self.var_spacing.get())
        except ValueError:
            spacing = 0.0
        if spacing <= 0 and not st.z_spacing_um:
            if not messagebox.askyesno(
                    "No distance between sections",
                    "The distance between adjacent sections (\u00b5m) is empty. NeuroInfo needs it to make a reconstruction, and "
                    "Step 6 to place the sections in the atlas.\n\nYou can export without it and add it later: Step 6 asks for it "
                    "when it opens, or type it in the distance field here. Either way it is written into the exported JPX in place, "
                    "without exporting again.\n\nExport without a distance?", icon="warning", parent=self.root):
                return
        if spacing > 0:
            st.z_spacing_um = spacing
        keep = self.ask_channels()
        if keep is None:
            return
        self.export_keep = keep if len(keep) < st.channels else None
        exp = st      # (the stack to export: with the canvas fitted to the sections, a copy of it, when that is asked for)
        if not st.jpx_path and self.var_fit.get():
            try:
                margin = float(self.var_margin.get()) / 100
                if not 0 <= margin <= 1:
                    raise ValueError
            except ValueError:
                messagebox.showerror("Margin", "The margin must be a number of percent between 0 and 100, e.g. 10.", parent=self.root)
                return
            exp, note = ns.fitted_copy(st, margin)
            print(note, flush=True)
        exp_all, exp = exp, ns.with_channels(exp, keep)
        # (how the fitting moved the sections and the canvas's centre, stack um: Step 6's work made before the export is moved by
        # it afterwards, export_finished; zero when the canvas is kept)
        moved = next(((e.t - s.t) for e, s in zip(exp.sections, st.sections) if not s.placeholder), np.zeros(2)) \
            if exp_all is not st else np.zeros(2)
        self.export_shift = (np.asarray(moved, float),
                             np.array([(exp.canvas_w - st.canvas_w) / 2 * st.pixel_um, -(exp.canvas_h - st.canvas_h) / 2 * st.pixel_um]))
        self.export_reduction = 1
        if ns.can_halve(st):
            half = self.var_half.get()
            try:
                size = ns.frame_bytes(exp)
            except (OSError, ValueError):
                size = 0                              # (the export says what is wrong with the file)
            if not half and size >= ns.ENCODE_LIMIT:
                if not messagebox.askokcancel(
                        "Too big for full resolution",
                        f"At full resolution each section is {exp.canvas_w} x {exp.canvas_h} px with {exp.channels} channels, {size / 1e9:.1f} GB "
                        f"before compression. A JPX can be written with at most {ns.ENCODE_LIMIT / 1e9:.1f} GB per section.\n\n"
                        f"Export at half resolution instead ({st.pixel_um * 2:.4g} \u00b5m per pixel)? The alignment is the same, and the "
                        "images themselves are not changed.", parent=self.root):
                    return
                half = True
                self.var_half.set(True)
            if half:
                exp = ns.half_resolution(exp)
                self.export_reduction = exp.source_reduction
                print(f"at half resolution: {exp.canvas_w} x {exp.canvas_h} px, {exp.pixel_um:g} um per pixel", flush=True)
        rerender_all = self.var_rerender.get() or not st.jpx_path   # (a stack made from slide scans has no frames to copy)
        todo = [s for s in st.sections if s.renderable and (rerender_all or s.dirty)]   # (others: frames copied as they are)
        if not st.changed and self.export_keep is None:   # (also when "re-render unchanged sections too" would still write every image)
            same = ("every image would be re-rendered, but with the same placement as before" if rerender_all
                    else "the images would be copied unchanged")
            from_neuroinfo = bool(getattr(st, "case_file", ""))
            if from_neuroinfo:
                # a stack made from NeuroInfo's own files: the export is worth making even so, which the question says
                text = ("No section has been edited since this file was opened, but this stack was made from NeuroInfo's own files "
                        f"({st.case_file} and the reconstruction .xml), so an export is still worthwhile: it writes the alignment and each "
                        "section's outline into the new JPX's metadata, together with where each section lies on its slide scan (which "
                        "NeuroInfo's files do not record). Reopening it in this program is then faster, because the positions on the scans "
                        "need no re-locating, and it no longer needs the .h5 and reconstruction .xml files. NeuroInfo can open the .jpx "
                        "as an image stack.\n\n"
                        f"({same[0].upper() + same[1:]}.)\n\nExport?")
            else:
                text = ("No section has been edited since this file was opened, so an export would be a copy "
                        f"of it ({same}).\n\nExport anyway?")
            if not messagebox.askyesno("Nothing edited" if from_neuroinfo else "Nothing changed", text, parent=self.root):
                return
        bad = exp.out_of_canvas()
        if bad and not messagebox.askyesno(
                "Sections past the canvas edge",
                "Some outlines extend past the edge of the canvas. Any part of a section's image out there will be cut off. "
                "If only the outline hangs over and the image is inside the canvas, nothing is lost and you can export as it is; "
                "otherwise move the section or edit its outline so it stays inside.\n\n"
                + "\n".join(f"Section {s.index + 1}{self.scene_note(s)}: {o:.0f} um past the edge" for s, o in bad)
                + "\n\nExport anyway?", parent=self.root):
            return
        missing = [s.name for s in todo if not s.source_path]
        if missing:
            messagebox.showerror("Source images missing", "Can't re-render:\n" + "\n".join(missing),
                                 parent=self.root)
            return
        online = [s for s in todo if any(ns.is_online_only(f) for f in source_files(s))]
        if online and not messagebox.askyesno(
                "Download from OneDrive?",
                f"{len(online)} section image(s) ({human_gb(sum(os.path.getsize(f) for s in online for f in source_files(s) if ns.is_online_only(f)))}) "
                "are online-only and will be downloaded to re-render them. Continue?", parent=self.root):
            return
        planned = "" if st.jpx_path else atlas_step5.planned_jpx_of(self)     # (named in Step 6 before this export)
        if st.jpx_path:
            folder, name = st.folder, os.path.basename(st.jpx_path)
        elif planned:
            folder, name = os.path.dirname(planned), os.path.basename(planned)
        else:
            # (a stack made from a project: the project's folder and name, as Step 6 suggests them. Not the stack's folder, which is
            # its first image's: for a Leica project, a Metadata folder deep inside the LAS X project, beside the .xlif files)
            folder, name = atlas_step5.suggested_jpx_name(self)
        tidy = atlas_step5.make_folder_for_dialog(folder)       # (the project's JhouSectionAssembler folder, made only for the dialog)
        out = filedialog.asksaveasfilename(
            parent=self.root, title="Export JPX", initialdir=folder, initialfile=name,
            defaultextension=".jpx",   # (the dialog asks before overwriting)
            filetypes=[("JPX stacks", "*.jpx")])
        if not out or os.path.normcase(os.path.dirname(os.path.abspath(out))) != os.path.normcase(os.path.abspath(folder)):
            tidy()          # (canceled, or put elsewhere: the folder made for the dialog goes again if it is still empty)
        if not out:
            return
        if self.export_keep is not None and st.jpx_path and os.path.normcase(os.path.abspath(out)) == os.path.normcase(os.path.abspath(st.jpx_path)):
            gone = ", ".join(ch.name for c, ch in enumerate(st.channel_info) if c not in keep)
            if not messagebox.askyesno("Channels will be lost", f"This replaces {os.path.basename(out)}, the file that is open, with one that "
                                       f"doesn't have: {gone}.\n\nExport under another name to keep them.\n\nReplace it?", icon="warning",
                                       default=messagebox.NO, parent=self.root):
                return
        cells = atlas_step5.cells_outdated_by_export(self, out)
        if cells and not messagebox.askyesno("Detected cells will not fit", cells, icon="warning", default=messagebox.NO,
                                             parent=self.root):
            return
        try:                    # (the distance the JPX had: Step 6's work made on it is moved to fit if the export changes it)
            self.export_old_spacing = ns.read_xmp_spacing(out) if os.path.isfile(out) else 0.0
        except Exception:
            self.export_old_spacing = 0.0
        self.check_stopped_for_export = False
        if stop_check and self.verifying:
            # (stopped only now that the export is going ahead; the sections being checked finish, which takes a few seconds)
            self.stop_event_verify.set()
            self.check_stopped_for_export = True
            self.var_status.set("Stopping the position check for the export...")
            t_wait = time.time()
            while self.verifying and time.time() - t_wait < 20:
                self.root.update()
                time.sleep(0.05)
        self.busy = True
        self.stop_event.clear()
        self.button_cancel.config(state="normal")
        self.update_cursor()
        self.var_status.set(f"Exporting to {out} ...")
        self.export_progress = ExportProgressDialog(self, out, export_weights(exp, rerender_all))

        def progress(i, n, name):
            self.msgs.put(("progress", (i, n, f"Exporting: {name} ({i + 1} of {n})...")))

        def finished(i):
            self.msgs.put(("export_section_done", i))

        def work():
            t0 = time.time()
            log, close_log = open_export_log(
                f"Export to {out}: {len(exp.sections)} sections, "
                + (f"channels {', '.join(ch.name for ch in exp.channel_info)} only, " if self.export_keep is not None else "")
                + ("every one re-rendered" if rerender_all else "only the edited ones re-rendered, the rest "
                   + ("written again with fewer channels" if exp.frame_channels else "copied")))
            try:
                ns.export_stack(exp, out, quality_db=quality, rerender_all=rerender_all,
                                log=log, progress=progress,
                                stop_event=self.stop_event, parallel=export_parallel(), finished=finished)
                log(f"Export finished in {time.time() - t0:.0f} s")
                self.msgs.put(("export_done", (out, None, time.time() - t0)))
            except ns.UserCanceled:
                log(f"Export canceled after {time.time() - t0:.0f} s")
                self.msgs.put(("export_done", (out, "canceled", 0)))
            except Exception as e:
                import traceback
                log(f"Export failed after {time.time() - t0:.0f} s: {type(e).__name__}: {e}")
                log(traceback.format_exc().rstrip())
                self.msgs.put(("export_done", (out, str(e), 0)))
            finally:
                close_log()

        threading.Thread(target=work, daemon=True).start()

    def warn_order_vs_step6(self):
        """The order of the sections changed (moved, deleted, a placeholder added): atlas transforms saved by Step 6 are numbered by
        the sections' places in the stack, so they no longer fit the sections they were made for. Said once per session."""
        if getattr(self, "warned_order_step6", False) or self.stack is None:
            return
        jpx = self.stack.jpx_path or atlas_step5.planned_jpx_of(self)
        if not jpx:
            return
        folders, _saves = atlas_step5.step6_work_of(jpx)
        if not folders:
            return
        self.warned_order_step6 = True
        messagebox.showwarning(
            "The order changed after Step 6",
            "Step 6 saved atlas transforms for this stack (" + ", ".join(d.name for d in folders[:4]) + "). They are numbered by "
            "each section's place in the stack, so with the sections moved, added or deleted, those transforms now belong to the "
            "wrong sections.\n\nUndo the change to keep them fitting, or redo the atlas alignment in Step 6 afterwards.",
            parent=self.root)

    def after_export_rename(self, out):
        """Exported to another name than the one Step 6 was given before the export (planned_jpx): offer to rename what Step 6
        made under that name (its transforms folders, files and unsaved edits) to go with the JPX made now. The project's planned
        JPX is the exported one from now on."""
        planned = atlas_step5.planned_jpx_of(self)
        if not planned:
            return
        out = os.path.normpath(out)
        same = os.path.normcase(os.path.abspath(planned)) == os.path.normcase(os.path.abspath(out))
        if not same:
            folders, saves = atlas_step5.step6_work_of(planned)
            if folders or saves:
                what = [f"the transforms folder {d.name}" for d in folders] + (["unsaved Step 6 edits"] if saves else [])
                if messagebox.askyesno(
                        "Step 6's work under another name",
                        f"Step 6 was used before this export, with the stack named {os.path.basename(planned)}; it was exported as "
                        f"{os.path.basename(out)}. NeuroInfo pairs transforms with a JPX by its name, so what Step 6 made under the "
                        f"old name won't go with this JPX:\n\n- " + "\n- ".join(what) +
                        f"\n\nRename them to go with {os.path.basename(out)}?", parent=self.root):
                    done = atlas_step5.rename_step6_work(planned, out)
                    messagebox.showinfo("Step 6's work renamed", "\n".join(done) or "Nothing needed renaming.", parent=self.root)
        atlas_step5.set_planned_jpx(self, out)

    def export_finished(self, out, error, seconds):
        if getattr(self, "export_progress", None) is not None:
            self.export_progress.close()
            self.export_progress = None
        self.busy = False
        self.button_cancel.config(state="disabled")
        self.update_cursor()
        resume_check = getattr(self, "check_stopped_for_export", False)
        self.check_stopped_for_export = False

        def resume():
            """An export that did not happen: the position check that was stopped for it goes on."""
            if resume_check and self.var_verify.get() and getattr(self, "start_verify", None):
                self.check_incomplete = False
                self.start_verify()
        if error == "canceled":
            self.var_status.set("Export canceled; nothing was written.")
            resume()
            return
        if error:
            self.var_status.set("Export failed.")
            messagebox.showerror("Export failed", error, parent=self.root)
            resume()
            return
        self.progress.config(value=self.progress["maximum"])
        add_recent(out)   # the exported file joins the File > Open recent list (an existing entry just moves to the top)
        # (Step 6, if open, was showing the stack as it was before: closed now, its edits kept, before they are renamed or moved)
        atlas_step5.close_atlas_view(self)
        planned = atlas_step5.planned_jpx_of(self)
        self.after_export_rename(out)
        old_dz, new_dz = getattr(self, "export_old_spacing", 0.0), float(self.stack.z_spacing_um or 0.0)
        self.export_old_spacing = 0.0
        if old_dz and new_dz and abs(old_dz - new_dz) > 1e-6:
            done = atlas_step5.respace_step6_work(out, old_dz, new_dz)
            if done:
                messagebox.showinfo(
                    "Step 6's work changed to fit", f"The JPX had {old_dz:g} µm between sections and now has {new_dz:g} µm. What "
                    "Step 6 made for it was changed to match, so the sections stay where they were in the atlas:\n\n- " +
                    "\n- ".join(done), parent=self.root)
        d, dc = getattr(self, "export_shift", (np.zeros(2), np.zeros(2)))
        self.export_shift = (np.zeros(2), np.zeros(2))
        if np.any(np.abs(d) > 1e-6):
            # (the canvas was fitted to the sections, which moved them on it: Step 6's work made before, moved to fit; under the
            # old name too when it was not renamed)
            done = atlas_step5.shift_step6_work(out, d, dc)
            if planned and os.path.normcase(os.path.abspath(planned)) != os.path.normcase(os.path.abspath(out)):
                done += atlas_step5.shift_step6_work(planned, d, dc)
            if done:
                messagebox.showinfo(
                    "Step 6's work moved to fit", "The export fitted the canvas to the sections, which moved them on it by "
                    f"{d[0]:+.0f} µm across and {-d[1]:+.0f} µm down. What Step 6 made before the export was moved to "
                    "match, so the sections stay where they were in the atlas:\n\n- " + "\n- ".join(done), parent=self.root)
        self.var_status.set(f"Exported {os.path.basename(out)} in {seconds:.0f} s. The window now shows the exported file; "
                            "later exports build on it, and your original is unchanged.")
        # Continue from the exported file, so later exports only re-render later changes
        keep_view, cur = self.view, self.cur
        # (the canvas fitted to the sections moved them on it by d: the view moved with them, so they stay where they were on the
        # screen, instead of jumping by that much; a view fitted to the window is fitted again, to the new canvas)
        if keep_view is not None and getattr(self, "fitted", False):
            keep_view = None
        elif keep_view is not None and np.any(np.abs(d) > 1e-6):
            s, ox, oy = keep_view
            px = self.stack.pixel_um
            keep_view = (s, ox - d[0] / px * s, oy + d[1] / px * s)
        n, self.export_reduction = getattr(self, "export_reduction", 1), 1
        if keep_view is not None and n > 1:           # (exported at half resolution: the same place, in pixels twice as large)
            keep_view = (keep_view[0] * n, *keep_view[1:])
        # The exported file's frames are the sections in their order now (frame k = place k), whatever frames of the opened file they
        # were: the pictures already loaded are filed under the new numbers. (Kept under the old ones, a section moved since the stack
        # was opened showed another section's picture under its own outline.)
        renumber = {sec.frame: k for k, sec in enumerate(self.stack.sections)}
        keep_previews = {renumber[f]: (pv[0], pv[1] / n, pv[2] / n) for f, pv in self.previews.items() if f in renumber}
        keep_frames = {renumber[f] for f in self.frame_previews if f in renumber}
        try:
            stack = ns.open_stack(out)
        except Exception as e:
            messagebox.showwarning("Exported", f"Exported, but couldn't reopen it: {e}", parent=self.root)
            return
        keep, self.export_keep = getattr(self, "export_keep", None), None
        if keep is not None:              # (exported with some of the channels: the window goes on with those, as bright and as visible as they were)
            keep_previews = {f: (pv[0][..., list(keep)], *pv[1:]) for f, pv in keep_previews.items()}
            look = [[v.get() for v in self.chan_vars[c]] for c in keep]
            self.levels = [[lo, hi] for _vis, lo, hi in look]
        self.stack = stack
        if keep is not None:
            self.build_channel_controls()
            for (vis, _lo, _hi), (on, *_rest) in zip(self.chan_vars, look):
                vis.set(on)
        self.previews, self.frame_previews, self.view, self.cur = keep_previews, keep_frames, keep_view, cur
        self.__dict__.pop("display_cache", None)
        self.undo, self.redo = [], []
        self.sel_outline, self.sel_vertices, self.odrag = False, set(), None
        self.root.title(f"JPX aligner - {os.path.basename(out)}")
        self.update_spacing_entry()
        self.refresh_list()
        self.update_controls()
        if self.view is not None:
            self.view = self.clamp_view(self.view)        # (the canvas may be smaller now)
        self.redraw(fit_if_needed=True)
        self.root.after_idle(lambda: self.report_export_time(out, seconds, len(stack.sections)))

    def report_export_time(self, out, seconds, n_sections):
        """The time an export took, in a dialog that stays until it is closed (the progress window shows it only for a moment)."""
        took = f"{int(seconds // 60)} min {seconds % 60:.0f} s" if seconds >= 60 else f"{seconds:.0f} s"
        each = f" ({seconds / n_sections:.1f} s per section)" if n_sections else ""
        messagebox.showinfo("Export finished", f"Exported {os.path.basename(out)}\n\nin {took}{each}.\n\n"
                            "The export log (Tools > Open the log folder) has the details.", parent=self.root)

    # ---------------------------------------------------------------- run

    def open_settings(self):
        """File > Settings...: the assembler's Settings (the start window's too): the atlas Step 6 draws, and the logs."""
        import assembler_settings
        assembler_settings.settings_dialog(self.root, assembler_settings.updater())

    def open_log_folder(self):
        """Tools > Open the log folder: an Explorer window on the folder the program keeps its logs, settings and picture cache in (the export
        log is shown selected when there is one)."""
        folder, log = os.path.dirname(EXPORT_LOG), EXPORT_LOG
        try:
            os.makedirs(folder, exist_ok=True)
            try:            # (a Microsoft Store Python keeps what it writes under AppData in its own folder: Explorer is shown that one)
                from app_identity import visible_path   # (in src, above this folder; not in the packaged .exe)
                folder, log = visible_path(folder), visible_path(log)
            except ImportError:
                pass
            if sys.platform.startswith("win"):
                import subprocess
                if os.path.isfile(log):
                    subprocess.Popen(["explorer", "/select,", os.path.normpath(log)])      # (explorer reports failure even when it works)
                else:
                    os.startfile(folder)
            else:
                import subprocess
                subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", folder])
        except OSError as e:
            messagebox.showwarning("Log folder", f"Couldn't open {folder}: {e}", parent=self.root)

    # ---------------------------------------------------------------- Tools > Analyze project

    ANALYSIS_COLUMNS = (
        ("#", 45, "e"), ("Slide (source image)", 260, "w"), ("Scene", 60, "e"), ("Position", 190, "w"),
        ("Centroid in the stack (um)", 190, "e"), ("Centroid in the stack (px)", 190, "e"),
        ("Centroid in the section's own coordinates (um)", 290, "e"), ("Centroid on the slide (px)", 190, "e"),
        ("Rotation (deg)", 110, "e"), ("Mirrored", 80, "w"), ("Outline points", 110, "e"))   # (widths at 96 dpi)

    @staticmethod
    def polygon_centroid(P):
        """The centroid of the area of a closed polygon (the mean of the vertices if the area is degenerate)."""
        P = np.asarray(P, float)
        if len(P) < 3:
            return P.mean(0) if len(P) else None
        x, y = P[:, 0], P[:, 1]
        x1, y1 = np.roll(x, -1), np.roll(y, -1)
        cross = x * y1 - x1 * y
        area = cross.sum() / 2
        if abs(area) < 1e-9:
            return P.mean(0)
        return np.array([((x + x1) * cross).sum() / (6 * area), ((y + y1) * cross).sum() / (6 * area)])

    def analysis_rows(self):
        """One row per section: where it lies, in the stack and (for a slide scan) on the slide."""
        st = self.stack
        rows = []
        for s in st.sections:
            slide = source_label(s.source_path) if s.source_path else "(placeholder)" if s.placeholder else "(source image not found)"
            czi = s.source_path.lower().endswith(".czi")
            scene, where, slide_xy = "", "", ""
            if czi:
                if s.czi_origin is None:
                    where = "not located on the scan"
                else:
                    where = "origin shared with its scan" if s.czi_assumed else "located on the scan"
                    try:
                        scene = str(ns.czi_scene_of(s, st) + 1)
                    except Exception:
                        pass
            elif s.source_path:
                where = "own image file"
            c_src = self.polygon_centroid(s.case_points) if len(s.case_points) else None
            c_stack = self.polygon_centroid(s.stack_points) if len(s.case_points) else None
            stack_um = stack_px = src_um = ""
            if c_stack is not None:
                stack_um = f"{c_stack[0]:.1f}, {c_stack[1]:.1f}"
                stack_px = f"{c_stack[0] / st.pixel_um:.0f}, {-c_stack[1] / st.pixel_um:.0f}"
                src_um = f"{c_src[0]:.1f}, {c_src[1]:.1f}"
                if czi and s.czi_origin is not None:
                    slide_xy = f"{c_src[0] / st.pixel_um + s.czi_origin[0]:.0f}, {-c_src[1] / st.pixel_um + s.czi_origin[1]:.0f}"
            rows.append((s.index + 1, slide, scene, where, stack_um, stack_px, src_um, slide_xy,
                         f"{-s.rotation_deg:+.2f}", "yes" if s.mirrored else "no", len(s.case_points)))
        return rows

    def build_czi_tab(self, parent):
        """The fourth tab of the analysis window: everything the slide scan (.czi) says about itself. A table gives each scene's stage
        position and size (from the scan's metadata) beside its pixel box on the slide grid, with the tiles it was made of. Below it a
        tree holds the rest, in six parts: the metadata XML; the file header; the scenes as the reader sees them (objective, channels,
        pixel size, time); the directory of every stored tile (a tile opens to its own metadata, with its stage position); the attachments
        (label, preview, thumbnail, time stamps, ...); and the layout of the file's segments. The tree can be searched. The scan is picked
        at the top when the stack uses more than one."""
        st = self.stack
        tab = ttk.Frame(parent)
        scans = sorted({s.source_path for s in st.sections if s.source_path and s.source_path.lower().endswith(".czi")})
        if not scans:
            ttk.Label(tab, padding=20, justify=tk.LEFT, text="None of this stack's sections come from a slide scan (.czi).").pack(anchor="w")
            return tab
        scale = self.root.winfo_fpixels("1i") / 96
        top = ttk.Frame(tab, padding=(6, 6, 6, 0))
        top.pack(fill=tk.X)
        ttk.Label(top, text="Scan:").pack(side=tk.LEFT)
        pick = tk.StringVar(tab, scans[0])
        combo = ttk.Combobox(top, textvariable=pick, values=scans, state="readonly", width=70)
        combo.pack(side=tk.LEFT, padx=6, fill=tk.X, expand=True)
        info = ttk.Label(top, foreground="gray30")
        info.pack(side=tk.LEFT, padx=6)
        paned = ttk.PanedWindow(tab, orient=tk.VERTICAL)
        paned.pack(fill=tk.BOTH, expand=True, padx=6, pady=6)
        ttk.Style(tab).configure("Czi.Treeview", rowheight=round(22 * scale))

        def scrolled(parent_, tv):
            ys = ttk.Scrollbar(parent_, orient=tk.VERTICAL, command=tv.yview)
            xs = ttk.Scrollbar(parent_, orient=tk.HORIZONTAL, command=tv.xview)
            tv.configure(yscrollcommand=ys.set, xscrollcommand=xs.set)
            parent_.rowconfigure(0, weight=1)
            parent_.columnconfigure(0, weight=1)
            tv.grid(row=0, column=0, sticky="nsew")
            ys.grid(row=0, column=1, sticky="ns")
            xs.grid(row=1, column=0, sticky="ew")

        scene_cols = [("Scene", 55, "e"), ("Name", 100, "w"), ("Stage centre X (um)", 135, "e"), ("Stage centre Y (um)", 135, "e"),
                      ("Stage width (um)", 115, "e"), ("Stage height (um)", 115, "e"), ("Pixel box X0", 95, "e"), ("Pixel box Y0", 95, "e"),
                      ("Pixel width", 85, "e"), ("Pixel height", 85, "e"), ("Tile columns", 90, "e"), ("Tile rows", 80, "e"), ("Tiles", 60, "e"),
                      ("Focus Z (um)", 100, "e"), ("Scan mode", 85, "w"), ("Region outline points", 140, "e"), ("Pyramid levels", 95, "e"),
                      ("Sections here", 95, "e")]
        scene_frame = ttk.Frame(paned)
        scene_tv = ttk.Treeview(scene_frame, columns=[c[0] for c in scene_cols], show="headings", selectmode="browse", style="Czi.Treeview")
        for name, w, anchor in scene_cols:
            scene_tv.heading(name, text=name)
            scene_tv.column(name, width=round(w * scale), anchor=anchor, stretch=False)
        scrolled(scene_frame, scene_tv)
        paned.add(scene_frame, weight=1)
        lower = ttk.Frame(paned)
        paned.add(lower, weight=3)
        bar = ttk.Frame(lower)
        bar.pack(fill=tk.X, pady=(0, 4))
        ttk.Label(bar, text="Search the tree:").pack(side=tk.LEFT)
        query = tk.StringVar(tab)
        entry = ttk.Entry(bar, textvariable=query, width=30)
        entry.pack(side=tk.LEFT, padx=6)
        hits = ttk.Label(bar, foreground="gray30")
        tree_frame = ttk.Frame(lower)
        tree_frame.pack(fill=tk.BOTH, expand=True)
        tree = ttk.Treeview(tree_frame, columns=("value",), selectmode="browse", style="Czi.Treeview")
        tree.heading("#0", text="Name")
        tree.heading("value", text="Value")
        tree.column("#0", width=round(380 * scale), stretch=False)
        tree.column("value", width=round(600 * scale), stretch=True)
        scrolled(tree_frame, tree)
        PLACEHOLDER = "…"
        # Every node of the tree is made when its parent is opened: a node is (name, value text, producer of its children or None,
        # searchable?). A producer returns the list of such tuples, so that nothing of a big scan is read before it is looked at.
        state = {"token": 0, "prod": {}, "full": {}, "skip": set(), "found": [], "at": 0, "text": ""}

        def one_line(v, limit=400):
            text = str(v).replace("\r", " ").replace("\n", " ")
            return text if len(text) <= limit else text[:limit] + "..."

        def show_value(v):
            """A value as text: arrays summarised, bytes by their length, everything else as it prints."""
            if isinstance(v, bytes):
                return f"{len(v):,} bytes"
            if isinstance(v, np.ndarray):
                return (f"array {v.shape} {v.dtype}" if v.size > 12 else str(v.tolist()))
            return str(v)

        def py_kids(obj):
            """The children of a dict, list or tuple (values that are themselves containers open further)."""
            items = list(obj.items()) if isinstance(obj, dict) else list(enumerate(obj))
            kids = []
            for k, v in items:
                if isinstance(v, (dict, list, tuple)) and len(v) and not (isinstance(v, tuple) and len(v) <= 6 and not any(
                        isinstance(x, (dict, list, tuple)) for x in v)):
                    kids.append((str(k), f"{len(v)} items", (lambda v=v: py_kids(v)), True))
                else:
                    kids.append((str(k), show_value(v), None, True))
            return kids

        def describe(el):
            attrs = " ".join(f"{k}={v}" for k, v in el.attrib.items())
            text = (el.text or "").strip()
            return attrs + ("   " if attrs and text else "") + text

        def xml_kids(el):
            return [(child.tag, describe(child), (lambda child=child: xml_kids(child)) if len(child) else None, True) for child in el]

        def attr(obj, name, default="-"):
            try:
                v = getattr(obj, name)
                return v() if callable(v) else v
            except Exception:
                return default

        def lock(path):
            return ns._czi_lock_for(path)

        def tile_xml(path, entry_):
            """What a tile's own metadata block says (its stage position, focus, time, exposure), as a tree."""
            import xml.etree.ElementTree as ET
            with lock(path):
                seg = entry_.read_segment_data(ns.czi_file(path))
                text = seg.metadata()
            if not text:
                return [("(this tile has no metadata block)", "", None, True)]
            root = ET.fromstring(text.encode("utf-8") if isinstance(text, str) else text)
            kids = []
            sx, sy, fz = (root.findtext(".//" + n) for n in ("StageXPosition", "StageYPosition", "FocusPosition"))
            try:
                kids.append(("Stage position X, Y and focus Z (um)", f"{float(sx):,.3f}, {float(sy):,.3f}, {float(fz):,.3f}", None, True))
            except (TypeError, ValueError):
                pass
            return kids + [("XML", f"{len(text):,} characters", (lambda: xml_kids(root)), True)]

        def entry_kids(path, e):
            dims = tuple(attr(e, "dims", ()))
            start = dict(zip(dims, attr(e, "start", ())))
            props = {"scene": attr(e, "scene_index"), "start (the tile's corner in the slide grid, px)": start,
                     "shape (px)": dict(zip(dims, attr(e, "shape", ()))), "stored shape (px)": dict(zip(dims, attr(e, "stored_shape", ()))),
                     "scale (down-sampling of a pyramid tile)": dict(zip(dims, attr(e, "scale", ()))), "compression": attr(e, "compression"),
                     "pixel type": attr(e, "pixel_type"), "pyramid type": attr(e, "pyramid_type"), "mosaic index": attr(e, "mosaic_index"),
                     "position of the tile's data in the file (bytes)": attr(e, "file_position")}
            return py_kids(props) + [("Tile metadata (the tile's own XML block)", "read when opened", (lambda: tile_xml(path, e)), True)]

        def directory_kids(path):
            """The tiles of the scan, by scene and by resolution (full size first, then each pyramid step)."""
            with lock(path):
                entries = list(ns.czi_file(path).subblock_directory)
            groups = {}
            for e in entries:
                sc = attr(e, "scene_index", 0)
                sc = 0 if sc in ("-", None) else int(sc)
                scl = attr(e, "scale", (1, 1, 1, 1))
                groups.setdefault(sc, {}).setdefault(int(max(scl[1:3])) if len(scl) >= 3 else 1, []).append(e)

            def scene_node(sc):
                levels = groups[sc]

                def level_node(f):
                    tiles = levels[f]
                    xi = lambda e: (attr(e, "dims", ()).index("X") if "X" in attr(e, "dims", ()) else 0)

                    def tile_kids():
                        out = []
                        for n, e in enumerate(sorted(tiles, key=lambda e: (attr(e, "start", (0, 0, 0, 0))[attr(e, "dims", ()).index("Y")],
                                                                          attr(e, "start", (0, 0, 0, 0))[xi(e)]))):
                            dims = tuple(attr(e, "dims", ()))
                            s_ = dict(zip(dims, attr(e, "start", ())))
                            label = f"tile {n}: X={s_.get('X', '-')}, Y={s_.get('Y', '-')}" + (f", channel {s_['C']}" if "C" in s_ else "")
                            out.append((label, f"{attr(e, 'compression')}, {attr(e, 'shape')}", (lambda e=e: entry_kids(path, e)), False))
                        return out
                    return (("full resolution" if f == 1 else f"pyramid, 1/{f} resolution"), f"{len(tiles)} stored tiles", tile_kids, False)
                return (f"scene {sc}", f"{sum(len(v) for v in levels.values())} entries",
                        (lambda: [level_node(f) for f in sorted(levels)]), False)
            return [scene_node(sc) for sc in sorted(groups)]

        def scenes_kids(path):
            with lock(path):
                cz = ns.czi_file(path)
                out = []
                for i in range(len(cz.scenes)):
                    sc = cz.scenes[i]
                    d = {k: attr(sc, k) for k in ("name", "bbox", "sizes", "subblock_sizes", "mpp", "datetime", "objective", "channels",
                                                  "coord_offsets", "coord_scales", "coord_units", "compression", "scene_indices", "dims")}
                    d["pyramid levels"] = [str(x) for x in attr(sc, "levels", [])]
                    d = {k: (str(v) if k in ("datetime", "compression") else v) for k, v in d.items()}
                    out.append((f"scene {i}", str(d.get("name", "")), (lambda d=d: py_kids(d)), True))
                return out

        def attachments_kids(path):
            with lock(path):
                atts = list(ns.czi_file(path).attachments())
            out = []
            for a in atts:
                en = attr(a, "attachment_entry", None) or attr(a, "directory_entry", None)
                name = str(attr(en, "name", "attachment"))

                def kids(a=a, en=en):
                    d = {"content type": attr(en, "content_file_type"), "content guid": attr(en, "content_guid"),
                         "size (bytes)": attr(a, "data_size"), "position in the file (bytes)": attr(en, "file_position")}
                    out_ = py_kids(d)
                    if isinstance(attr(a, "data_size", 0), int) and a.data_size <= 65536:
                        try:
                            with lock(path):
                                data = a.data()
                            out_.append(("content", show_value(data), (lambda: py_kids(list(data))) if isinstance(data, (tuple, list)) and len(data) else None, True))
                        except Exception as e:
                            out_.append(("content", f"could not be read: {e}", None, True))
                    return out_
                out.append((name, f"{attr(en, 'content_file_type')}, {attr(a, 'data_size', 0):,} bytes", kids, True))
            return out

        def segments_kids(path):
            with lock(path):
                segs = list(ns.czi_file(path).segments())
            return [(f"{i}", one_line(str(s).split("\n")[0], 160), None, False) for i, s in enumerate(segs)]

        def header_kids(path):
            with lock(path):
                h = ns.czi_file(path).header
            names = ("version", "primary_file_guid", "file_guid", "file_part", "metadata_position", "directory_position",
                     "attachment_directory_position", "update_pending")
            return py_kids({n: attr(h, n) for n in names})

        def roots(path, xml, root):
            return [("Metadata XML (what the acquisition software wrote)", f"{len(xml) / 1e6:.2f} MB", (lambda: xml_kids(root)), True),
                    ("File header", "", (lambda: header_kids(path)), True),
                    ("Scenes as the reader sees them", "objective, channels, pixel size, time", (lambda: scenes_kids(path)), True),
                    ("Tile directory (every stored tile)", "open a tile for its own metadata and stage position",
                     (lambda: directory_kids(path)), False),
                    ("Attachments", "label, preview, thumbnail, time stamps, ...", (lambda: attachments_kids(path)), True),
                    ("File layout (segments in order)", "", (lambda: segments_kids(path)), False)]

        def insert(parent_iid, kids):
            for i, (label, value, prod, searchable) in enumerate(kids):
                iid = f"{parent_iid}/{i}" if parent_iid else str(i)
                state["full"][iid] = str(value)
                if not searchable:
                    state["skip"].add(iid)
                tree.insert(parent_iid, tk.END, iid=iid, text=label, values=(one_line(value),))
                if prod is not None:
                    state["prod"][iid] = prod
                    tree.insert(iid, tk.END, text=PLACEHOLDER)

        def fill(item):
            kids = tree.get_children(item)
            if not (len(kids) == 1 and tree.item(kids[0], "text") == PLACEHOLDER):
                return
            tree.delete(kids[0])
            try:
                made = state["prod"][item]()
            except Exception as e:
                made = [(f"could not be read: {type(e).__name__}: {e}", "", None, True)]
            insert(item, made)

        tree.bind("<<TreeviewOpen>>", lambda e: fill(tree.focus()))

        def open_to(iid):
            parts = iid.split("/")
            for n in range(1, len(parts)):
                parent_iid = "/".join(parts[:n])
                fill(parent_iid)
                tree.item(parent_iid, open=True)
            tree.selection_set(iid)
            tree.see(iid)

        def search(_e=None, again=False):
            text = query.get().strip().lower()
            if not text or not state.get("roots"):
                hits.config(text="")
                return
            if not again or not state["found"] or state["text"] != text:
                found = []

                def walk(prefix, kids):
                    for i, (label, value, prod, searchable) in enumerate(kids):
                        iid = f"{prefix}/{i}" if prefix else str(i)
                        if text in label.lower() or text in str(value).lower():
                            found.append(iid)
                        if prod is not None and searchable:
                            try:
                                walk(iid, prod())
                            except Exception:
                                pass
                info.config(text="searching...")
                tab.update_idletasks()
                walk("", state["roots"])
                state["found"], state["at"], state["text"] = found, -1, text
                info.config(text=state["summary"])
            found = state["found"]
            if not found:
                hits.config(text="no match (the tile directory and the file layout are not searched: open them to look)")
                return
            state["at"] = (state["at"] + 1) % len(found)
            hits.config(text=f"match {state['at'] + 1} of {len(found)} (Enter for the next)   (the tile directory and the file layout are not searched)")
            open_to(found[state["at"]])

        entry.bind("<Return>", lambda e: search(again=True))
        ttk.Button(bar, text="Find", command=lambda: search(again=True)).pack(side=tk.LEFT)
        hits.pack(side=tk.LEFT, padx=8)
        MAX_OPEN = 20000

        def expand_all():
            """Open the selected item and everything under it (the whole tree when nothing is selected, except the tile directory and
            the file layout, which hold thousands of entries: select one of those to open it all). Stops after MAX_OPEN items."""
            sel = tree.selection()
            starts = list(sel) if sel else list(tree.get_children(""))
            count = [0]
            info.config(text="opening...")
            tab.update_idletasks()

            def go(item, explicit):
                if count[0] >= MAX_OPEN or tree.get_children(item) == ():
                    return
                if not explicit and item in state["skip"]:
                    return
                fill(item)
                tree.item(item, open=True)
                for child in tree.get_children(item):
                    count[0] += 1
                    go(child, explicit)
            for item in starts:
                go(item, bool(sel))
            info.config(text=state["summary"] + (f" | stopped after opening {MAX_OPEN:,} items" if count[0] >= MAX_OPEN else ""))
            if sel:
                tree.see(sel[0])

        def collapse_all():
            for item in tree.get_children(""):
                tree.item(item, open=False)

        ttk.Button(bar, text="Expand all", command=expand_all).pack(side=tk.LEFT, padx=(16, 0))
        ttk.Button(bar, text="Collapse all", command=collapse_all).pack(side=tk.LEFT, padx=6)
        ttk.Button(bar, text="Copy value", command=lambda: (tree.selection() and (tab.clipboard_clear(), tab.clipboard_append(
            state["full"].get(tree.selection()[0], ""))))).pack(side=tk.RIGHT)

        def load(path):
            state["token"] += 1
            token = state["token"]
            info.config(text="reading the scan's metadata...")
            scene_tv.delete(*scene_tv.get_children())
            tree.delete(*tree.get_children())
            state.update(prod={}, full={}, skip=set(), found=[], roots=[])

            def work():
                try:
                    import xml.etree.ElementTree as ET
                    xml = ns.czi_metadata_xml(path)
                    root = ET.fromstring(xml.encode("utf-8"))
                    boxes, stage = ns.czi_scenes(path), ns.czi_scene_stage(path)
                    levels = [ns.czi_levels(path, i) for i in range(len(boxes))]
                    here = {}
                    for s in st.sections:
                        if s.source_path == path and s.czi_origin is not None:
                            try:
                                j = ns.czi_scene_of(s, st)
                                here[j] = here.get(j, 0) + 1
                            except Exception:
                                pass
                    result = (xml, root, boxes, stage, levels, here, None)
                except Exception as e:
                    result = (None, None, [], [], [], {}, f"{type(e).__name__}: {e}")
                done.append(result)

            def poll():
                if token != state["token"]:
                    return
                if done:
                    show(token, path, done[0])
                else:
                    tab.after(100, poll)       # (Tk is only touched from its own thread: the reading hands its result over in `done`)

            done = []
            threading.Thread(target=work, daemon=True).start()
            poll()

        def show(token, path, result):
            if token != state["token"]:
                return
            xml, root, boxes, stage, levels, here, error = result
            if error:
                info.config(text="could not read it: " + error)
                return
            state["summary"] = f"{len(boxes)} scenes | {len(xml) / 1e6:.2f} MB of metadata | {os.path.getsize(path) / 1e9:.2f} GB file"
            info.config(text=state["summary"])
            # the rest of what the metadata says of each scene: its name and scan mode (<Scene>), and from its <TileRegion> (the same id)
            # the number of tiles across and down, the focus height and the traced outline of the region
            regions = {r.get("Id"): r for r in root.iter("TileRegion")}
            scene_info = {}
            for el in root.iter("Scene"):
                try:
                    reg = regions.get((el.findtext("RegionId") or "").strip())
                    cols, rows = (reg.findtext("Columns") or "").strip(), (reg.findtext("Rows") or "").strip()
                    pts = (reg.findtext("Contour/Points") or "").split()
                    z = (reg.findtext("Z") or "").strip()
                    scene_info[int(el.get("Index"))] = (
                        el.get("Name") or "", cols or "-", rows or "-", str(int(cols) * int(rows)) if cols and rows else "-",
                        f"{float(z):,.1f}" if z else "-", (el.findtext("ScanMode") or "-").strip(), str(len(pts)) if pts else "-")
                except Exception:
                    pass
            for i, (x0, y0, w, h) in enumerate(boxes):
                sx = stage[i] if i < len(stage) and len(stage) == len(boxes) else None
                sv = [f"{v:,.1f}" for v in sx] if sx else ["-"] * 4
                name, tc, tr, tn, z, mode, npts = scene_info.get(i, ("",) + ("-",) * 6)
                scene_tv.insert("", tk.END, values=(i, name, *sv, f"{x0:,}", f"{y0:,}", f"{w:,}", f"{h:,}", tc, tr, tn, z, mode, npts,
                                                    levels[i], here.get(i, 0)))
            state["roots"] = roots(path, xml, root)
            insert("", state["roots"])

        combo.bind("<<ComboboxSelected>>", lambda e: load(pick.get()))
        tab.bind("<Map>", lambda e: (load(pick.get()), tab.unbind("<Map>")), add="+")   # (read when the tab is first shown)
        tab.czi_scene_tree = scene_tv     # (for tests)
        tab.czi_tree = tree
        tab.czi_fill = fill
        return tab

    def build_h5_tab(self, parent):
        """The third tab of the analysis window: the case file's (.h5) contents as a tree. Groups open and close; the details of what is
        selected (its attributes, and a dataset's shape, type and values) are shown beside it. Children are read when a group is opened,
        so a big file opens at once (and a group that links back to one above it can be followed as far as one cares to)."""
        st = self.stack
        tab = ttk.Frame(parent)
        path = getattr(st, "case_file_path", "") or ""
        if not path and st.case_file:
            path = os.path.join(os.path.dirname(os.path.abspath(st.jpx_path)), st.case_file)
        if not path or not os.path.isfile(path):
            ttk.Label(tab, padding=20, justify=tk.LEFT, text=(
                "This stack has no NeuroInfo case file (.h5) to browse: it was opened from a JPX written by this tool, or from a project.\n"
                "(For a reconstruction opened from NeuroInfo's own files, this tab shows the case file.)" if not st.case_file else
                f"The case file {st.case_file} was not found at its place.")).pack(anchor="w")
            return tab
        h5py = ns._h5py()
        try:
            f = h5py.File(path, "r", locking=False)
        except TypeError:                                  # (an h5py without the locking option)
            f = h5py.File(path, "r")
        tab.bind("<Destroy>", lambda e: (f.close() if e.widget is tab else None), add="+")
        top = ttk.Frame(tab, padding=(6, 6, 6, 0))
        top.pack(fill=tk.X)
        ttk.Label(top, text=path, foreground="gray30").pack(side=tk.LEFT)
        paned = ttk.PanedWindow(tab, orient=tk.HORIZONTAL)
        paned.pack(fill=tk.BOTH, expand=True, padx=6, pady=6)
        left = ttk.Frame(paned)
        paned.add(left, weight=2)
        scale = self.root.winfo_fpixels("1i") / 96
        ttk.Style(tab).configure("H5.Treeview", rowheight=round(22 * scale))
        tree = ttk.Treeview(left, columns=("what",), selectmode="browse", style="H5.Treeview")
        tree.heading("#0", text="Name")
        tree.heading("what", text="What")
        tree.column("#0", width=round(330 * scale), stretch=False)
        tree.column("what", width=round(420 * scale), stretch=True)
        ys = ttk.Scrollbar(left, orient=tk.VERTICAL, command=tree.yview)
        xs = ttk.Scrollbar(left, orient=tk.HORIZONTAL, command=tree.xview)
        tree.configure(yscrollcommand=ys.set, xscrollcommand=xs.set)
        left.rowconfigure(0, weight=1)
        left.columnconfigure(0, weight=1)
        tree.grid(row=0, column=0, sticky="nsew")
        ys.grid(row=0, column=1, sticky="ns")
        xs.grid(row=1, column=0, sticky="ew")
        right = ttk.Frame(paned)
        paned.add(right, weight=3)
        paned.after(150, lambda: paned.sashpos(0, int(paned.winfo_width() * 0.62)) if paned.winfo_width() > 200 else None)
        text = tk.Text(right, wrap="none", font=("Consolas", 10), state="disabled", background="white")
        tys = ttk.Scrollbar(right, orient=tk.VERTICAL, command=text.yview)
        txs = ttk.Scrollbar(right, orient=tk.HORIZONTAL, command=text.xview)
        text.configure(yscrollcommand=tys.set, xscrollcommand=txs.set)
        right.rowconfigure(0, weight=1)
        right.columnconfigure(0, weight=1)
        text.grid(row=0, column=0, sticky="nsew")
        tys.grid(row=0, column=1, sticky="ns")
        txs.grid(row=1, column=0, sticky="ew")
        MAX_ROWS = 300

        def b(v):
            return v.decode("utf-8", "replace") if isinstance(v, bytes) else v

        def fmt(v, width=110):
            """A value (attribute or dataset content) as text: short ones in one line, arrays summarised."""
            v = b(v)
            if isinstance(v, np.ndarray) and v.dtype.kind in "SO":
                v = np.array([b(x) for x in v.ravel()], dtype=object).reshape(v.shape)
            if isinstance(v, np.ndarray):
                return np.array2string(v, max_line_width=width, threshold=60, edgeitems=4, suppress_small=True, separator=", ")
            if isinstance(v, np.generic):
                return str(v.item()) if v.dtype.kind not in "SO" else str(b(v.item()))
            return str(v)

        def what(obj, link):
            tag = "" if link is None or isinstance(link, h5py.HardLink) else (
                " (soft link to " + link.path + ")" if isinstance(link, h5py.SoftLink) else " (external link)")
            if isinstance(obj, h5py.Group):
                return f"group, {len(obj)} item{'s' if len(obj) != 1 else ''}{tag}"
            if isinstance(obj, h5py.Dataset):
                kind = "compound" if obj.dtype.names else str(obj.dtype)
                return f"dataset {obj.shape} {kind}{tag}"
            return type(obj).__name__ + tag

        paths_of = {}       # object address -> the tree items showing that object so far (the same object can be reached by several paths)
        addr_of = {}        # tree item -> its object's address

        def address(obj):
            try:
                return h5py.h5o.get_info(obj.id).addr
            except Exception:
                return None

        def brief(path):
            """A path for a note in the tree: the last two names, with a short form of long ones (the full path is in the details)."""
            parts = [(x if len(x) <= 14 else x[:8] + "…") for x in path.strip("/").split("/")]
            return ("…/" if len(parts) > 2 else "/") + "/".join(parts[-2:])

        def ancestors(item):
            """The items above `item` and itself, nearest first."""
            out = []
            while item:
                out.append(item)
                item = tree.parent(item)
            return out

        def fill(item):
            """Replace an item's placeholder child by the real children (done when the group is first opened). A child that is one of the
            items above it (the file links groups back to ones above them) is marked and not opened again; one that is an object shown
            elsewhere already is marked with where."""
            kids = tree.get_children(item)
            if len(kids) == 1 and tree.set(kids[0], "what") == "":
                tree.delete(kids[0])
            else:
                return
            group = f[item] if item != "/" else f
            for name in group:
                full = (item.rstrip("/") + "/" + name)
                try:
                    link = group.get(name, getlink=True)
                    obj = group.get(name)
                except Exception as e:
                    tree.insert(item, tk.END, iid=full, text=name, values=(f"unreadable: {e}",))
                    continue
                a = address(obj)
                note, tag = "", ()
                back = next((x for x in ancestors(item) if a is not None and addr_of.get(x) == a), None)
                if back is not None:
                    note, tag = f"   ↺ the same object as {brief(back)} (above): not opened again", ("cycle",)
                elif a is not None and paths_of.get(a):
                    note, tag = f"   = the same object as {brief(paths_of[a][0])}", ("again",)
                tree.insert(item, tk.END, iid=full, text=name, values=(what(obj, link) + note,), tags=tag)
                if a is not None:
                    addr_of[full] = a
                    paths_of.setdefault(a, []).append(full)
                if isinstance(obj, h5py.Group) and len(obj) and back is None:
                    tree.insert(full, tk.END, values=("",))            # (a placeholder: makes the item expandable)

        def show(item):
            obj = f[item] if item != "/" else f
            lines = [f"Path:  {item}"]
            lines.append("Type:  " + (what(obj, None)))
            a = address(obj)
            if a is not None:
                lines.append(f"Object address in the file: {a}   (the same address under two paths is one object)")
                others = [x for x in paths_of.get(a, []) if x != item]
                if others:
                    lines.append("Also reached by (of the paths opened so far):")
                    lines.extend("   " + x for x in others[:12])
                    if len(others) > 12:
                        lines.append(f"   ... and {len(others) - 12} more")
            if isinstance(obj, h5py.Dataset):
                lines.append(f"Shape: {obj.shape}   dtype: {obj.dtype}   chunks: {obj.chunks}   compression: {obj.compression}")
            attrs = dict(obj.attrs)
            lines.append("")
            lines.append(f"Attributes ({len(attrs)}):")
            for k, v in attrs.items():
                lines.append(f"  {k} = {fmt(v)}")
            if not attrs:
                lines.append("  (none)")
            if isinstance(obj, h5py.Dataset):
                lines.append("")
                try:
                    n = obj.shape[0] if obj.shape else 1
                    data = obj[:MAX_ROWS] if obj.shape else obj[()]
                    if obj.dtype.names:
                        lines.append(f"Values ({'first ' + str(MAX_ROWS) + ' of ' if n > MAX_ROWS else ''}{n} rows; fields {', '.join(obj.dtype.names)}):")
                        for row in data:
                            lines.append("  " + ",  ".join(f"{name}={fmt(row[name])}" for name in obj.dtype.names))
                    else:
                        lines.append(f"Values{' (first ' + str(MAX_ROWS) + ' of ' + str(n) + ' along the first axis)' if n > MAX_ROWS else ''}:")
                        lines.append(fmt(data, 140) if not isinstance(data, np.ndarray) or data.ndim < 2 else
                                     "\n".join("  " + fmt(r, 140) for r in data))
                except Exception as e:
                    lines.append(f"Values could not be read: {type(e).__name__}: {e}")
            elif isinstance(obj, h5py.Group):
                lines.append("")
                lines.append(f"Members ({len(obj)}): " + ", ".join(list(obj)[:60]) + (" ..." if len(obj) > 60 else ""))
            text.config(state="normal")
            text.delete("1.0", tk.END)
            text.insert("1.0", "\n".join(lines))
            text.config(state="disabled")

        root_item = "/"
        tree.tag_configure("cycle", foreground="#b05a00")
        tree.tag_configure("again", foreground="#5a5a5a")
        tree.insert("", tk.END, iid=root_item, text="/", values=(what(f, None),), open=False)
        addr_of[root_item] = address(f)
        paths_of.setdefault(addr_of[root_item], []).append(root_item)
        tree.insert(root_item, tk.END, values=("",))
        fill(root_item)
        tree.item(root_item, open=True)
        tree.bind("<<TreeviewOpen>>", lambda e: fill(tree.focus()))
        tree.bind("<<TreeviewSelect>>", lambda e: tree.selection() and show(tree.selection()[0]))
        tree.selection_set(root_item)
        bar = ttk.Frame(tab, padding=(6, 0, 6, 6))
        bar.pack(fill=tk.X)

        def expand_below(levels):
            """Open the selected item and everything under it, `levels` deep."""
            sel = tree.selection()
            if not sel:
                return

            def go(item, depth):
                fill(item)
                tree.item(item, open=True)
                if depth > 1:
                    for child in tree.get_children(item):
                        if tree.get_children(child):
                            go(child, depth - 1)
            go(sel[0], levels)

        def collapse_all():
            for item in tree.get_children(root_item):
                tree.item(item, open=False)
            tree.see(root_item)

        def copy_path():
            sel = tree.selection()
            if sel:
                tab.clipboard_clear()
                tab.clipboard_append(sel[0])

        ttk.Button(bar, text="Open 2 levels below", command=lambda: expand_below(2)).pack(side=tk.LEFT)
        ttk.Button(bar, text="Collapse all", command=collapse_all).pack(side=tk.LEFT, padx=6)
        ttk.Button(bar, text="Copy path", command=copy_path).pack(side=tk.LEFT)
        ttk.Label(bar, foreground="gray30", text="Open a group to see what it holds; select anything for its attributes and values.").pack(side=tk.LEFT, padx=12)
        tab.h5_tree = tree     # (for tests)
        return tab

    def build_outline_tab(self, parent):
        """The second tab of the analysis window: choose a slide at the left; at the right every outline of that slide, numbered,
        drawn at the coordinates the case file stores (no transform of any kind)."""
        st = self.stack
        tab = ttk.Frame(parent)
        slides = {}
        for s in st.sections:
            slides.setdefault(source_label(s.source_path) if s.source_path else "(source image not found)", []).append(s)
        names = ["All sections"] + list(slides)
        has_raw = any(s.raw_points is not None for s in st.sections)
        left = ttk.Frame(tab, padding=6)
        left.pack(side=tk.LEFT, fill=tk.Y)
        ttk.Label(left, text="Slide").pack(anchor="w")
        lb_frame = ttk.Frame(left)
        lb_frame.pack(fill=tk.Y, expand=True)
        lb = tk.Listbox(lb_frame, width=34, exportselection=False, activestyle="none", font=("Segoe UI", 10))
        sb = ttk.Scrollbar(lb_frame, orient=tk.VERTICAL, command=lb.yview)
        lb.config(yscrollcommand=sb.set)
        sb.pack(side=tk.RIGHT, fill=tk.Y)
        lb.pack(side=tk.LEFT, fill=tk.Y, expand=True)
        for n in names:
            lb.insert(tk.END, n if n == "All sections" else f"{n}  ({len(slides[n])})")
        right = ttk.Frame(tab, padding=6)
        right.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        top = ttk.Frame(right)
        top.pack(fill=tk.X)
        y_down = tk.BooleanVar(tab, False)
        ttk.Label(top, text=(f"The outlines as {st.case_file or 'the case file'} stores them (X, Y in um), with no transform." if has_raw else
                             "This file has no case file: the outlines as stored in it (um), with no transform.")).pack(side=tk.LEFT)
        raw_on = tk.BooleanVar(tab, True)
        rec_on = tk.BooleanVar(tab, True)
        ttk.Checkbutton(top, text="y increases downward", variable=y_down).pack(side=tk.RIGHT)
        ttk.Button(top, text="Fit", width=5, command=lambda: (state.update(zoom=None), redraw())).pack(side=tk.RIGHT, padx=8)
        row2 = ttk.Frame(right)
        row2.pack(fill=tk.X, pady=(4, 0))
        ttk.Checkbutton(row2, text="Raw case-file coordinates (solid lines)", variable=raw_on).pack(side=tk.LEFT)
        ttk.Checkbutton(row2, text="Positions found on the slide scan (dashed lines; the scan's pixel grid, as um)",
                        variable=rec_on).pack(side=tk.LEFT, padx=16)
        row3 = ttk.Frame(right)
        row3.pack(fill=tk.X)
        scene_on = tk.BooleanVar(tab, True)
        ttk.Checkbutton(row3, text="Scenes of the scan (numbered rectangles; one slide at a time)",
                        variable=scene_on).pack(side=tk.LEFT)
        stage_on = tk.BooleanVar(tab, False)
        ttk.Checkbutton(row3, text="Contour bounding boxes (dashed rectangles, stage um)",
                        variable=stage_on).pack(side=tk.LEFT, padx=16)
        row4 = ttk.Frame(right)
        row4.pack(fill=tk.X)
        xml_on = tk.BooleanVar(tab, False)
        ttk.Checkbutton(row4, text="Outlines in reconstruction.xml (dash-dot lines; stack coordinates, where the sections pile up)",
                        variable=xml_on).pack(side=tk.LEFT)
        arrow_on = tk.BooleanVar(tab, True)
        ttk.Checkbutton(row4, text="Arrows: move to the previous section",
                        variable=arrow_on).pack(side=tk.LEFT, padx=16)
        row5 = ttk.Frame(right)
        row5.pack(fill=tk.X)
        tiles_on = tk.BooleanVar(tab, False)
        ttk.Checkbutton(row5, text="Tiles of the scan (thin dotted rectangles, one for each place imaged; one slide at a time)",
                        variable=tiles_on).pack(side=tk.LEFT)
        contour_on = tk.BooleanVar(tab, False)
        ttk.Checkbutton(row5, text="Contour points (traced scan regions, stage um)",
                        variable=contour_on).pack(side=tk.LEFT, padx=16)
        canvas = tk.Canvas(right, bg="white", highlightthickness=1, highlightbackground="gray70")
        canvas.pack(fill=tk.BOTH, expand=True, pady=4)
        readout = tk.StringVar(tab, "")
        ttk.Label(right, textvariable=readout, foreground="gray30").pack(anchor="w")
        palette = ("#1f77b4", "#d62728", "#2ca02c", "#9467bd", "#ff7f0e", "#17becf", "#8c564b", "#e377c2", "#7f7f7f", "#bcbd22")
        state = {"items": [], "view": None, "zoom": None}

        def chosen_sections():
            sel = lb.curselection()
            if not sel or sel[0] == 0:
                return list(st.sections), True
            return slides[names[sel[0]]], False

        def raw(s):
            return s.raw_points if s.raw_points is not None else s.case_points

        def nice_step(span, target=8):
            raw_step = span / target
            mag = 10 ** np.floor(np.log10(raw_step))
            for m in (1, 2, 5, 10):
                if raw_step <= m * mag:
                    return m * mag
            return 10 * mag

        DASH = (1, 2)   # the dashes of the dashed outlines (px on, px off): small, so that the line's detail shows
        DASH_XML = (4, 2, 1, 2)   # dash-dot, for the outlines of reconstruction.xml

        def in_xml(sec):
            """The outline as reconstruction.xml has it (the stack's coordinates, um; y up from the canvas's top-left). A stack
            without the XML (one exported by this tool) gets the same outline computed from the alignment it stores."""
            if sec.xml_points is not None and len(sec.xml_points) >= 2:
                return np.asarray(sec.xml_points, float)
            if len(sec.saved_points) >= 2:
                return (sec.R @ np.asarray(sec.saved_points, float).T).T + sec.t
            return None

        def reconstructed(sec):
            """The outline where the search placed it on the slide scan, in the same units as the raw one (um): the scan's own
            pixel grid times the pixel size. None if the section has no position on a scan."""
            if sec.czi_origin is None or not len(sec.saved_points):
                return None
            pxs = st.source_pixel_um or st.pixel_um
            P = np.asarray(sec.saved_points, float)
            return np.column_stack([(P[:, 0] / st.pixel_um + sec.czi_origin[0]) * pxs, (-P[:, 1] / st.pixel_um + sec.czi_origin[1]) * pxs])

        def shift_to_previous(sec, centroid):
            """How far (dx, dy in um, in the raw case-file coordinates) the section's centroid moves when the section is moved onto the
            previous one of the stack. NeuroInfo stores each section's alignment relative to the one before it, so this is the alignment
            step of that section; it is the translation exactly when there is no rotation between them (with one, the movement of the
            centroid is what is shown: a translation by itself depends on where the rotation is taken about). None for the first section.
            Both sections' base transforms (case file to stack) are used: the movement is D = G_prev^-1 . G_this."""
            if sec.index <= 0 or sec.index >= len(st.sections):
                return None
            prev = st.sections[sec.index - 1]
            if prev is sec or prev.R is None or sec.R is None:
                return None
            c = np.asarray(centroid, float)
            moved = np.asarray(prev.R, float).T @ (np.asarray(sec.R, float) @ c + np.asarray(sec.t, float) - np.asarray(prev.t, float))
            return float(moved[0] - c[0]), float(moved[1] - c[1])

        def redraw(_event=None):
            canvas.delete("all")
            secs, everything = chosen_sections()
            sets = []     # (section, number in the slide, raw outline or None, reconstructed outline or None, xml outline or None)
            for k, s in enumerate(secs, 1):
                r = np.asarray(raw(s), float) if raw_on.get() and len(raw(s)) >= 2 else None
                c = reconstructed(s) if rec_on.get() else None
                x = in_xml(s) if xml_on.get() else None
                if r is not None or c is not None or x is not None:
                    sets.append((s, k, r, c, x))
            state["items"] = []
            if not sets:
                canvas.create_text(20, 20, anchor="nw", text="Nothing to show (switch on one of the sets"
                                   + ("; none of these sections has a position on a scan yet)." if rec_on.get() and not raw_on.get() and not xml_on.get() else ")."))
                return
            # the scenes of the scan (a slide is chosen): rectangles in the slide's own grid, in the color of the section they hold
            scene_rects = []     # (scene number from 1, (x0, y0, x1, y1) in um, color, by stage position?)
            tile_rects = []      # (scene number from 1, (x0, y0, x1, y1) in um, color)
            contours = []        # (scene number from 1, points in um, color)
            state["tiles"] = tile_rects
            sel = lb.curselection()
            if (scene_on.get() or stage_on.get() or tiles_on.get() or contour_on.get()) and sel and sel[0] > 0:
                try:
                    path = secs[0].source_path
                    if path.lower().endswith(".czi"):
                        pxs = st.source_pixel_um or st.pixel_um
                        hosts = {}
                        for k, s_ in enumerate(secs, 1):
                            if s_.czi_origin is not None:
                                hosts[ns.czi_scene_of(s_, st)] = k
                        colors = lambda j: palette[(hosts[j] - 1) % len(palette)] if j in hosts else "#9a9a9a"
                        if scene_on.get():
                            for j, (bx, by, bw, bh) in enumerate(ns.czi_scenes(path)):
                                scene_rects.append((j + 1, (bx * pxs, by * pxs, (bx + bw) * pxs, (by + bh) * pxs), colors(j), False))
                        if tiles_on.get():
                            for j, tx, ty, tw, th in ns.czi_tiles(path):
                                tile_rects.append((j + 1, (tx * pxs, ty * pxs, (tx + tw) * pxs, (ty + th) * pxs), colors(j)))
                        if contour_on.get():
                            for j, pts in sorted(ns.czi_region_contours(path).items()):
                                contours.append((j + 1, pts, colors(j)))
                        if stage_on.get():
                            for j, (cx_, cy_, sw, sh) in enumerate(ns.czi_scene_stage(path)):
                                scene_rects.append((j + 1, (cx_ - sw / 2, cy_ - sh / 2, cx_ + sw / 2, cy_ + sh / 2), colors(j), True))
                except Exception:
                    scene_rects = []
            allp = np.vstack([p for _, _, r, c, x in sets for p in (r, c, x) if p is not None])
            for _, (a0, b0, a1, b1), _c, _stage in scene_rects:
                allp = np.vstack([allp, [[a0, b0], [a1, b1]]])
            fx0, fy0, fx1, fy1 = allp[:, 0].min(), allp[:, 1].min(), allp[:, 0].max(), allp[:, 1].max()
            if fx1 - fx0 < 1e-6: fx1 = fx0 + 1
            if fy1 - fy0 < 1e-6: fy1 = fy0 + 1
            pad = 0.03 * max(fx1 - fx0, fy1 - fy0)
            x0, y0, x1, y1 = state["zoom"] or (fx0 - pad, fy0 - pad, fx1 + pad, fy1 + pad)
            w, h = max(canvas.winfo_width(), 200), max(canvas.winfo_height(), 200)
            ml, mr, mt, mb = 70, 20, 36, 40
            scale = min((w - ml - mr) / (x1 - x0), (h - mt - mb) / (y1 - y0))
            ox = ml + ((w - ml - mr) - (x1 - x0) * scale) / 2
            oy = mt + ((h - mt - mb) - (y1 - y0) * scale) / 2

            def to_canvas(x, y):
                cy = oy + ((y - y0) * scale if y_down.get() else (y1 - y) * scale)
                return ox + (x - x0) * scale, cy

            state["view"] = (x0, y0, x1, y1, scale, ox, oy)
            # axes: a grid with the numbers
            sx, sy = nice_step(x1 - x0), nice_step(y1 - y0)
            for gx in np.arange(np.ceil(x0 / sx) * sx, x1 + 1e-9, sx):
                a_, _ = to_canvas(gx, y0)
                if ml <= a_ <= w - mr:
                    canvas.create_line(a_, mt, a_, h - mb, fill="#e6e6e6")
                    canvas.create_text(a_, h - mb + 12, text=f"{gx:g}", fill="gray30", font=("Segoe UI", 8))
            for gy in np.arange(np.ceil(y0 / sy) * sy, y1 + 1e-9, sy):
                _, b_ = to_canvas(x0, gy)
                if mt <= b_ <= h - mb:
                    canvas.create_line(ml, b_, w - mr, b_, fill="#e6e6e6")
                    canvas.create_text(ml - 6, b_, anchor="e", text=f"{gy:g}", fill="gray30", font=("Segoe UI", 8))
            canvas.create_text(w - mr, h - 8, anchor="e", text="X (um)", fill="gray30", font=("Segoe UI", 8))
            canvas.create_text(ml - 6, 8, anchor="ne", text="Y (um)", fill="gray30", font=("Segoe UI", 8))
            for _num, pts, color in contours:
                xy = np.array([to_canvas(*p) for p in pts])
                canvas.create_line(*xy.ravel(), *xy[0], fill=color, width=1)
                gaps = np.hypot(*np.diff(xy, axis=0).T)
                if len(gaps) and float(np.median(gaps)) >= 6:      # (zoomed in far enough that the points can be told apart)
                    for a_, b_ in xy:
                        canvas.create_oval(a_ - 2, b_ - 2, a_ + 2, b_ + 2, outline=color, fill=color)
            if tile_rects:
                # A translucent fill (a canvas has no transparency, so it is one picture laid under the outlines): each tile adds TILE_ALPHA
                # of its scene's color, so that where tiles overlap the color is deeper (n tiles on a place: 1 - (1 - alpha)^n)
                TILE_ALPHA = 0.5
                cw, ch = canvas.winfo_width(), canvas.winfo_height()
                if cw > 1 and ch > 1:
                    canvas_rgb = np.full((ch, cw, 3), 255.0)
                    counts = {}
                    for num, (a0, b0, a1, b1), color in tile_rects:
                        p0, p1 = to_canvas(a0, b0), to_canvas(a1, b1)
                        xa, xb = sorted((int(round(p0[0])), int(round(p1[0]))))
                        ya, yb = sorted((int(round(p0[1])), int(round(p1[1]))))
                        xa, xb, ya, yb = max(xa, 0), min(xb, cw), max(ya, 0), min(yb, ch)
                        if xb > xa and yb > ya:
                            counts.setdefault((num, color), np.zeros((ch, cw), np.uint8))[ya:yb, xa:xb] += 1
                    for (num, color), n in sorted(counts.items(), key=lambda kv: kv[0][0]):
                        a = (1 - (1 - TILE_ALPHA) ** n.astype(np.float32))[..., None]
                        rgb = np.array([v // 257 for v in canvas.winfo_rgb(color)], np.float32)
                        canvas_rgb = canvas_rgb * (1 - a) + rgb * a
                    state["tile_fill"] = ImageTk.PhotoImage(Image.fromarray(canvas_rgb.astype(np.uint8)), master=canvas)
                    canvas.create_image(0, 0, anchor="nw", image=state["tile_fill"])
                    canvas.tag_lower(canvas.find_all()[-1])
            for _num, (a0, b0, a1, b1), color in tile_rects:
                p0, p1 = to_canvas(a0, b0), to_canvas(a1, b1)
                canvas.create_rectangle(p0[0], p0[1], p1[0], p1[1], outline=color, width=1, dash=(1, 3))
            for num, (a0, b0, a1, b1), color, by_stage in scene_rects:
                p0, p1 = to_canvas(a0, b0), to_canvas(a1, b1)
                lx, rx_, ty, by_ = min(p0[0], p1[0]), max(p0[0], p1[0]), min(p0[1], p1[1]), max(p0[1], p1[1])
                if by_stage:     # (dashed, labelled at the bottom right, so that it does not run into the pixel box's label)
                    canvas.create_rectangle(p0[0], p0[1], p1[0], p1[1], outline=color, width=1, dash=(5, 3))
                    canvas.create_text(rx_ - 5, by_ - 3, anchor="se", text=f"scene {num} contour box", fill=color, font=("Segoe UI", 9, "italic"))
                else:
                    canvas.create_rectangle(p0[0], p0[1], p1[0], p1[1], outline=color, width=1)
                    canvas.create_text(lx + 5, ty + 3, anchor="nw", text=f"scene {num}", fill=color, font=("Segoe UI", 9, "italic"))
            # the outlines, numbered 1, 2, ... in the order of the stack (for All sections: the stack's own numbers); the raw ones
            # are solid, the positions found by the search dashed (finely, so that the detail of the line shows), same color
            for s, k, r, c, x in sets:
                color = palette[(k - 1) % len(palette)]
                label = str(s.index + 1) if everything else str(k)
                for p, dash, size, kind in ((r, None, 13, "raw"), (c, DASH, 11, "found on the scan"), (x, DASH_XML, 10, "reconstruction.xml")):
                    if p is None:
                        continue
                    pts = [v for xy in p for v in to_canvas(*xy)]
                    kw = {"dash": dash} if dash else {}
                    canvas.create_polygon(*pts, outline=color, fill="", width=2 if dash is None else 1, **kw)
                    cx, cy = self.polygon_centroid(p)
                    canvas.create_text(*to_canvas(cx, cy), text=label, fill=color, font=("Segoe UI", size, "bold"))
                    state["items"].append((s, k, p, kind))
                    if kind == "raw" and arrow_on.get():
                        d = shift_to_previous(s, (cx, cy))
                        if d is not None and np.hypot(*d) > 1.0:
                            ax, ay = to_canvas(cx, cy)
                            ay += 17                                   # (just below the number, so that the two do not overlap)
                            bx = ax + d[0] * scale
                            by = ay + (d[1] * scale if y_down.get() else -d[1] * scale)
                            canvas.create_line(ax, ay, bx, by, fill=color, width=2, arrow=tk.LAST, arrowshape=(11, 13, 4))

        def motion(event):
            v = state["view"]
            if not v:
                return
            x0, y0, x1, y1, scale, ox, oy = v
            x = x0 + (event.x - ox) / scale
            y = (y0 + (event.y - oy) / scale) if y_down.get() else (y1 - (event.y - oy) / scale)
            hit = ""
            for s, k, p, kind in state["items"]:
                if cv2.pointPolygonTest(p.astype(np.float32).reshape(-1, 1, 2), (float(x), float(y)), False) >= 0:
                    hit = f"   | inside the {kind} outline of section {s.index + 1} of the stack"
                    if kind == "raw" and arrow_on.get():
                        d = shift_to_previous(s, self.polygon_centroid(p))
                        if d is not None:
                            hit += f"   | onto section {s.index}: dX = {d[0]:+.1f}, dY = {d[1]:+.1f} um (length {np.hypot(*d):.1f} um)"
                    break
            pxs = st.source_pixel_um or st.pixel_um
            tile = next((f"   | tile of scene {n} (corner {a / pxs:.0f}, {b / pxs:.0f} px)" for n, (a, b, c_, d_), _c in state.get("tiles", ())
                         if a <= x < c_ and b <= y < d_), "")
            readout.set(f"X = {x:.1f} um, Y = {y:.1f} um   |   X = {x / pxs:.1f} px, Y = {y / pxs:.1f} px ({pxs:g} um/px){tile}{hit}")

        def zoom(event):
            v = state["view"]
            if not v:
                return
            x0, y0, x1, y1, scale, ox, oy = v
            f = 1 / 1.25 if (event.delta > 0 or getattr(event, "num", 0) == 4) else 1.25
            cx = x0 + (event.x - ox) / scale
            cy = (y0 + (event.y - oy) / scale) if y_down.get() else (y1 - (event.y - oy) / scale)
            state["zoom"] = (cx - (cx - x0) * f, cy - (cy - y0) * f, cx + (x1 - cx) * f, cy + (y1 - cy) * f)
            redraw()

        drag = {}

        def press(event):
            drag["at"] = (event.x, event.y, state["view"])

        def move(event):
            if "at" not in drag or not drag["at"][2]:
                return
            sx_, sy_, v = drag["at"]
            x0, y0, x1, y1, scale, ox, oy = v
            dx = (event.x - sx_) / scale
            dy = (event.y - sy_) / scale * (1 if y_down.get() else -1)
            state["zoom"] = (x0 - dx, y0 - dy, x1 - dx, y1 - dy)
            redraw()

        lb.bind("<<ListboxSelect>>", lambda e: (state.update(zoom=None), redraw()))
        canvas.bind("<Configure>", redraw)
        canvas.bind("<Motion>", motion)
        canvas.bind("<MouseWheel>", zoom)
        canvas.bind("<ButtonPress-1>", press)
        canvas.bind("<B1-Motion>", move)
        canvas.bind("<Double-Button-1>", lambda e: (state.update(zoom=None), redraw()))
        for var in (y_down, raw_on, rec_on, scene_on, stage_on, xml_on, arrow_on, tiles_on, contour_on):
            var.trace_add("write", lambda *_: redraw())
        lb.selection_set(1 if len(names) > 1 else 0)
        tab.redraw = redraw
        return tab

    def analyze_project(self):
        """A window with a table of every section (its slide, position and the coordinates of its outline's centroid)."""
        if not self.stack:
            messagebox.showinfo("Analyze project", "Open a reconstruction first.", parent=self.root)
            return
        st = self.stack
        rows = self.analysis_rows()
        win = tk.Toplevel(self.root)
        win.title(f"Project analysis - {os.path.basename(st.jpx_path)}")
        want = round(sum(c[1] for c in self.ANALYSIS_COLUMNS) * self.root.winfo_fpixels("1i") / 96) + 70   # (wide enough for every column)
        win.geometry(f"{min(want, win.winfo_screenwidth() - 80)}x{min(700, win.winfo_screenheight() - 120)}+30+30")
        slides = {}
        for r in rows:
            slides[r[1]] = slides.get(r[1], 0) + 1
        located = sum(1 for r in rows if r[3] in ("located on the scan", "origin shared with its scan"))
        czi_n = sum(1 for r in rows if r[3].startswith(("located", "origin", "not located")))
        summary = (f"{len(rows)} sections | canvas {st.canvas_w} x {st.canvas_h} px at {st.pixel_um:g} um | "
                   f"{len(slides)} slide(s) / source file(s)" + (f" | {located} of {czi_n} slide-scan sections located on their scans"
                                                                if czi_n else ""))
        notebook = ttk.Notebook(win)
        notebook.pack(fill=tk.BOTH, expand=True)
        tab1 = ttk.Frame(notebook)
        notebook.add(tab1, text="Sections")
        notebook.add(self.build_outline_tab(notebook), text="Outlines by slide (raw coordinates)")
        notebook.add(self.build_h5_tab(notebook), text="Case file (.h5) browser")
        notebook.add(self.build_czi_tab(notebook), text="Slide scan (.czi) metadata")
        ttk.Label(tab1, text=summary, padding=(8, 6)).pack(anchor="w")
        frame = ttk.Frame(tab1)
        frame.pack(fill=tk.BOTH, expand=True, padx=8)
        cols = [c[0] for c in self.ANALYSIS_COLUMNS]
        scale = self.root.winfo_fpixels("1i") / 96
        ttk.Style(win).configure("Analysis.Treeview", rowheight=round(22 * scale))
        tree = ttk.Treeview(frame, columns=cols, show="headings", selectmode="extended", style="Analysis.Treeview")
        yscroll = ttk.Scrollbar(frame, orient=tk.VERTICAL, command=tree.yview)
        xscroll = ttk.Scrollbar(frame, orient=tk.HORIZONTAL, command=tree.xview)
        tree.configure(yscrollcommand=yscroll.set, xscrollcommand=xscroll.set)
        frame.rowconfigure(0, weight=1)
        frame.columnconfigure(0, weight=1)
        tree.grid(row=0, column=0, sticky="nsew")
        yscroll.grid(row=0, column=1, sticky="ns")
        xscroll.grid(row=1, column=0, sticky="ew")
        state = {"col": None, "reverse": False}

        def sort_by(col):
            idx = cols.index(col)

            def key(item):
                v = tree.set(item, col)
                try:
                    return (0, float(v.split(",")[0]), v)
                except ValueError:
                    return (1, 0.0, v)
            items = list(tree.get_children(""))
            state["reverse"] = (not state["reverse"]) if state["col"] == col else False
            state["col"] = col
            for i, item in enumerate(sorted(items, key=key, reverse=state["reverse"])):
                tree.move(item, "", i)

        for name, width, anchor in self.ANALYSIS_COLUMNS:
            tree.heading(name, text=name, command=lambda n=name: sort_by(n))
            tree.column(name, width=round(width * scale), anchor=anchor, stretch=False)
        for r in rows:
            tree.insert("", tk.END, values=r)

        def as_text(sep):
            lines = [sep.join(cols)] + [sep.join(str(v) for v in r) for r in rows]
            return "\n".join(lines) + "\n"

        def copy_all():
            win.clipboard_clear()
            win.clipboard_append(as_text("\t"))

        def save_csv():
            import csv
            path = filedialog.asksaveasfilename(parent=win, title="Save the table", defaultextension=".csv",
                                                initialfile="project_analysis.csv", filetypes=[("CSV files", "*.csv")])
            if path:
                with open(path, "w", newline="", encoding="utf-8-sig") as f:
                    w = csv.writer(f)
                    w.writerow(cols)
                    w.writerows(rows)

        bar = ttk.Frame(tab1, padding=8)
        bar.pack(fill=tk.X)
        ttk.Button(bar, text="Copy table", command=copy_all).pack(side=tk.LEFT)
        ttk.Button(bar, text="Save as CSV...", command=save_csv).pack(side=tk.LEFT, padx=6)
        ttk.Label(bar, foreground="gray30",
                  text="Click a column heading to sort. The stack's coordinates are measured from the top-left of the canvas (y up in um, "
                       "down in px); \"on the slide\" is in the slide scan's pixels.").pack(side=tk.LEFT, padx=12)
        ttk.Button(bar, text="Close", command=win.destroy).pack(side=tk.RIGHT)
        win.analysis_tree = tree   # (for tests)

    def go_back_to_ordering(self):
        """Back to the section loader (its ordering tab) with this project: its alignment is saved first, and kept (it is of the images, so
        it holds through another order of the sections)."""
        if not self.project_path:
            messagebox.showinfo("Back to step 3", "Only a stack that came from the section loader (a project) can go back to it.", parent=self.root)
            return
        if self.busy or self.opening:
            return
        if not self.save_project_state(force=True):
            return
        if self.redraw_window is not None:
            self.redraw_window.close()
        self.back_to_ordering = True
        self.hidden = True
        self.root.withdraw()       # (the window is only hidden, with its pictures, edits and view; what is still loading carries on)
        self.root.quit()           # (this ends the window's loop: the start window shows the loader, and Next brings this one back)

    def show_again(self, sections, spacing=0.0):
        """Brought back by the loader's Next: the sections in the order it gave (those still here), its distance between sections, and the
        window as it was left (zoom, brightness, the pictures already loaded)."""
        self.hidden = False
        self.back_to_ordering = False
        self.project_obj = None                  # (the loader has written the project file since: it is read afresh when saving)
        keep = self.stack.sections[self.cur] if self.stack.sections else None
        named = {id(s) for s in sections}
        self.stack.deleted += sum(1 for s in self.stack.sections if id(s) not in named and not ns.is_new_placeholder(s))   # (deleted in step 3)
        self.stack.sections[:] = list(sections)
        # (the order is step 3's now: an Undo of an order made here before would undo step 3's work too)
        self.redo = []
        self.undo = [u for u in self.undo if not (isinstance(u, tuple) and u[0] == "order")]
        self.renumber()
        if spacing > 0:
            self.stack.z_spacing_um = spacing
            self.var_spacing.set(f"{spacing:g}")
        self.cur = keep.index if keep is not None else 0
        self.refresh_list()
        self.update_sections_title()
        self.select(self.cur)
        self.root.deiconify()
        self.root.lift()
        self.root.focus_force()

    def shutdown(self):
        """Close the hidden window for good (the loader's window was closed, or the project changed so that a new one is made)."""
        try:
            self.save_project_state(force=True)
        except Exception:
            pass
        atlas_step5.close_atlas_view(self)
        self.stop_event_verify.set()
        for after_id in self.timer_ids.values():
            try:
                self.root.after_cancel(after_id)
            except tk.TclError:
                pass
        self.stack = None
        self.root.destroy()

    def quit(self):
        sia = (getattr(self, "atlas", None) or {}).get("sia")
        if not atlas_step5.ok_to_stop_detection(self.root, sia):        # (Step 6 finding cells: it closes with this window)
            return
        lw = self.level_window                 # (an estimate not applied yet: asked about first, as its own Close does)
        if lw is not None and not lw.closed:
            lw.close()
            if not lw.closed:
                return
        self.save_project_state()
        if self.busy:
            if not messagebox.askyesno("Export in progress", "An export is running. Cancel it and quit?",
                                       parent=self.root):
                return
        elif not self.confirm_discard():
            return
        if not atlas_step5.ok_to_leave_edits(self.root, sia):       # (Step 6's transforms or cells not saved: last, as Discard can't be taken back)
            return
        if self.busy:
            self.stop_event.set()
        atlas_step5.close_atlas_view(self)
        for after_id in self.timer_ids.values():
            try:
                self.root.after_cancel(after_id)
            except tk.TclError:
                pass
        self.root.destroy()
        if self.return_to_launcher:
            # back to the start window: what is still loading in the background is told to stop, and the program goes on
            self.stop_event_verify.set()
            self.stack = None
            return
        if not self._busy:
            # Nothing is left to protect (settings are saved as they change, and cache files are written under a temporary name
            # and then renamed), but background loading may still be mid-task: leave at once instead of waiting for it, so that
            # the console closes with the window. (After an export was cancelled, the normal exit lets it clean up.)
            sys.stdout.flush()
            sys.stderr.flush()
            os._exit(0)

    def run(self):
        self.root.mainloop()


if __name__ == "__main__":
    Aligner(sys.argv[1] if len(sys.argv) > 1 else None).run()

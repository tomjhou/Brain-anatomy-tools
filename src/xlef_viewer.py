"""XLEF viewer: browse the images of a Leica LAS X experiment (.xlef) and view their channels together.

The .xlef lists one .xlif (XML metadata) per image; each .xlif names the per-channel TIFFs. Only the small .xlif files are read to build the
list. An image's TIFFs are opened when it is selected, memory-mapped, and only the rows needed for the current view are read, so a zoomed-out
view of a 680 MB image reads a few tens of MB. OneDrive/SharePoint data: a file that is online-only is downloaded IN FULL as soon as any byte
of it is read, so the list marks such images and the viewer asks before opening one.

Also opens, read only: a LAS X .lif (see load_lif), and an Olympus cellSens / VS200 .vsi, each scanned region of the slide an image (see
load_vsi and vsi_reader; needs the slideio package), or a Zeiss .czi (the same way; see czi_reader, needs czifile), or a .jpx stack of sections (NeuroInfo's or the Section Assembler's: see jpx_reader); and an ImageJ TIFF (see load_tiff), with the outlines of ImageJ ROI files (.roi, .zip)
laid over it (see XlefViewer.load_rois).

Usage:  python xlef_viewer.py [file.xlef | file.lif | file.vsi | file.czi | file.jpx | file.tif]

Metadata used: <Frame File=...> per channel (and z), ChannelScalingInfo (LAS X contrast), WideFieldChannelInfo UserDefName (channel
names), DimensionDescription (size, pixel size). Test headless: build XlefViewer(), root.withdraw(), patch canvas.winfo_width/height,
SETTINGS_PATH and messagebox, pump root.update(), grab ImageTk.getimage(app.photo).
"""
import io
import os
import re
import errno
import sys
import contextlib
import copy
import json
import time
import collections
import types
import weakref
import functools
import shutil
import hashlib
import uuid
import queue
import threading
import concurrent.futures
import random
import xml.etree.ElementTree as ET
from urllib.parse import quote, unquote
import tkinter as tk
import tkinter.font as tkfont
from tkinter import ttk, filedialog, messagebox, simpledialog

import numpy as np
import tifffile
from PIL import Image, ImageDraw, ImageTk
import logging
from modal_window import hold_input, input_holder


class _LeicaZeroTagFilter(logging.Filter):
    """LAS X writes each TIFF's directory with a last, all-zero entry (tag 0, data type 0). tifffile skips it and reads the image
    correctly, but reports it as an error on the console every time such a file is opened: for every plane, every time the z slider
    moves. Only that message is dropped; tifffile's other messages are kept."""

    def filter(self, record):
        return "invalid data type 0" not in record.getMessage()


logging.getLogger("tifffile").addFilter(_LeicaZeroTagFilter())

QUESTIONS = {"open": 0}       # the viewer's message boxes on the screen now: the automatic update waits for them (see XlefViewer._auto_blocked)


class _CountedMessagebox:
    """tkinter.messagebox, counting the boxes on the screen in QUESTIONS. (A native box runs Tk's loop while it waits, so the automatic
    update's steps still run under it, and no Tk grab shows that it is there.)"""

    def __init__(self, real):
        self._real = real

    def __getattr__(self, name):
        f = getattr(self._real, name)
        if not (callable(f) and name.startswith(("show", "ask"))):
            return f

        def counted(*args, **kwargs):
            QUESTIONS["open"] += 1
            try:
                return f(*args, **kwargs)
            finally:
                QUESTIONS["open"] -= 1
        return counted


messagebox = _CountedMessagebox(messagebox)

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "FileConverters"))
from open_file_dialog import ask_open_file
import leica_luts           # (LAS X's colour maps, sampled: see lut_table)
import app_update          # (the Update menu)
import safe_replace         # (a file put in the place of another, on a server that refuses it for a moment)
import pyramid_check        # (damaged pyramid files found, and repaired: see XlefViewer.check_pyramids)
import xlef_pyramids        # (pyramids for an experiment that has none: see XlefViewer.make_pyramids)
import imagej_tiff          # (ImageJ TIFFs and ROI files: see load_tiff)
import czi_reader           # (Zeiss .czi files, read with czifile)
import czi_to_xlef          # (a .czi or .jpx saved as an .xlef: see XlefViewer.save_as_xlef)
import jpx_reader           # (.jpx stacks of sections, NeuroInfo's or the Section Assembler's)
import jpx_add_channel      # (such a stack written anew with a subtracted channel: see XlefViewer._make_jpx)
import vsi_reader           # (Olympus cellSens .vsi files, read with slideio: see load_vsi)
import project_copy         # (an .xlef saved as another, and sections copied into another project: see XlefViewer.save_project_as)
import lif_to_xlef          # (a .lif saved as an .xlef, which can be edited: see XlefViewer.save_as_xlef)
import channel_subtract     # (a new channel: one less a part of another, see XlefViewer.subtract_channels)
import focus_stack          # (extended focus from a z-stack's planes: see OpenImage.efi_z)
import cells                # (cells marked in the Analysis panel, and their file beside the image)
import image_export         # (Export: PNG, JPEG, TIFF or SVG of the picture, see XlefViewer.export_image)
from analysis_panel import AnalysisPanel
from color_button import ColorButton
from tooltip import Tooltip, place_on_monitor, monitor_area, tip_window, show_tip_window, watch_pointer

SETTINGS_PATH = os.path.join(os.path.expanduser("~"), ".xlef_viewer_settings.json")
# With XLEF_TRACE set in the environment, one line per decision of the viewer goes to xlef_viewer_trace.log in the temp folder: for finding
# out why a view looks wrong. (Not set: nothing is written, and the calls below are skipped.)
TRACE_PATH = os.path.join(os.environ.get("TEMP") or os.path.expanduser("~"), "xlef_viewer_trace.log") if os.environ.get("XLEF_TRACE") else None


def trace(*parts):
    try:
        t = time.time()
        with open(TRACE_PATH, "a", encoding="utf-8") as f:
            f.write(time.strftime("%H:%M:%S", time.localtime(t)) + f".{int(t * 1000) % 1000:03d} " + " ".join(str(p) for p in parts) + "\n")
    except OSError:
        pass


if TRACE_PATH:
    try:
        os.remove(TRACE_PATH)
    except OSError:
        pass
THUMB_CACHE = (os.path.join(os.path.expanduser("~"), "Library", "Caches", "JhouLab", "xlef_viewer_thumbs") if sys.platform == "darwin" else
               os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "JhouLab", "xlef_viewer_thumbs"))
# macOS: Tk 8.6 reports the right mouse button as button 2 (Tk 8.7 and later, as 3, as elsewhere), and shortcuts use the Command key
RIGHT_CLICKS = ("<Button-2>", "<Button-3>") if sys.platform == "darwin" else ("<Button-3>",)
SHORTCUT = "Command" if sys.platform == "darwin" else "Control"
MAX_RECENT = 256
SMOOTH_ZOOM_NOTE = ("On: zoom glides smoothly. Off: zoom jumps in discrete steps\n"
                    "(slightly faster to render, but usually doesn't feel as nice).")
ZOOM_GLIDE = 0.05            # s: time constant of the zoom's glide to where the wheel clicks have asked for (see XlefViewer._glide_frame)
ZOOM_LAND = 0.008            # the glide jumps the rest of the way once within this (log) distance of it: 0.8%, a few pixels at the edges
ZOOM_SETTLE = 0.12           # s after the glide ends, with no click meanwhile, before the view is drawn properly (sharp pixels, reads)
KEPT_OVERLAYS = 4            # at most this many sharp views kept in memory drawn over the preview at once (see _sharp_kept)
ZOOM_STEP = 1.25             # zoom per wheel click
TRAVEL_LEAST, TRAVEL_MORE, TRAVEL_MOST = 0.4, 0.3, 1.6      # s: the view travelling to another place (see travel_path): at least, more per
                                                            # screen of way, and at most
TRAVEL_PLANES = 0.6          # s at least, when it also goes to another plane
TRAVEL_BETWEEN = 3           # planes blended through on the way to another, at most
TRAVEL_RHO = 2 ** 0.5        # how far it draws back on a long way (more: farther)
MOVING_PAUSE = 0.25          # s without a wheel click or drag before the view counts as at rest (see XlefViewer._moving)
FINER_CROP_BYTES = 32e6      # a compressed plane is decoded whole anyway: a view of it is kept finer than the zoom needs (up to full resolution)
                             # while it takes no more than this per channel, so that zooming further in needs no new reading
DETAIL_BANDS = 10            # a sharp view is read in this many bands (top to bottom), each drawn as it comes (see XlefViewer.redraw)
BAND_DRAW_INTERVAL = 0.2     # s: the bands that came in are drawn at most this often (and at most a quarter of the time: drawing
                             # must hold up neither the reading nor the next wheel click)
READ_BUDGET = 0.3            # s: a sharper picture expected to take longer than this to read counts as slow (see XlefViewer._slow)
LEVEL_BUDGET = 1.0           # s: the same for the pyramid's whole sharper copy (read in the background, the preview shown meanwhile)
SLOW_RATE = 32e6 / LEVEL_BUDGET      # bytes/s: a drive that transfers less counts as slow (a typical sharper copy is 32 MB)
RELAXED_ENLARGE = 2.5        # then the preview may be shown enlarged up to this much (preview pixels on screen) before reading
PROBE_INTERVAL = 600         # s: a storage location's speed is measured again after this long (see StorageSpeed)
PROBE_ROUNDS = 3             # a storage location is timed this many times, the middle result kept (see StorageSpeed.probe)
PROBE_MIN_BYTES = 32 << 20   # a file is timed only if at least this large (its middle then rarely in Windows' file cache)
DRIVE_SEARCH_SECONDS = 4     # File > Test drive speed: how long to look through a drive's folders for a large file to time it with
Z_SETTLE_MS = 150            # ms the z slider must rest before the plane it is on is read
HIRES_NOTE_DELAY = 0.5       # s of waiting for a sharper view before "Loading full resolution..." is shown over the image
KEPT_IMAGES_PERCENT = 50      # share of the computer's memory (%) for the pictures of recently viewed and preloaded images, which
                              # make switching to one instant (a setting); 500 MB if the memory's size can't be read
KEPT_IMAGES_MAX = 80          # the most that share may be set to (the rest is for Windows, the open image and other programs)
THUMB_SIZE = 128         # longest side of a thumbnail, screen pixels
THUMB_MAX_READ = 64e6    # a TIFF that can't be memory-mapped (compressed) is read whole for its thumbnail only up to this size (bytes)

# Windows file attributes of OneDrive/SharePoint "online-only" placeholders (as in tifs_to_jp2.py).
_CLOUD_ONLY_ATTRS = 0x00400000 | 0x00040000 | 0x00001000  # RECALL_ON_DATA_ACCESS | RECALL_ON_OPEN | OFFLINE

LUT_COLORS = {"red": (1, 0, 0), "green": (0, 1, 0), "blue": (0, 0, 1), "cyan": (0, 1, 1), "magenta": (1, 0, 1),
              "yellow": (1, 1, 0), "gray": (1, 1, 1), "grey": (1, 1, 1), "white": (1, 1, 1)}
# LAS X's colour maps (LUTName), in the order of its own list. A custom colour is stored as "Gradient (r,g,b)" (black to that colour).
LUT_ORDER = ["Gray", "Red", "Green", "Blue", "Cyan", "Magenta", "Yellow", "R&B", "Spectrum", "SpectrumLog", "GlowDark", "Glow",
             "Glow (O)", "Glow (U)", "Glow (O&U)", "Gray (O&U)", "P.Color 1", "P.Color 2", "P.Color 3", "P.Color 4", "P.Color 5",
             "P.Color 6", "P.Color 7", "Geo (L&S)", "Geo (L)", "Geo (S)", "Cyan Cool", "Rainbow"]
GRADIENT = re.compile(r"Gradient\s*\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*\)", re.I)


@functools.lru_cache(maxsize=64)
def lut_table(name):
    """LAS X colour map `name` as (table, under, over): table = (256, 3) floats 0-1 from the dark end to the bright one; under/over =
    the colour (0-1) LAS X marks underexposed (0) / overexposed (maximum) pixels with in its (U)/(O) maps, else None. Plain colours and
    "Gradient (r,g,b)" go from black to that colour; the others come from leica_luts (sampled from LAS X); an unknown name is gray."""
    t = np.linspace(0, 1, 256)[:, None]
    m = GRADIENT.fullmatch(name.strip())
    if m:
        return t * (np.array([int(v) for v in m.groups()]) / 255), None, None
    if name.strip().lower() in LUT_COLORS:
        return t * np.array(LUT_COLORS[name.strip().lower()], float), None, None
    hexes = "".join(leica_luts.SAMPLED.get(name.strip(), ""))
    if not hexes:
        return t * np.ones(3), None, None
    samples = np.array([[int(hexes[k + j:k + j + 2], 16) for j in (0, 2, 4)] for k in range(0, len(hexes), 6)], float) / 255
    under = samples[0].copy() if "U)" in name else None            # ("Glow (U)", "Glow (O&U)", "Gray (O&U)")
    over = samples[-1].copy() if "(O" in name else None
    if under is not None:
        samples[:2] = samples[2]                                     # (the mark is applied exactly, not spread over the dark end)
    if over is not None:
        samples[-2:] = samples[-3]
    x = np.linspace(0, 1, len(samples))
    table = np.stack([np.interp(np.linspace(0, 1, 256), x, samples[:, k]) for k in range(3)], axis=1)
    return table, under, over


def lut_ui_color(name):
    """One colour (0-1) standing for a map, for the channel's swatch and slider: a plain colour itself, a map at 85% of its range."""
    table, _, _ = lut_table(name)
    return tuple(float(v) for v in table[int(0.85 * 255)])
OVERVIEW_MAX = 2048      # longest side of the overview kept in memory per channel
MAX_ZOOM = 16.0          # screen pixels per image pixel
PIXEL_GRID_COLOR = "#484848"     # lines along the pixels' edges at MAX_ZOOM, once the wheel tries to zoom in further


# ---------------------------------------------------------------------------------------------------------------------- color themes

# Light is Windows' own look (the native ttk theme, system colors); dark recolors ttk's "clam" theme. Everything this viewer draws itself
# takes its colors from PAL, the palette in use. (Windows draws the menu bar, message boxes and file dialogs itself, in its own colors.)
THEMES = {
    "light": {"bg": "SystemButtonFace", "fg": "SystemButtonText", "field": "SystemWindow", "field_fg": "SystemWindowText",
              "muted": "#555555", "link": "#2060b0", "warn": "#c03030", "bad": "#999999",
              "dim": "#7a7a7a", "link_dim": "#7f9fcb", "menu_off": "#9a9a9a",
              "idle": "#e8e8e8", "idle_hover": "#d8d8d8", "idle_fg": "black", "selected": "#2f6fd4",
              "grid": "#f4f4f4", "tile": "white", "tile_line": "#d0d0d0", "tile_sel": "#cfe0fa", "tile_text": "black",
              "placeholder": "#e6e6e6", "placeholder_fg": "#777777", "download_bar": "#707070",
              "track": "#bbbbbb", "slider_text": "#333333", "handle_line": "#333333",
              "off_bg": "#c8c8c8", "off_fg": "#808080", "off_track": "#d4d4d4", "off_bar": "#b8b8b8", "off_black": "#8a8a8a",
              "off_white": "#e4e4e4", "off_line": "#999999"},
    "dark": {"bg": "#2b2b2b", "fg": "#e6e6e6", "field": "#1e1e1e", "field_fg": "#e6e6e6",
             "muted": "#a8a8a8", "link": "#6ea8ff", "warn": "#ff6b6b", "bad": "#7a7a7a",
             "dim": "#9a9a9a", "link_dim": "#4d76b3", "menu_off": "#7a7a7a",
             "idle": "#3c3c3c", "idle_hover": "#4a4a4a", "idle_fg": "#e6e6e6", "selected": "#2f6fd4",
             "grid": "#232323", "tile": "#363636", "tile_line": "#4a4a4a", "tile_sel": "#28466f", "tile_text": "#e6e6e6",
             "placeholder": "#444444", "placeholder_fg": "#9a9a9a", "download_bar": "#ffffff",
             "track": "#5a5a5a", "slider_text": "#d0d0d0", "handle_line": "#9a9a9a",
             "off_bg": "#4a4a4a", "off_fg": "#8a8a8a", "off_track": "#404040", "off_bar": "#5a5a5a", "off_black": "#6a6a6a",
             "off_white": "#9a9a9a", "off_line": "#666666"},
}
PAL = dict(THEMES["dark"])
SETTINGS_TABS = ("Display", "Files", "Speed and memory")     # the Settings window's tabs (see XlefViewer.open_settings)
SETTINGS_NAME = "Settings…" if sys.platform == "darwin" else "⚙ Settings"     # (the Settings button: see where it is made)


def style_theme(root, name, native):
    """Make `name` the theme in use: PAL, the ttk styles (live, for widgets already made), and the option database (for Tk widgets made
    from now on, e.g. dialogs). `native` is the ttk theme Windows started with (the light theme's)."""
    PAL.clear()
    PAL.update(THEMES[name])
    style = ttk.Style(root)
    root.option_clear()
    if name == "light":
        style.theme_use(native)
    else:
        p = PAL
        style.theme_use("clam")
        style.configure(".", background=p["bg"], foreground=p["fg"], fieldbackground=p["field"], bordercolor="#444444",
                        darkcolor=p["bg"], lightcolor="#3a3a3a", troughcolor=p["field"], selectbackground=p["selected"],
                        selectforeground="white", insertcolor=p["fg"], focuscolor=p["selected"])
        style.map(".", background=[("disabled", p["bg"]), ("active", p["idle_hover"])], foreground=[("disabled", "#777777")])
        style.configure("TButton", background=p["idle"], bordercolor="#555555", padding=(6, 2))
        style.map("TButton", background=[("disabled", p["bg"]), ("pressed", "#555555"), ("active", p["idle_hover"])])
        style.configure("Treeview", background=p["field"], fieldbackground=p["field"], foreground=p["field_fg"])
        style.map("Treeview", background=[("selected", p["selected"])], foreground=[("selected", "white")])
        # (clam's own map turns a disabled one's box or circle light grey, #dcdad5: on this dark theme that reads as highlighted, not
        # greyed out. Disabled: the box or circle in the background color, its mark and text grey.)
        for kind in ("TCheckbutton", "TRadiobutton"):
            style.configure(kind, indicatorbackground=p["field"], indicatorforeground=p["fg"])
            style.map(kind, indicatorbackground=[("disabled", p["bg"]), ("active", p["idle_hover"])],
                      indicatorforeground=[("disabled", "#777777")])
        style.configure("TLabelframe", bordercolor="#555555")
        style.configure("TNotebook", background=p["bg"], bordercolor="#555555")
        style.configure("TNotebook.Tab", background=p["idle"], foreground=p["fg"], bordercolor="#555555", padding=(10, 3))
        style.map("TNotebook.Tab", background=[("selected", p["bg"]), ("active", p["idle_hover"])])
        style.configure("TScrollbar", background=p["idle"], troughcolor=p["field"], arrowcolor=p["fg"], bordercolor="#444444")
        style.configure("TEntry", fieldbackground=p["field"], foreground=p["field_fg"])
        # (clam's own map gives a read-only combobox a light grey field, #dcdad5, under this theme's light text: unreadable until it
        # has the focus. Its field, arrow button and drop-down list in this theme's colors instead.)
        style.configure("TCombobox", fieldbackground=p["field"], foreground=p["field_fg"], background=p["idle"], arrowcolor=p["fg"],
                        bordercolor="#555555", selectbackground=p["field"], selectforeground=p["field_fg"])
        style.map("TCombobox", fieldbackground=[("readonly", "focus", p["selected"]), ("readonly", p["field"]), ("disabled", p["bg"])],
                  foreground=[("readonly", "focus", "white"), ("disabled", "#777777")],
                  selectbackground=[("readonly", "focus", p["selected"])], selectforeground=[("readonly", "focus", "white")],
                  background=[("active", p["idle_hover"]), ("pressed", p["idle_hover"])], arrowcolor=[("disabled", "#777777")],
                  bordercolor=[("focus", p["selected"])])
        style.configure("TSeparator", background="#555555")
        style.configure("Sash", sashthickness=6, gripcount=0, background=p["bg"])
        for key, value in (("*Background", p["bg"]), ("*Foreground", p["fg"]), ("*activeBackground", p["idle_hover"]),
                           ("*activeForeground", p["fg"]), ("*highlightBackground", p["bg"]), ("*troughColor", p["field"]),
                           ("*Text.Background", p["field"]), ("*Text.Foreground", p["field_fg"]), ("*insertBackground", p["fg"]),
                           ("*selectBackground", p["selected"]), ("*selectForeground", "white"), ("*Entry.Background", p["field"]),
                           ("*TCombobox*Listbox.background", p["field"]), ("*TCombobox*Listbox.foreground", p["field_fg"])):
            root.option_add(key, value)
    for name_, key in (("Muted.TLabel", "muted"), ("Link.TLabel", "link"), ("Warn.TLabel", "warn")):
        style.configure(name_, foreground=PAL[key])


def menu_entry(menu, index, usable, command, **options):
    """Menu entry `index`: usable (running `command`), or greyed. Greyed is not Tk's disabled state: Tk on Windows draws a disabled
    entry's text "embossed" (a light copy under it, offset), whatever its disabledforeground, and on the dark theme's menus that looks
    blurred, not dimmer. So a greyed entry stays enabled, in plain grey (PAL["menu_off"]), not lit up under the pointer, and does nothing.
    options: other entry options (label, ...)."""
    if usable:
        menu.entryconfigure(index, state=tk.NORMAL, command=command, foreground="", activeforeground="", activebackground="", **options)
    else:
        menu.entryconfigure(index, state=tk.NORMAL, command=lambda: None, foreground=PAL["menu_off"],
                            activeforeground=PAL["menu_off"], activebackground=menu.cget("background"), **options)


def add_menu_entry(menu, label, command, usable=True):
    """A command at the end of `menu`, greyed if not usable (see menu_entry)."""
    menu.add_command(label=label)
    menu_entry(menu, "end", usable, command)


def style_toggle(button, on):
    """A toggle button (List / Thumbnails, the annotation tools): the one in use filled in."""
    p = PAL
    button.configure(bg=p["selected"] if on else p["idle"], fg="white" if on else p["idle_fg"], relief=tk.SUNKEN if on else tk.RAISED,
                     activebackground=p["selected"] if on else p["idle_hover"], activeforeground="white" if on else p["idle_fg"],
                     highlightbackground=p["bg"])


def recolor(widget, old, new):
    """Tk (not ttk) widgets made under the old palette: every color option that has an old palette color gets the new one. Widgets with
    their own colors (the image, the slide, the channel swatches, ...) are marked `keep_colors` and left alone, with their children."""
    if getattr(widget, "keep_colors", False):
        return
    swap = {}
    for key, value in old.items():
        if key in new and isinstance(value, str):
            swap.setdefault(str(value).lower(), new[key])
    for opt in ("background", "foreground", "activebackground", "activeforeground", "highlightbackground", "troughcolor",
                "insertbackground", "selectbackground", "disabledforeground"):
        try:
            value = str(widget.cget(opt)).lower()
        except tk.TclError:
            continue
        if value in swap:
            widget.configure(**{opt: swap[value]})
    for child in widget.winfo_children():
        recolor(child, old, new)


@functools.lru_cache(maxsize=None)
def _network_drive(root):
    """The drive (e.g. "M:\\", or a "\\\\server\\share\\" path) is on the network (asked of Windows once per drive)."""
    if root.startswith(("\\\\", "//")):
        return True
    try:
        import ctypes
        return ctypes.windll.kernel32.GetDriveTypeW(root) == 4            # (DRIVE_REMOTE)
    except (AttributeError, OSError):
        return False


def is_online_only(path):
    """True for a cloud placeholder that isn't stored on this computer. Checking the attributes doesn't trigger a download. A file on
    a network drive is never one (OneDrive keeps its files on a local drive), and isn't asked about: over a slow connection, each
    question is a round trip to the server."""
    drive = os.path.splitdrive(os.path.abspath(path))[0]
    if drive and _network_drive(drive.rstrip("\\/") + "\\"):
        return False
    try:
        return bool(getattr(os.stat(path), "st_file_attributes", 0) & _CLOUD_ONLY_ATTRS)
    except OSError:
        return False


SPEED_TEST_URL = "https://speed.cloudflare.com/__down?bytes={}"   # (Cloudflare's speed test: a download of that many bytes)
SPEED_TEST_DAYS = 7          # a download speed measured longer ago than this is measured again (see XlefViewer._download_estimate)
SPEED_KEEP = 5               # OneDrive downloads timed, the latest kept (their middle value is the estimate)


def measure_internet_speed(max_bytes=25e6, seconds=2.0):
    """This computer's download speed from Cloudflare's speed-test servers (a site near it): {"rate": bytes/s, "latency": s,
    "when": time}. About `seconds` of downloading (at most max_bytes), plus three empty requests for the latency. Sends nothing but
    the requests (a generic User-Agent). Raises OSError (urllib's URLError is one) if it can't be reached."""
    import urllib.request

    def get(n):
        return urllib.request.urlopen(urllib.request.Request(SPEED_TEST_URL.format(int(n)), headers={"User-Agent": "xlef-viewer"}),
                                      timeout=10)
    lat = []
    for _ in range(3):
        t = time.perf_counter()
        with get(0) as r:
            r.read()
        lat.append(time.perf_counter() - t)
    got, first = 0, None
    with get(max_bytes) as r:
        while True:
            chunk = r.read(256 * 1024)
            now = time.perf_counter()
            if not chunk:
                break
            if first is None:
                first = now               # (timed from the first bytes: the wait before them is the latency)
            else:
                got += len(chunk)
            if now - first > seconds:
                break
    if first is None or now <= first or got <= 0:
        raise OSError("the speed test gave no data")
    return {"rate": got / (now - first), "latency": min(lat), "when": time.time()}


def duration_text(seconds):
    """A download's estimated time, roughly: "under 10 s", "40 s", "3 min", "1.5 h"."""
    if seconds < 10:
        return "under 10 s"
    if seconds < 90:
        return f"{round(seconds / 5) * 5:.0f} s"
    if seconds < 5400:
        return f"{round(seconds / 60):.0f} min"
    return f"{seconds / 3600:.1f} h"


def pyramid_levels(entry):
    """[(step, level)] of LAS X's pyramid of an image, finest first (_pmd_0 = 1/2 size, ...). Reads only the levels' small .xlif files
    (remembered: see _pyramid_entry)."""
    out, path = [], entry.pyramid
    try:
        for _ in range(16):
            if not path:
                break
            level = _level_of(entry, path, len(out))
            if not isinstance(level, ImageEntry) or level.problem or not level.width:
                break
            out.append((max(1, round(entry.width / level.width)), level))
            path = level.pyramid
    except (OSError, ET.ParseError):
        pass
    return out


def missing_files(entry, listings=None):
    """The image's full-resolution files that aren't there (only its metadata, or its pyramid, was copied?). Each folder is listed
    once (listings: folder -> its file names, shared between the images of a project), not each file asked about: on a network drive
    each question is a round trip to the server. An online-only file is there."""
    listings = {} if listings is None else listings
    gone = []
    for f in entry.all_files():
        folder = os.path.normcase(os.path.dirname(f))
        if folder not in listings:
            try:
                listings[folder] = {os.path.normcase(n) for n in os.listdir(folder)}
            except OSError:
                listings[folder] = set()
        if os.path.normcase(os.path.basename(f)) not in listings[folder]:
            gone.append(f)
    return gone


def cloud_state(path):
    """(state, size) of a file from ONE look at it (os.stat: no download): "here" (on this computer), "auto" (online-only, small enough
    to download when needed without asking) or "download" (online-only and larger: asked first), as for the file alone (a section's
    resolution may be several files: see files_state). One look, so the state and the size agree even while OneDrive is changing
    the file (asking whether it is online-only, then its size, separately could get two different answers, e.g. as it downloads it)."""
    try:
        st = os.stat(path)
    except OSError:
        return "here", 0
    drive = os.path.splitdrive(os.path.abspath(path))[0]
    online = (not (drive and _network_drive(drive.rstrip("\\/") + "\\"))
              and bool(getattr(st, "st_file_attributes", 0) & _CLOUD_ONLY_ATTRS))
    return ("download" if st.st_size > AUTO_DOWNLOAD_MAX else "auto") if online else "here", st.st_size


def files_state(files):
    """(state, bytes online-only, how many online-only) of a set of files (one resolution of a section: e.g. a file per channel), each
    looked at once (see cloud_state): "download" when the online-only ones come to more than AUTO_DOWNLOAD_MAX in all (asked
    first), "auto" when some are online-only but less (downloaded when needed, without asking), "here" when none are."""
    looks = [cloud_state(f) for f in sorted(set(f for f in files if f))]
    online = [n for st, n in looks if st != "here"]
    total = sum(online)
    return ("download" if total > AUTO_DOWNLOAD_MAX else "auto" if online else "here"), total, len(online)


def needs_asking_all(files):
    """These files (one resolution of a section) may only be read after asking: their online-only ones come to more than
    AUTO_DOWNLOAD_MAX in all (see files_state). (Per file, a pyramid copy saved as a file per channel, 3 x 45 MB, would be
    downloaded without asking.)"""
    return files_state(files)[0] == "download"


def stored_bytes(path):
    """How much of a file is actually stored on this computer (for an online-only OneDrive file: 0, growing as it is downloaded),
    asked of Windows without opening the file (so no download is started). None if it can't be told."""
    try:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.GetCompressedFileSizeW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(wintypes.DWORD)]
        k32.GetCompressedFileSizeW.restype = wintypes.DWORD
        high = wintypes.DWORD(0)
        low = k32.GetCompressedFileSizeW(path, ctypes.byref(high))
        if low == 0xFFFFFFFF and ctypes.get_last_error():
            return None
        return (high.value << 32) + low
    except (OSError, AttributeError):
        return None


AUTO_DOWNLOAD_MAX = 50e6     # online-only files up to this size (bytes) IN ALL are downloaded when needed without asking: the files of one
                             # resolution of a section (a pyramid copy's, or its full resolution's), which may be a file per channel


def size_text(n_bytes):
    """A file size for people: "266 KB" under 1 MB, "1.1 MB" under 10, "640 MB", or from 1,000 MB on "1.4 GB"."""
    mb = n_bytes / 1e6
    if mb < 0.9995:
        return f"{n_bytes / 1e3:,.0f} KB"
    if mb < 9.95:
        return f"{mb:.1f} MB"
    return f"{mb:,.0f} MB" if mb < 999.5 else f"{mb / 1e3:,.1f} GB"


def ram_text(n_bytes):
    """An amount of memory for people, in the units RAM is sold in and Task Manager shows (1 GB = 2**30 bytes): "512 MB", "191.7 GB"."""
    mb = n_bytes / 2 ** 20
    return f"{mb:,.0f} MB" if mb < 1023.5 else f"{mb / 1024:,.1f} GB"


@functools.lru_cache(maxsize=None)
def readable_color(rgb, background, min_contrast=3.0):
    """A channel's color (rgb, 0-1) as text on `background` (rgb, 0-1): itself, or mixed toward white (dark background) or black (light
    background) until its contrast with the background reaches min_contrast (WCAG's ratio; 3 is enough for a short label). "#rrggbb"."""
    def luminance(c):
        lin = [v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4 for v in c]
        return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]
    lb = luminance(background)
    toward = (1.0, 1.0, 1.0) if lb < 0.5 else (0.0, 0.0, 0.0)
    for k in range(21):
        t = k / 20
        c = tuple(v + (w - v) * t for v, w in zip(rgb, toward))
        lc = luminance(c)
        if (max(lc, lb) + 0.05) / (min(lc, lb) + 0.05) >= min_contrast:
            break
    return "#%02x%02x%02x" % tuple(round(255 * v) for v in c)


def wheel_notches(delta):
    """A mouse wheel event's delta, in notches of the wheel (positive: away from the user). Windows reports 120 a notch; Tk 8.6 on macOS
    reports about 1 a notch (and a trackpad, 1 for each small step)."""
    return delta / 120 if sys.platform != "darwin" or abs(delta) >= 120 else delta


REVEAL_LABEL = ("Open folder in Windows Explorer" if sys.platform == "win32" else "Show in Finder" if sys.platform == "darwin"
                else "Open folder in file manager")


def reveal_in_file_manager(path, select=True):
    """Open the folder of `path` in the system's file manager (Windows Explorer, Finder, or what xdg-open opens), with `path` selected
    where the system can do that (select: path is a file to point at; else a folder to open)."""
    import subprocess
    path = os.path.normpath(path)
    if sys.platform == "win32":
        if select:
            subprocess.Popen(f'explorer /select,"{path}"')
        else:
            os.startfile(path)
    elif sys.platform == "darwin":
        subprocess.Popen(["open", "-R", path] if select else ["open", path])
    else:
        subprocess.Popen(["xdg-open", os.path.dirname(path) if select else path])


def file_stem(name):
    """`name` made fit for a file name: the characters Windows doesn't allow (\\ / : * ? " < > |) as "_"."""
    return re.sub(r'[\\/:*?"<>|]+', "_", name).strip() or "image"


WINDOW_FRAME = (16, 40)      # (pixels the title bar and borders add to a window's size, beyond what Tk's geometry counts)


def on_screen_geometry(widget, geometry):
    """A saved window geometry ("WxH+X+Y") moved, and if need be shrunk, so that the whole window is on the monitor it is mostly on
    (or the nearest one: a monitor since unplugged), inside its work area (not under the taskbar). Just "WxH": as it is."""
    m = re.fullmatch(r"(\d+)x(\d+)([+-]-?\d+)([+-]-?\d+)", geometry.strip())
    if not m:
        return geometry
    w, h = int(m.group(1)), int(m.group(2))
    x, y = int(m.group(3).replace("+-", "-").replace("+", "")), int(m.group(4).replace("+-", "-").replace("+", ""))
    left, top, right, bottom = monitor_area(widget, x + w // 2, y + h // 2)
    w = max(200, min(w, right - left - WINDOW_FRAME[0]))
    h = max(150, min(h, bottom - top - WINDOW_FRAME[1]))
    x = max(left, min(x, right - w - WINDOW_FRAME[0]))
    y = max(top, min(y, bottom - h - WINDOW_FRAME[1]))
    return f"{w}x{h}+{x}+{y}"


def total_memory():
    """The computer's physical memory (bytes), or None if it can't be read (read once)."""
    if sys.platform != "win32":
        try:
            return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
        except (ValueError, OSError, AttributeError):
            return None
    import ctypes

    class MemoryStatus(ctypes.Structure):
        _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong), ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong), ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong), ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong), ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
    status = MemoryStatus()
    status.dwLength = ctypes.sizeof(status)
    return status.ullTotalPhys if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)) else None


# ---------------------------------------------------------------------------------------------------------------------- metadata

class Channel:
    def __init__(self, name, lut, max_value, black, white, named=True):
        self.name, self.max_value = name, max_value
        self.saved_name = name   # (as in the file: the name may be changed in the viewer, see LutChooser)
        self.lut = self.saved_lut = lut      # LAS X's colour map (LUTName): may be changed in the viewer; saved_lut is the file's
        self.named = named       # the name is from LAS X (False: made up here, e.g. "Channel 1 (Blue)")
        self.black, self.white = black, white        # display range, in pixel values: LAS X's, or as changed in the viewer
        self.saved_black, self.saved_white = black, white    # (as in the file)
        self.dye = None          # its fluorochrome, from LAS X's dye list, when that differs from its name (e.g. "Cy5" for "Foxp1")
        self.setting = None      # which of LAS X's settings it was taken with (0: the first), when the file says (see channel_settings)
        self.light = None        # (light x exposure time x gain it was taken with, what else must be the same to compare that): see channel_light
        self.derived = None      # for a channel made in this viewer (see derived_channels), after LAS X's own: {"base", "adjust" (channel
                                 # names), "amount", "background" (the adjust channel's), "by_hand" (was it picked), "shift" (x, y), "date", "frames": {z: TIFF}, "levels": {pyramid level: {z: TIFF}}}; no files but "recipe" (what it is made of: see czi_reader.set_made
                                 # and MadePlane) and "id", unless it was made before 2027, when an .xlef's were written out

    @property
    def color(self):
        """The channel's colour for its swatch and slider (0-1 RGB; for a multi-colour map, one colour standing for it)."""
        return lut_ui_color(self.lut)


class ImageEntry:
    """One image (.xlif): its size, pixel size, channels and the TIFF of each channel (and z plane)."""

    def __init__(self, name, xlif_path):
        self.name, self.xlif_path = name, xlif_path
        self.width = self.height = 0
        self.nz = 1
        self.pixel_um = None
        self.view = None         # where it was zoomed in to when last left: (scale, cx, cy, pixel_grid); None: all of it in view
        self.z_um = None         # the step between z planes (um), when the metadata says
        self.channels = []
        self.files = {}          # (z, c) -> TIFF path
        self.problem = None      # why it can't be shown, if it can't
        self.warning = None      # something to check in what was read from its metadata (see las_x_settings), shown when it opens
        self.pyramid = None      # .xlif of LAS X's first reduced copy (_pmd_0), if it made a pyramid; each level names the next
        self.full_bytes = None   # its channel TIFFs' size on disk (bytes), once measured (see XlefViewer._measure_sizes)
        self.pages = {}          # (z, c) -> page of its file, when the channels are the pages of one OME-TIFF (see _ome_pages), a MadePlane for
                                 # a channel worked out from others (its file is then the base channel's, for what is asked of the drive), or a
                                 # RawPlane, when they are all in one .lof file or a block of a .lif (see _raw_planes)
        self.annotations = []    # what was drawn on the image in LAS X (Annotation objects, hidden ones too, as in the file)
        self.annotations_changed = False     # edited in the viewer and not saved yet
        self.cells = None        # cells.Cell objects marked on it (Analysis panel), None until their file was looked for
        self.cells_saved = None  # those in that file, as last read or written
        self.cells_error = None  # why that file couldn't be read: nothing may then be saved over it
        self.cells_changed = False           # (saved in a file of their own, for every kind of image: see cells.cells_path)
        self.stage_um = None     # (x, y) of the image's CENTRE on the microscope stage, um (its <Tile PosX/PosY>), to place it on the slide
        self.acquired = None     # when its first exposure was (a Windows file time), if its metadata says
        self.project_name = None  # the LAS X project it was scanned in, as its metadata says it
        self.scanned_in = None   # the LAS X project it was scanned in, lower case, if its metadata says (an overview's: see link_slides)
        self.slide_mark = None   # brought from another experiment: the id of the overview (slide) it is on, as written in its file (see
                                 # write_slide); an overview's: its id there
        self.slide_of = None     # the id of the overview it is on (an overview's: its own), or None: see link_slides
        self.copy_of = None      # (path, name) of the project it is copied from, while it is a copy that isn't saved yet: its files are still that
                                 # project's, and must not be written to (see XlefViewer._insert_copy)
        self.saved_name = name   # its name in the file (self.name may be a rename not saved yet)
        self.parent_file = None  # the .xlef/.xlcf whose <Children> refer to this image's .xlif (None: unknown)
        self.flipped = self.saved_flipped = False    # "Flip this section": as changed in the viewer / as in the file (see write_flip)
        self.rotated = self.saved_rotated = 0        # "Rotate +90°": quarter turns clockwise (0-3), the same way
        self.lif_block = None    # its data block, when it is an image in a .lif (or a pyramid level in a .lifext; see load_lif)
        self.read_only = False   # from a .lif: shown, never written (changes made in the viewer are only for viewing)
        self.vsi = None          # (.vsi path, scene index) when it is a scanned region of an Olympus .vsi, or a scene of a Zeiss .czi (read only;
                                 # see load_vsi). What is said of a .vsi below goes for a .czi and a .jpx too, unless `czi` or `jpx` is asked
        self.photo = False       # a .czi's: a color picture (brightfield), its channels red, green and blue
        self.tiff = None         # (path, 0) when it is a TIFF opened by itself, as ImageJ saves one (read only; see load_tiff)
        self.sidecar = None      # a .vsi's or TIFF's: the file next to it that its edits are saved in, as they can't go into it (see write_vsi_edits)

    @property
    def path(self):
        return self.xlif_path

    @property
    def side_source(self):
        """(file, index of the image in it) for an image whose edits go into a sidecar (a .vsi's scene, a TIFF); else None."""
        return self.vsi or self.tiff

    @property
    def czi(self):
        """In a Zeiss .czi."""
        return self.vsi is not None and czi_reader.is_czi(self.vsi[0])

    @property
    def jpx(self):
        """A section of a .jpx stack."""
        return self.vsi is not None and jpx_reader.is_jpx(self.vsi[0])

    @property
    def slide_kind(self):
        """What kind of file a .vsi's (.czi's, .jpx's) image is in, to say."""
        return "Zeiss .czi" if self.czi else ".jpx" if self.jpx else "Olympus .vsi"

    @property
    def whole_blocks(self):
        """A pixel read at a step stands for its whole block of step x step pixels (a .vsi); else for the one at the block's top-left
        corner (every step-th pixel of a TIFF, and the levels of a .czi or .jpx: see czi_reader)."""
        return self.vsi is not None and not self.czi and not self.jpx

    @property
    def ann_um(self):
        """The pixel size annotations are placed with (they are kept in metres): the image's own; for a TIFF that has none, 1 um stands
        for a pixel (so nothing may be measured on it); None: no annotations."""
        return self.pixel_um or (1.0 if self.tiff else None)

    @property
    def own_channels(self):
        """Its channels less those made in this viewer: the ones LAS X's metadata lists (those made here come after them)."""
        return [c for c in self.channels if c.derived is None]

    @property
    def luts_changed(self):
        return any(c.lut != c.saved_lut for c in self.channels)

    @property
    def channel_names_changed(self):
        return any(c.name != c.saved_name for c in self.channels)

    @property
    def contrast_changed(self):
        return any((c.black, c.white) != (c.saved_black, c.saved_white) for c in self.channels)

    @property
    def flip_changed(self):
        """Its flip or its turn (Rotate +90°) was changed (both are written by write_flip)."""
        return self.flipped != self.saved_flipped or self.rotated != self.saved_rotated

    @property
    def edited(self):
        """Changed in the viewer since it was read (whether or not that can be saved: see unsaved), its cells apart."""
        return (self.annotations_changed or self.name != self.saved_name or self.luts_changed or self.contrast_changed
                or self.flip_changed or self.channel_names_changed)

    @property
    def unsaved_edits(self):
        """Changed, and Save would write it: into its .xlif, or a .vsi's into its sidecar (a .lif's are only for viewing)."""
        return (not self.read_only or self.sidecar is not None) and self.edited

    @property
    def unsaved(self):
        return self.unsaved_edits or self.cells_changed or self.copy_of is not None

    def cells_note(self):
        """How its cells differ from those saved, e.g. "3 deleted, 9 kept"."""
        return cells.changes(self.cells_saved, self.cells, [c.name for c in self.channels])

    def all_files(self):
        return sorted(set(self.files.values()))

    def plane_files(self, z, c):
        """The files that plane (z, c) is read from (two or more for a channel worked out from others), those that are named."""
        page = self.pages.get((z, c))
        return page.files() if isinstance(page, MadePlane) else [f for f in [self.files.get((z, c))] if f]

    def online_only_files(self):
        return [f for f in self.all_files() if is_online_only(f)]


class FolderEntry:
    """A LAS X folder (.xlcf) or a nested experiment (.xlef). `path` is its file (None for a folder listed from the disk because its
    own file couldn't be read: it can't be renamed)."""

    def __init__(self, name, path=None):
        self.name, self.children, self.path = name, [], path
        self.saved_name = name
        self.parent_file = None
        self.annotations_changed = False
        self.order_changed = False   # what it lists, or their order, changed in the viewer (dragged, deleted) and not saved yet
        self.read_only = False       # from a .lif (path None, too: nothing is dragged into or out of it)
        self.vsi = False             # an Olympus .vsi (read only too, and no .xlef to save it as)
        self.tiff = False            # an ImageJ TIFF, opened by itself (the same)

    @property
    def unsaved(self):
        return not self.read_only and (self.name != self.saved_name or self.order_changed)


def _resolve(ref, base_dir):
    """A Leica reference ("..%5Csection1%20snc--c00.tif") as a path, relative to the folder of the file that holds it."""
    rel = unquote(ref).replace("\\", os.sep).replace("/", os.sep)
    return os.path.normpath(os.path.join(base_dir, rel))


def _children(element, base_dir, container=None):
    """The entries an <Element>'s <Children> refer to (other .xlif/.xlef files); each remembers `container` (the file referring to it)."""
    out = []
    kids = element.find("Children")
    if kids is None:
        return out
    refs = []
    for ref in kids.findall("Reference"):
        f = ref.get("File")
        if not f:
            continue
        path = _resolve(f, base_dir)
        if not os.path.basename(path).lower().startswith("iomanagerconfigu"):
            refs.append((ref, path))
    # (read together, not one after another: on a network drive each file costs a round trip to the server, and over wifi those
    # added up to seconds; the order stays the file's)
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        entries = list(pool.map(load_entry, [path for _, path in refs]))
    for (ref, _), entry in zip(refs, entries):
        if entry is not None:
            entry.parent_file = container
            entry.ref_uuid = ref.get("UUID") or ""
            out.append(entry)
    return out


def _folder_from_disk(xlcf_path):
    """A LAS X folder whose folder file (.xlcf) can't be read (one was found empty: 0 bytes): its contents as LAS X lays them out on
    disk instead, i.e. the images' .xlif files next to the .xlcf (in the folder's Metadata folder) and each subfolder's own .xlcf
    (<folder>/<sub>/Metadata/<sub>.xlcf). None if nothing is found."""
    meta = os.path.dirname(xlcf_path)
    here = os.path.dirname(meta)
    name = os.path.splitext(os.path.basename(xlcf_path))[0]
    try:        # (LAS X's references are lower case: the folder's name as it is on disk)
        name = next((d for d in os.listdir(os.path.dirname(here)) if d.lower() == os.path.basename(here).lower()), name)
    except OSError:
        pass
    folder = FolderEntry(f"{name} (folder file unreadable: images found on disk)")
    try:
        for f in sorted(os.listdir(meta)):
            low = f.lower()
            if low.endswith(".xlif") and "_pmd_" not in low and not low.endswith("_histo.xlif") and not low.startswith("iomanagerconfigu"):
                entry = load_entry(os.path.join(meta, f))
                if entry is not None:
                    folder.children.append(entry)
        for sub in sorted(os.listdir(here)):
            sub_meta = os.path.join(here, sub, "Metadata")
            if sub.lower() == "metadata" or not os.path.isdir(sub_meta):
                continue
            for f in sorted(os.listdir(sub_meta)):
                if f.lower().endswith(".xlcf"):
                    entry = load_entry(os.path.join(sub_meta, f))
                    if entry is not None:
                        folder.children.append(entry)
    except OSError:
        return None
    return folder if folder.children else None


def read_error_text(path, e):
    """The error of a file that can't be read, with what to do when it is macOS refusing access (EPERM, "Operation not permitted": a
    network or removable volume, Desktop, Documents or Downloads, before the program was allowed in)."""
    text = f"Can't read {os.path.basename(path)}: {e}"
    if sys.platform == "darwin" and getattr(e, "errno", None) == errno.EPERM:
        text += ("\n\nmacOS did not allow this program to read it. In System Settings > Privacy & Security > Files and Folders, turn on "
                 "\"Network Volumes\" (or the folder) for the Leica xlef viewer and Python, then open it again.")
    return text


def load_entry(path):
    """An .xlif/.xlef file as an ImageEntry, a FolderEntry, or None if it holds neither."""
    try:
        root = ET.parse(path).getroot()
    except (OSError, ET.ParseError) as e:
        if path.lower().endswith(".xlcf"):
            folder = _folder_from_disk(path)
            if folder is not None:
                return folder
        entry = ImageEntry(os.path.splitext(os.path.basename(path))[0], path)
        entry.problem = read_error_text(path, e)
        return entry
    element = root.find("Element")
    if element is None:
        return None
    name = element.get("Name") or os.path.splitext(os.path.basename(path))[0]
    base_dir = os.path.dirname(path)
    image = element.find("Data/Image")
    if image is not None:
        return _image_entry(name, path, element, image, base_dir)
    folder = FolderEntry(name, path)
    folder.children = _children(element, base_dir, path)
    return folder


TiffSample = collections.namedtuple("TiffSample", "page sample")
TiffSample.__doc__ = """Where one channel of an image is when its channels are the colours (samples) of one RGB TIFF: sample `sample` of
each pixel, of page `page` (None: the file's image). LAS X stores e.g. a slide's "Sample Overview" so."""


def _rgb_samples(entry, frames, dims, descs):
    """Channels stored as the colours of one TIFF (one <Frame> per layer, not per channel; each pixel holds every channel: the x
    dimension's BytesInc spans them all, each channel's BytesInc is where in the pixel it is): every channel gets that file, and its
    sample (TiffSample in entry.pages)."""
    nch = len(descs)
    if nch < 2 or not frames or len(frames) != entry.nz or any(re.search(r"--c\d+", f.lower()) for f in frames):
        return
    try:
        x_inc = int(dims["1"].get("BytesInc"))
        at = [int(cd.get("BytesInc") or 0) for cd in descs]
    except (KeyError, TypeError, ValueError):
        return
    size = x_inc // nch
    if size < 1 or x_inc != size * nch or sorted(at) != [k * size for k in range(nch)]:
        return
    for z in range(entry.nz):
        f = entry.files.get((z, 0))
        if f is None:
            continue
        for c in range(nch):
            entry.files[(z, c)] = f
            entry.pages[(z, c)] = TiffSample(None, at[c] // size)


def _sample(a, sample):
    """One colour of an RGB image's array: its samples last (rows, columns, samples), or first (samples, rows, columns)."""
    return a[..., sample] if a.ndim == 3 and a.shape[-1] <= 4 else a[sample]


def _ome_pages(entry, element, dims, descs, base_dir):
    """The other way LAS X stores an image: all its channels (and z planes) as the pages of one OME-TIFF, named by <OMETiffBlock
    File=... Offset=... Size=...> (or a few such blocks, each a part of the data). Which page holds which channel comes from the
    metadata alone (each channel's BytesInc, and the z dimension's, over one page's bytes): the TIFF is not opened, so an online-only
    one is not downloaded. Sets entry.files and entry.pages."""
    blocks = []
    for b in element.iter("OMETiffBlock"):
        try:
            blocks.append((int(b.get("Offset") or 0), int(b.get("Size") or 0), _resolve(b.get("File"), base_dir)))
        except (TypeError, ValueError):
            continue
    if not blocks or not entry.width or not entry.height:
        return
    try:
        page_bytes = int(dims["2"].get("BytesInc")) * entry.height          # (one row's bytes, times the rows)
        z_inc = int(dims["3"].get("BytesInc")) if "3" in dims else 0
    except (KeyError, TypeError, ValueError):
        return
    if page_bytes <= 0:
        return
    for c, cd in enumerate(descs):
        for z in range(entry.nz):
            try:
                at = int(cd.get("BytesInc") or 0) + z * z_inc
            except ValueError:
                return
            for offset, size, fpath in blocks:
                if offset <= at < offset + max(size, page_bytes) and (at - offset) % page_bytes == 0:
                    entry.files[(z, c)] = fpath
                    entry.pages[(z, c)] = (at - offset) // page_bytes
                    break


RawPlane = collections.namedtuple("RawPlane", "block at dtype shape")
RawPlane.__doc__ = """Where one channel (one layer) of an image is in a LAS X raw file: in a .lof (block None), `at` bytes into the
file's pixels, which start after its header (see lof_data_start); in a .lif or .lifext, `at` bytes into its data block `block` (see
lif_block_start). Rows of `shape` (rows, columns) pixels of `dtype`, one after another."""


def _raw_planes(entry, dims, descs, blocks, what):
    """Where each channel and layer of an image stored raw (uncompressed, LAS X's own formats) is: from the metadata alone (each
    channel's BytesInc, and the z dimension's; channel after channel, or layer after layer), so the file is not opened here. blocks:
    [(offset in the image's data, size, file, block id or None)]. Sets entry.files and entry.pages (RawPlane); `what` names the
    file in the problem when the layout is one this viewer doesn't read."""
    try:
        x_inc, y_inc = int(dims["1"].get("BytesInc")), int(dims["2"].get("BytesInc"))
        z_inc = int(dims["3"].get("BytesInc")) if "3" in dims else 0
        dtype = {1: np.dtype("<u1"), 2: np.dtype("<u2")}.get(x_inc)
        if dtype is None or y_inc != x_inc * entry.width:          # (each pixel one value, rows one after another: else not read)
            raise ValueError
        for c, cd in enumerate(descs):
            for z in range(entry.nz):
                at = int(cd.get("BytesInc") or 0) + z * z_inc
                for offset, size, fpath, block in blocks:
                    if offset <= at and at + y_inc * entry.height <= offset + size:
                        entry.files[(z, c)] = fpath
                        entry.pages[(z, c)] = RawPlane(block, at - offset, dtype, (entry.height, entry.width))
                        break
    except (KeyError, TypeError, ValueError):
        entry.files.clear()
        entry.pages.clear()
        entry.problem = entry.problem or f"The data is in a {what} file laid out in a way this viewer doesn't read."


def _lof_planes(entry, element, dims, descs, base_dir):
    """The third way LAS X stores an image: all its channels (and layers) in one .lof file, its own raw format, named by <Memory><Block
    File=... Offset=... Size=...>: a short header, the pixels (uncompressed, channel after channel), then the metadata again (see
    _raw_planes)."""
    blocks = []
    for b in element.iter("Block"):
        if (b.get("File") or "").lower().endswith(".lof"):
            try:
                blocks.append((int(b.get("Offset") or 0), int(b.get("Size") or 0), _resolve(b.get("File"), base_dir), None))
            except (TypeError, ValueError):
                continue
    if blocks and entry.width and entry.height:
        _raw_planes(entry, dims, descs, blocks, ".lof")


def _image_entry(name, path, element, image, base_dir, lif=None):
    """An image's ImageEntry from its <Element> (lif: (.lif or .lifext path, block id, size) when its data is a block of that file)."""
    entry = ImageEntry(name, path)
    desc = image.find("ImageDescription")
    dims = {d.get("DimID"): d for d in desc.iter("DimensionDescription")} if desc is not None else {}
    try:
        entry.width = int(dims["1"].get("NumberOfElements"))
        entry.height = int(dims["2"].get("NumberOfElements"))
        if "3" in dims:
            entry.nz = int(dims["3"].get("NumberOfElements"))
        length, unit = float(dims["1"].get("Length")), dims["1"].get("Unit", "m")
        scale = {"m": 1e6, "mm": 1e3, "um": 1.0, "µm": 1.0}.get(unit, 1e6)
        if entry.nz > 1:
            try:                    # (as for x: from the first plane's centre to the last's, over n - 1 steps)
                zl = abs(float(dims["3"].get("Length"))) * {"m": 1e6, "mm": 1e3, "um": 1.0, "µm": 1.0}.get(dims["3"].get("Unit", "m"), 1e6)
                entry.z_um = zl / (entry.nz - 1) or None
            except (TypeError, ValueError):
                pass
        # (LAS X's Length runs from the first pixel's centre to the last's: n - 1 pixels, as lif_to_xlef works it out too. Over n,
        # images of one scan came out a little apart, 0.57494-0.57497 um for 0.575002, by their widths.)
        entry.pixel_um = length * scale / (entry.width - 1) if entry.width > 1 else None
    except (KeyError, TypeError, ValueError):
        entry.problem = "The image size is missing from the metadata."
    if any(k not in ("1", "2", "3") for k in dims):
        entry.problem = entry.problem or ("This image has dimensions beyond x, y and z (time, tiles, ...), which this viewer doesn't show: "
                                          + ", ".join(sorted(dims)))

    # Channel names as typed in LAS X (widefield: WideFieldChannelInfo UserDefName; confocal: the dye name), and LAS X's display range.
    # Each channel is one of LAS X's settings (see channel_settings): usually channel k is setting k, but a setting left out of the
    # scan (DAPI, in some) shifts the rest, and the name and dye are the setting's.
    infos, entry.warning = las_x_settings(element)
    names = [(info.get("UserDefName") or "") if info is not None else "" for info in infos]  # (FluoCubeName is the filter cube, "MICA_WF")
    # LAS X's dye list (<Name>Foxp1</Name> <Fluochrome>Cy5</Fluochrome> <LutName>Red</LutName>), one per setting, in their order. A
    # channel LAS X left unnamed (UserDefName="", as in some experiments) takes its setting's name from it. (Not by colour: the list's
    # colours are the settings' first ones, and changed in LAS X they no longer match: "TH | Red" went to a channel shown red, CTB's.)
    dyes, listed = {}, []
    for d in element.iter():
        name, fluo = d.findtext("Name"), d.findtext("Fluochrome")
        if name and name.strip() and fluo is not None and d.find("LutName") is not None:
            if name.strip() not in dyes:            # (once each, should the list be there twice)
                listed.append(name.strip())
            dyes.setdefault(name.strip(), (fluo or "").strip())
    scaling = list(element.iter("ChannelScalingInfo"))
    descs = list(desc.iter("ChannelDescription")) if desc is not None else []
    settings = channel_settings(descs)
    for i, cd in enumerate(descs):
        bits = int(cd.get("Resolution") or 16)
        top = 2 ** bits - 1
        k = settings[i] if settings else i
        nm = names[k] if k < len(names) and names[k] else ""
        if not nm:
            for prop in cd.iter("ChannelProperty"):
                if prop.findtext("Key") == "DyeName" and prop.findtext("Value"):
                    nm = prop.findtext("Value")
        if not nm and (settings or len(listed) == len(descs)):     # (without the settings, only when there is one dye per channel)
            nm = listed[k] if k < len(listed) else ""
        lut = (cd.get("LUTName") or "Gray")
        named = bool(nm)
        nm = nm or f"Channel {i + 1} ({lut})"
        black, white = 0, top
        if i < len(scaling):
            try:
                b, w = float(scaling[i].get("BlackValue")), float(scaling[i].get("WhiteValue"))
                if 0 <= b <= w <= 1:
                    black, white = round(b * top), round(w * top)
                    if white == black and b < w:
                        white = black + 1
            except (TypeError, ValueError):
                pass
        ch = Channel(nm, lut, top, black, white, named)
        ch.setting = settings[i] if settings else None
        ch.light = channel_light(element, infos[k], top) if k < len(infos) and infos[k] is not None else None
        dye = dyes.get(nm) if named else None      # (only when it says more than the name does: not "EGFP" for "EGFP")
        if dye and dye.lower() != nm.lower():
            ch.dye = dye
        entry.channels.append(ch)

    # The TIFFs: one <Frame File=...> per channel (and z plane). File names carry --cNN (and --zNN); otherwise channels vary fastest.
    frames = [f.get("File") for f in element.iter("Frame") if f.get("File")]
    nch = max(len(entry.channels), 1)
    for k, ref in enumerate(frames):
        fpath = _resolve(ref, base_dir)
        low = os.path.basename(fpath).lower()
        mc, mz = re.search(r"--c(\d+)", low), re.search(r"--z(\d+)", low)
        c = int(mc.group(1)) if mc else k % nch
        z = int(mz.group(1)) if mz else (k // nch if len(frames) > nch else 0)
        entry.files[(z, c)] = fpath
    _rgb_samples(entry, frames, dims, descs)
    if lif is not None:              # (in a .lif or .lifext: its data block in that file)
        lif_path, block, size = lif
        entry.lif_block, entry.read_only, entry.full_bytes = block, True, size
        if entry.width and entry.height:
            _raw_planes(entry, dims, descs, [(0, size, lif_path, block)], os.path.splitext(lif_path)[1])
    elif not frames:
        _ome_pages(entry, element, dims, descs, base_dir)
    if not entry.files and lif is None:
        _lof_planes(entry, element, dims, descs, base_dir)
    kids = element.find("Children")
    for ref in (kids if kids is not None else []):
        if "_pmd_" in unquote(ref.get("File", "")).lower():
            entry.pyramid = _resolve(ref.get("File"), base_dir)
            break
    entry.annotations = [a for a in (Annotation.from_element(an) for an in element.iter("Annotation")) if a is not None]
    mine = next((at for at in element.iter("Attachment") if at.get("Name") == VIEWER_ATTACHMENT), None)
    entry.flipped = entry.saved_flipped = mine is not None and mine.get("FlipX") == "1"
    entry.rotated = entry.saved_rotated = _quarter_turns(mine)
    entry.slide_mark = (mine.get("Slide") or None) if mine is not None else None
    entry.project_name = (element.findtext(".//SamplePattern/ProjectName") or "").strip() or None
    entry.scanned_in = ((mine.get("SlideProject") if mine is not None else None) or entry.project_name or "").strip().lower() or None
    stamps = next(element.iter("TimeStampList"), None)
    try:
        entry.acquired = int(stamps.text.split(None, 1)[0], 16)
    except (AttributeError, IndexError, ValueError):
        pass
    renamed = _channel_names(mine)               # (channels renamed in this viewer: see write_channel_names)
    if renamed and len(renamed) == len(entry.channels):
        for ch, nm in zip(entry.channels, renamed):
            if nm:
                ch.name = ch.saved_name = nm
                ch.named = True
    for ch in derived_channels(mine, base_dir, len(entry.channels)):
        attach_channel(entry, ch)
    tile = next(element.iter("Tile"), None)
    try:
        if tile is not None:
            entry.stage_um = (float(tile.get("PosX")) * 1e6, float(tile.get("PosY")) * 1e6)
    except (TypeError, ValueError):
        pass
    if not entry.problem and not entry.files:
        entry.problem = "The metadata names no image files."
    return entry


def drive_root(path):
    """The drive, network share or mounted volume a path is on, for telling a deleted file from one whose drive isn't there right now:
    on Windows "D:\\" or "\\\\server\\share\\"; on a Mac, a volume other than the start-up disk, "/Volumes/<name>"; otherwise None (the
    start-up disk, always there)."""
    path = os.path.abspath(path)
    drive = os.path.splitdrive(path)[0]
    if drive:
        return drive + os.sep
    parts = path.split(os.sep)
    if len(parts) > 2 and parts[1] == "Volumes":
        return os.sep.join(parts[:3])
    return None


def drive_missing(path):
    """The drive, share or volume `path` is on, if it can't be reached (unplugged, not mounted, the network or VPN down); else None."""
    root = drive_root(path)
    return root if root is not None and not os.path.isdir(root) else None


def count_images(path):
    """How many images an .xlef holds, counting those inside its folders (.xlcf, or a nested .xlef). Reads only those container files,
    not the images' own .xlif files."""
    if path.lower().endswith(".lif"):          # (one file: its XML lists every image)
        return sum(1 for el in _lif_header(path)[0].iter("Element") if el.find("Data/Image") is not None and el.find("Memory") is not None)
    if imagej_tiff.is_tiff(path):
        return 1
    if czi_reader.is_czi(path):
        return czi_reader.count(path)[0]
    if jpx_reader.is_jpx(path):
        return jpx_reader.count(path)[0]
    return len(image_files(path))


def image_files(path, _seen=None):
    """The .xlif files of the images an .xlef holds, counting those inside its folders: see count_images."""
    seen = set() if _seen is None else _seen
    key = os.path.normcase(os.path.abspath(path))
    if key in seen:
        return []
    seen.add(key)
    kids = ET.parse(path).getroot().find("Element/Children")
    out = []
    for ref in (kids if kids is not None else []):
        if not ref.get("File"):
            continue
        child = _resolve(ref.get("File"), os.path.dirname(path))
        low = os.path.basename(child).lower()
        if low.startswith("iomanagerconfigu"):
            continue
        if low.endswith((".xlcf", ".xlef")):
            try:
                out += image_files(child, seen)
            except (OSError, ET.ParseError):
                if low.endswith(".xlcf"):           # (an unreadable folder file: what is on disk, see _folder_from_disk)
                    folder = _folder_from_disk(child)
                    out += _files_in(folder) if folder is not None else []
        else:
            out.append(child)
    return out


def _share_note(k, n):
    """"Yes", "No", or "5 of 29", for the recent list."""
    return "No" if k == 0 else "Yes" if k >= n else f"{k} of {n}"


def added_note(path, n_images):
    """Whether an experiment's images have channels added in this viewer (Subtract channels), for the recent list: "Yes", "No", "5 of 29",
    or "" if that can't be told (without downloading files that are online-only). An .xlef's are listed in its images' .xlif files:
    all of them are read, several at once."""
    try:
        if czi_reader.is_czi(path):
            side = vsi_edits_path(path)
            if os.path.exists(side) and is_online_only(side):
                return ""
            return _share_note(sum(1 for sc in (read_vsi_edits(path) or {"scenes": []})["scenes"] if isinstance(sc, dict) and sc.get("made")), n_images)
        if jpx_reader.is_jpx(path):         # (a new .jpx, every section with the channel: only the Section Assembler's say so)
            about = jpx_reader.Stack(path).aligner
            return "" if not about else "Yes" if json.loads(about.decode("utf-8")).get("subtracted_channels") else "No"
        if not path.lower().endswith(".xlef"):
            return "No"
        look = image_files(path)
        if any(map(is_online_only, look)):
            return ""

        def has_added(f):
            with open(f, "rb") as x:
                text = x.read()
            return b"<DerivedChannel" in text or b"<ComputedChannel" in text
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            return _share_note(sum(pool.map(has_added, look)), n_images)
    except (OSError, ValueError, AttributeError, ET.ParseError):
        return ""


def pyramid_note(path, n_images):
    """Whether LAS X made a pyramid (reduced copies) for an experiment's images, for the recent list: "Yes", "No", or "5 of 29". Lists
    only the Pyramid folder's metadata (one _pmd_0.xlif per image that has a pyramid), so it is quick on a network drive too. For a
    .lif: the XML of the .lifext next to it (one group of levels per image)."""
    try:
        if czi_reader.is_czi(path):
            k = czi_reader.count(path)[1]
        elif jpx_reader.is_jpx(path):
            k = jpx_reader.count(path)[1]
        elif path.lower().endswith(".lif"):
            groups = _lif_header(os.path.splitext(path)[0] + ".lifext")[0].findall("ChildrenOf")
            k = sum(1 for g in groups if any("_pmd_" in (e.get("Name") or "") for e in g.findall("Element")))
        else:
            # LAS X's levels are in the Pyramid folder beside the .xlef. A copy made by Make pyramids (<name>_pyramid.xlef, beside the
            # experiment) uses those too, and has its own for the images LAS X made none for, in <name>_pyramid/Pyramid.
            folders = [os.path.join(os.path.dirname(path), "Pyramid", "Metadata")]
            base = os.path.splitext(path)[0]
            if base.endswith(xlef_pyramids.SUFFIX):
                folders.append(os.path.join(base, "Pyramid", "Metadata"))
            elif not os.path.isfile(base + xlef_pyramids.SUFFIX + ".xlef"):         # (a .czi's copy has its own there: see czi_to_xlef)
                folders.append(os.path.join(base + xlef_pyramids.SUFFIX, "Pyramid", "Metadata"))
            images = set()
            for folder in folders:          # (either may be missing: LAS X made none, or this isn't a copy)
                try:
                    names = os.listdir(folder)
                except OSError:
                    continue
                images |= {f.lower()[:-len("_pmd_0.xlif")] for f in names if f.lower().endswith("_pmd_0.xlif")}
            k = len(images)
    except (OSError, ValueError, ET.ParseError):
        return "No"
    return _share_note(k, n_images)


def _resolution_text(step):
    """How much of the image's resolution a read at `step` (every step-th pixel, in each direction) has: "full resolution", "1/2 resolution"."""
    return "full resolution" if step == 1 else f"1/{step} resolution"


def tiff_compression(path):
    """The compression of a TIFF's first image, as "none", "LZW", "ADOBE_DEFLATE", ...; None if it can't be told. Reads the header only."""
    try:
        with tifffile.TiffFile(path) as t:
            c = t.pages[0].compression
        return "none" if int(c) == 1 else getattr(c, "name", str(c))
    except Exception:
        return None


def storage_notes(entries, path):
    """For a project's note: how its pixels are stored (separate TIFFs, OME-TIFF, or raw data in .lof/.lif), whether they are compressed
    (the first image of up to 5 images spread through the project is looked at; an online-only file is not, since reading it would
    download it), and whether LAS X made pyramids (see pyramid_note). A list of lines."""
    shown = [e for e in entries if e.width and e.files]
    n = len(shown)
    kinds = {"raw": [], "ome": [], "tiff": [], "vsi": [], "czi": [], "jpx": [], "ij": []}
    for e in shown:
        raw = e.lif_block is not None or any(isinstance(p, RawPlane) for p in e.pages.values())
        kinds["czi" if e.czi else "jpx" if e.jpx else "vsi" if e.vsi else "ij" if e.tiff else "raw" if raw else "ome" if any(not isinstance(p, MadePlane) for p in e.pages.values()) else "tiff"].append(e)
    names = {"raw": "raw data (.lof / .lif)", "ome": "OME-TIFF (all channels in one file)", "tiff": "separate TIFFs (one per channel and layer)",
             "vsi": "Olympus .vsi (JPEG 2000 tiles in .ets files, with a pyramid)", "czi": "Zeiss .czi (one file)", "jpx": ".jpx (one file: JPEG 2000, which loses a little)",
             "ij": "one TIFF (all its channels and layers)"}
    present = [k for k in kinds if kinds[k]]
    lines = []
    if present:
        lines.append("Stored as: " + (names[present[0]] if len(present) == 1 else
                                      ", ".join(f"{names[k]} {len(kinds[k])} of {n}" for k in present)))
    tiffs = kinds["tiff"] + kinds["ome"] + kinds["ij"]
    found, looked = set(), 0
    for e in [tiffs[int(i * len(tiffs) / 5)] for i in range(5)] if len(tiffs) > 5 else tiffs:
        f = next(iter(e.all_files()), None)
        if f and not is_online_only(f):
            comp = tiff_compression(f)
            if comp is not None:
                found.add(comp)
                looked += 1
    if kinds["raw"]:
        found.add("none")
    if found:
        text = next(iter(found)) if len(found) == 1 else "mixed (" + ", ".join(sorted(found)) + ")"
        lines.append(f"Compression: {text}" + (f" (looked at {looked} of {len(tiffs)} images)" if len(tiffs) > looked and tiffs else ""))
    elif tiffs:
        lines.append("Compression: not checked (the files are online-only)")
    if n and len(kinds["vsi"]) == n:            # (a .vsi has its own pyramid, in its .ets files; LAS X's kind is not asked about)
        lines.append("Pyramids: yes (the .vsi's own)")
    elif n and len(kinds["jpx"]) == n:
        lines.append("Pyramids: yes (the .jpx's own)")
    elif n and len(kinds["czi"]) == n:
        k = sum(1 for e in shown if e.vsi_pyramid)
        lines.append("Pyramids: " + ("yes (the .czi's own)" if k == n else f"{k} of {n} (the .czi's own)" if k else "none"))
    elif n:
        lines.append("Pyramids: " + pyramid_note(path, n).replace("Yes", "yes").replace("No", "none"))
    return lines


def _files_in(folder):
    return [f for c in folder.children for f in (_files_in(c) if isinstance(c, FolderEntry) else [c.xlif_path])]


# LAS X annotation types (<Annotation type=...> in an image's "Annotations" attachment), worked out from LAS X 1.15's own drawing of them.
# The last two are this viewer's own, for ImageJ's outlines (see XlefViewer.load_rois): only ever saved in a sidecar, never in LAS X's files.
ANNOTATION_KINDS = {128: "measure", 2: "line", 256: "arrow", 16: "rectangle", 32: "ellipse", 512: "text", 900001: "polygon",
                    900002: "polyline"}
CLOSED = ("rectangle", "ellipse", "polygon")     # (drawn back to their first point, and picked by their inside)
TWO_POINT = ("measure", "line", "arrow")     # (drawn from one end to the other; an arrow's head is at its second point)
ANNOTATION_TYPES = {kind: t for t, kind in ANNOTATION_KINDS.items()}
ELLIPSE_POINTS = 100     # LAS X writes an ellipse as 100 points, at angles 0, 2pi/99, ..., 2pi (the last repeats the first)


class Annotation:
    """One LAS X annotation, kept in LAS X's own terms so that it can be edited and written back: its XML attributes (all of them, so
    that those this viewer doesn't use are written back unchanged) and its vertices.
    Geometry: metres from the image's CENTRE, y down. A vertex is scaled (transScalingX/Y), rotated by transRotation (degrees, clockwise
    on screen) and moved by transTransX/Y. A text's move is its top-left corner. Unknown types are shown as an open line through their
    vertices ("other") and written back as they were."""

    def __init__(self, attrs, verts):
        self.attrs = dict(attrs)
        self.verts = [tuple(v) for v in verts]

    @classmethod
    def from_element(cls, el):
        try:
            return cls(el.attrib, [(float(v.get("x")), float(v.get("y"))) for v in el.iter("Vertex")])
        except (TypeError, ValueError):
            return None

    @classmethod
    def new(cls, kind, color, center_m, verts, rotation=0.0, text=""):
        """A new annotation, with the attributes LAS X gives its own."""
        attrs = {"color": str(argb_of(color)), "fontName": "Arial", "fontSize": "10", "fontStyle": "Regular",
                 "type": str(ANNOTATION_TYPES[kind]), "name": "", "visibleLabel": "True", "visible": "True", "transRotation": "0",
                 "transTransX": "0", "transTransY": "0", "transScalingX": "1", "transScalingY": "1"}
        if kind == "measure":
            attrs["showLineEnds"] = "True"
        if kind == "arrow":
            attrs["linewidth"] = "6"     # (as LAS X writes its arrows)
        if kind == "text":
            attrs["text"] = text
            attrs["showBorder"] = "False"
            verts = [(0.0, 0.0)] * 4
        a = cls(attrs, verts)
        a.set_pose(center_m, rotation)
        return a

    def _f(self, key, default=0.0):
        try:
            return float(self.attrs.get(key) or default)
        except ValueError:
            return default

    @property
    def kind(self):
        try:
            return ANNOTATION_KINDS.get(int(self.attrs.get("type") or 0), "other")
        except ValueError:
            return "other"

    @property
    def visible(self):
        return self.attrs.get("visible", "True") != "False"

    @property
    def color(self):
        return "#%06x" % ((int(self.attrs.get("color") or -1) & 0xFFFFFFFF) & 0xFFFFFF)

    @color.setter
    def color(self, hex_color):
        self.attrs["color"] = str(argb_of(hex_color))

    @property
    def text(self):
        return (self.attrs.get("text") or "").replace("\r\n", "\n")

    @text.setter
    def text(self, value):
        self.attrs["text"] = value.replace("\r\n", "\n").replace("\n", "\r\n")

    @property
    def font(self):
        style = self.attrs.get("fontStyle") or ""
        return (self.attrs.get("fontName") or "Arial", int(self._f("fontSize", 10)), "bold" if "Bold" in style else "normal")

    @property
    def center(self):
        return self._f("transTransX"), self._f("transTransY")

    @property
    def rotation(self):
        return self._f("transRotation")

    def set_pose(self, center_m, rotation=None):
        self.attrs["transTransX"], self.attrs["transTransY"] = _num(center_m[0]), _num(center_m[1])
        if rotation is not None:
            self.attrs["transRotation"] = _num(rotation % 360)

    def local(self):
        """The vertices with the scaling applied (metres, before rotation and move)."""
        sx, sy = self._f("transScalingX", 1), self._f("transScalingY", 1)
        return [(x * sx, y * sy) for x, y in self.verts]

    def set_local(self, verts):
        """New vertices (metres, before rotation and move); the scaling is folded into them."""
        self.verts = [tuple(v) for v in verts]
        self.attrs["transScalingX"] = self.attrs["transScalingY"] = "1"

    def to_world(self, x, y):
        """A local point (metres) -> metres from the image centre."""
        r = np.radians(self.rotation)
        c, s = np.cos(r), np.sin(r)
        tx, ty = self.center
        return tx + x * c - y * s, ty + x * s + y * c

    def to_local(self, x, y):
        r = np.radians(self.rotation)
        c, s = np.cos(r), np.sin(r)
        dx, dy = x - self.center[0], y - self.center[1]
        return dx * c + dy * s, -dx * s + dy * c

    def points(self):
        """Where it is drawn: metres from the image centre (text: its top-left corner only)."""
        if self.kind == "text":
            return [self.center]
        return [self.to_world(x, y) for x, y in self.local()]

    def outline(self):
        """points(), and the first again at the end for a polygon."""
        pts = self.points()
        return pts + pts[:1] if self.kind == "polygon" else pts

    @property
    def label(self):
        """The name shown in the middle of an ImageJ outline, or ""."""
        return self.attrs.get("roiLabel") or ""

    def half_size(self):
        """Half width and half height of a rectangle or ellipse, in its own (unrotated) frame, metres."""
        loc = self.local()
        return max((abs(x) for x, _ in loc), default=0.0), max((abs(y) for _, y in loc), default=0.0)

    def set_half_size(self, a, b):
        a, b = max(a, 1e-7), max(b, 1e-7)
        if self.kind == "ellipse":
            t = np.linspace(0, 2 * np.pi, ELLIPSE_POINTS)
            self.set_local(list(zip(a * np.cos(t), b * np.sin(t))))
        else:
            self.set_local([(-a, -b), (a, -b), (a, b), (-a, b)])

    def length_label(self):
        """A line's length, as LAS X shows it, or ""."""
        if self.kind != "measure" or len(self.verts) != 2 or self.attrs.get("visibleLabel") == "False":
            return ""
        (x0, y0), (x1, y1) = self.local()
        return f"{np.hypot(x1 - x0, y1 - y0) * 1e6:.2f} µm"

    def to_xml(self, indent, nl):
        """The <Annotation> element, as LAS X writes it."""
        attrs = " ".join(f'{k}="{_xml_attr(v)}"' for k, v in self.attrs.items())
        lines = [f"{indent}<Annotation {attrs}>"]
        lines += [f'{indent}  <Vertex x="{_num(x)}" y="{_num(y)}" />' for x, y in self.verts]
        lines.append(f"{indent}</Annotation>")
        return nl.join(lines)


ROI_WAIT = 12            # s to wait for an ImageJ ROI file before saying that it isn't coming (see XlefViewer.load_rois)
MEASURE_FONT_SCALE = 1.3      # a measuring line's length is written this much larger than its font size (see measure_label)
MEASURE_GAP = 7               # screen px between a measuring line and its length
ROI_LABEL_FONT = ("Arial", 11, "bold")       # an ImageJ outline's name


def polygon_holds(pts, p):
    """(whether point p is inside the polygon, its area); pts: its points, the first again at the end."""
    inside, area = False, 0.0
    for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
        area += x0 * y1 - x1 * y0
        if (y0 > p[1]) != (y1 > p[1]) and p[0] < x0 + (p[1] - y0) * (x1 - x0) / (y1 - y0):
            inside = not inside
    return inside, abs(area) / 2


ANNOTATIONS_BLOCK = re.compile(r'([ \t]*)(<Attachment\b[^>]*\bName="Annotations"[^>]*?)(/>|>.*?</Attachment>)', re.S)
BACKUP_SUFFIX = ".bak"
OLD_BACKUP_SUFFIXES = (".before_xlef_viewer.bak",)       # (what earlier versions called it: such a backup is the original too)
NO_SLIDE = "-"           # (ImageEntry.slide_mark of an image brought from an experiment that has no overview)
VIEWER_ATTACHMENT = "JhouXlefViewer"     # this viewer's own <Attachment> in an image's .xlif: what LAS X has no place for (see write_flip)


def write_annotations(xlif_path, annotations):
    """Write `annotations` into the image's .xlif: ONLY its "Annotations" attachment is replaced (or added, at the end of the <Image>
    element, where LAS X puts it); every other byte of the file stays as it was (encoding, BOM, line endings). A copy of the file as it
    was before the viewer first changed it is kept next to it (BACKUP_SUFFIX). The new file is checked (it must read back, with these
    annotations) and written to a temporary file first, then moved over the old one. Returns the backup's path."""
    if any(a.kind in ("polygon", "polyline") for a in annotations):
        raise ValueError("ImageJ outlines can't be saved in LAS X's files")
    with open(xlif_path, "rb") as f:
        raw = f.read()
    bom = raw.startswith(b"\xef\xbb\xbf")
    text = raw.decode("utf-8-sig")
    nl = "\r\n" if "\r\n" in text else "\n"
    m = ANNOTATIONS_BLOCK.search(text)
    if m:
        indent, opening = m.group(1), m.group(2) + ">"
        start, end = m.start(), m.end()
    else:
        close = re.search(r"([ \t]*)</Image>", text)
        if close is None:
            raise ValueError("no <Image> element in the file")
        indent = close.group(1) + "  "
        opening = '<Attachment Name="Annotations" Application="LAS AF" Version="1.0">'
        start = end = close.start()
    body = [indent + opening] + [a.to_xml(indent + "  ", nl) for a in annotations] + [indent + "</Attachment>"]
    block = nl.join(body) + ("" if m else nl)
    new_text = text[:start] + block + text[end:]
    # (check before writing anything: the file must read back, with these annotations)
    root = ET.fromstring(new_text.encode("utf-8"))
    back = [Annotation.from_element(e) for e in root.iter("Annotation")]
    if len(back) != len(annotations) or any(b is None or b.attrs != a.attrs or len(b.verts) != len(a.verts)
                                            for a, b in zip(annotations, back)):
        raise ValueError("the annotations did not read back as written")
    return _write_text(xlif_path, new_text, bom)


def _real_case(path):
    """The path with its last part spelt as on disk (Windows ignores case, LAS X's references are lower case: "section1 snc.xlif" for
    "Section1 SNC.xlif"). Unchanged if it isn't found."""
    folder, name = os.path.split(path)
    try:
        return os.path.join(folder, next((n for n in os.listdir(folder) if n.lower() == name.lower()), name))
    except OSError:
        return path


def _read_text(path):
    """A LAS X XML file's text, and whether it starts with a byte-order mark (kept when it is written back)."""
    with open(path, "rb") as f:
        raw = f.read()
    return raw.decode("utf-8-sig"), raw.startswith(b"\xef\xbb\xbf")


def _write_text(path, new_text, bom):
    """Write a LAS X file the careful way: a copy of it as it was before the viewer first changed it is kept next to it (BACKUP_SUFFIX),
    and the new text goes to a temporary file first, which then replaces the old one. Returns the backup's path."""
    if path.lower().endswith((".lif", ".lifext", ".lof", ".vsi", ".czi", ".jpx", ".ets", ".tif", ".tiff")):
        raise ValueError(f"{os.path.basename(path)} is read only here")       # (never written into: see ImageEntry.read_only)
    path = _real_case(path)          # (so that the file keeps its name exactly as it is: LAS X's references are lower case)
    backup =next((path + s for s in OLD_BACKUP_SUFFIXES if os.path.exists(path + s)), path + BACKUP_SUFFIX)
    if not os.path.exists(backup):
        shutil.copy2(path, backup)
    tmp = path + ".xlef_viewer_tmp"
    with open(tmp, "wb") as f:
        f.write((b"\xef\xbb\xbf" if bom else b"") + new_text.encode("utf-8"))
    safe_replace.replace(tmp, path)
    return backup


ELEMENT_NAME = re.compile(r'(<Element\b[^>]*?\bName=")([^"]*)(")')
OPEN_WITH_PROGID = "JhouLab.BrainAnatomyTools.XlefViewer.File"     # as in register_file_types.ps1
OPEN_WITH_CLASSES = r"Software\Classes"                             # (under HKEY_CURRENT_USER; for tests: another key)
AUTO_UPDATE_NOTE = ("Applies to all the Brain-anatomy-tools apps on this computer. Once it is downloaded, you choose to restart now or later;\n"
                    "if an experiment is open, the viewer doesn't offer to restart: the new version runs the next time it starts. Off: the menu only says that updates are available.")
RESTART_NOTICE_MS = 1000          # how long "Restarting the viewer..." shows before an update's restart (see XlefViewer._restart)
OPEN_WITH_NOTE = ("Add: allows user to open with XLEF viewer by right-clicking .xlef, .xlif or .lif files in Windows Explorer.\n"
                  "The viewer adds (or repairs) this itself when it starts, unless you remove it here.")


def open_with_command():
    """What Explorer's Open with > Leica xlef viewer runs (see register_file_types.ps1), or None: not listed (or not Windows)."""
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, rf"{OPEN_WITH_CLASSES}\{OPEN_WITH_PROGID}\shell\open\command") as k:
            return winreg.QueryValue(k, None) or None
    except (ImportError, OSError):
        return None


OPEN_WITH_EXTENSIONS = (".xlef", ".xlif", ".lif")                    # as in register_file_types.ps1
AUTO_OPEN_WITH = True        # at startup, list the viewer under Open with if it isn't (see XlefViewer._keep_open_with; tests: False)


def open_with_missing():
    """The file types (of OPEN_WITH_EXTENSIONS) whose Open with list doesn't have this viewer's entry."""
    try:
        import winreg
    except ImportError:
        return list(OPEN_WITH_EXTENSIONS)
    missing = []
    for ext in OPEN_WITH_EXTENSIONS:
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, rf"{OPEN_WITH_CLASSES}\{ext}\OpenWithProgids") as k:
                winreg.QueryValueEx(k, OPEN_WITH_PROGID)
        except OSError:
            missing.append(ext)
    return missing


def open_with_status():
    """Where Explorer's Open with stands for this viewer: ("none", []) not listed; ("elsewhere", []) listed for a viewer in another
    folder; ("partly", missing extensions) listed here but taken off some file types; ("ok", []) listed here for all of them."""
    command = open_with_command()
    if command is None:
        return "none", []
    if os.path.normcase(viewer_bat()) not in os.path.normcase(command):
        return "elsewhere", []
    missing = open_with_missing()
    return ("partly", missing) if missing else ("ok", [])


def viewer_bat():
    """run-xlef-viewer.bat, in the folder above this file's."""
    return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "run-xlef-viewer.bat")


def set_open_with(remove=False):
    """Lists this viewer under Open with for Leica files (or, remove: takes it away again), by register_file_types.ps1. Returns
    (ok, what it said)."""
    import subprocess
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "register_file_types.ps1")
    args = ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", script,
            "-Classes", "HKCU:\\" + OPEN_WITH_CLASSES]
    args += ["-Remove"] if remove else ["-Bat", viewer_bat()]
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=60, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, str(e)
    return r.returncode == 0, (r.stdout + r.stderr).strip()


THUMB_CACHE_NOTE = ("Kept in {folder},\n"
                    "so that they show at once next time. Cleared, they are made again as they are needed (reading the images).")
PREVIEW_MEMORY_NOTE = ("Holds previews of recently viewed images, and of ones loaded in the background so they open at once.\n"
                       "Any room the previews don't need keeps sharp views you zoomed into before,\n"
                       "so returning to them needs no reading (these are dropped first when previews need the space).\n"
                       "Memory is only used as images are loaded.")
RENAME_NOTE = ("Off: a rename changes only the name LAS X shows (in its .xlif / .xlcf).\n"
               "On: the image's .xlif and channel TIFFs, or the folder, get the new name too.")
READING_MODES = {"auto": "Automatic (based on file read speed)", "sharp": "Always the sharpest",
                 "save": "Save reading (for a slow connection)"}
READING_NOTE = (f"Automatic: on slower drives or network shares (speed < {SLOW_RATE / 1e6:.0f} MB/s), images at middle zoom levels\n"     # (as _measured_slow)
                "may show at lower resolution to reduce disk reads. On fast drives, sharp pictures are read at once.\n"
                "Always the sharpest: read as soon as more detail would show. Save reading: always the slower-connection way.")
FLIP_NOTE = ("On: flip/mirror and rotation status is saved into the section's metadata (.xlif) in a custom field, so it goes\n"
             "with the files to other computers. LAS X keeps this field when it saves (tested with LAS X 6.2), but doesn't read it.\n"
             "Off: flip and rotation status are kept on this computer only, and LAS X's files are unmodified.")
BAD_NAME_CHARS = '\\/:*?"<>|'


def load_name(path):
    """The <Element Name> of a LAS X file, or None."""
    try:
        return ET.parse(path).getroot().find("Element").get("Name")
    except (OSError, ET.ParseError, AttributeError):
        return None


def with_element_name(text, new_name):
    """The file's text with its <Element Name="..."> (the name LAS X shows) changed; checked to read back."""
    m = ELEMENT_NAME.search(text)
    if m is None:
        raise ValueError("the file has no element name")
    new_text = text[:m.start(2)] + _xml_attr(new_name) + text[m.end(2):]
    if ET.fromstring(new_text.encode("utf-8")).find("Element").get("Name") != new_name:
        raise ValueError("the new name did not read back")
    return new_text


def write_luts(path, luts):
    """Write the channels' colour maps into an image's .xlif, as LAS X does: only the LUTName of each <ChannelDescription> changes
    (in order; e.g. "Cyan", or "Gradient (255,119,104)" for a custom colour). Checked to read back; backed up (see _write_text)."""
    text, bom = _read_text(path)
    tags = list(re.finditer(r"<ChannelDescription\b[^>]*>", text))
    if len(tags) != len(luts):
        raise ValueError(f"the file has {len(tags)} channels, not {len(luts)}")
    out, last = [], 0
    for m, lut in zip(tags, luts):
        tag = m.group(0)
        new_tag, n = re.subn(r'\bLUTName="[^"]*"', f'LUTName="{_xml_attr(lut)}"', tag)
        if n == 0:
            new_tag = tag[:-1].rstrip("/").rstrip() + f' LUTName="{_xml_attr(lut)}"' + ("/>" if tag.endswith("/>") else ">")
        out += [text[last:m.start()], new_tag]
        last = m.end()
    new_text = "".join(out) + text[last:]
    back = [cd.get("LUTName") for cd in ET.fromstring(new_text.encode("utf-8")).iter("ChannelDescription")]
    if back != list(luts):
        raise ValueError("the colour maps did not read back as written")
    return _write_text(path, new_text, bom)


def write_contrast(path, ranges, tops):
    """Write the channels' display ranges (black, white in pixel values; tops: each channel's largest value) into an image's .xlif, as
    LAS X keeps them: BlackValue/WhiteValue (0-1) of each <ChannelScalingInfo> (in order, one per channel), Automatic="0". Nothing
    else changes. Checked to read back; backed up (see _write_text)."""
    text, bom = _read_text(path)
    tags = list(re.finditer(r"<ChannelScalingInfo\b[^>]*>", text))
    if len(tags) != len(ranges):
        raise ValueError(f"the file has contrast for {len(tags)} channels, not {len(ranges)}")
    out, last = [], 0
    for m, (lo, hi), top in zip(tags, ranges, tops):
        tag = m.group(0)
        for key, v in (("BlackValue", f"{lo / top:.12f}"), ("WhiteValue", f"{hi / top:.12f}"), ("Automatic", "0")):
            tag, n = re.subn(rf'\b{key}="[^"]*"', f'{key}="{v}"', tag)
            if n == 0:
                tag = tag[:-1].rstrip("/").rstrip() + f' {key}="{v}"' + (" />" if tag.endswith("/>") else ">")
        out += [text[last:m.start()], tag]
        last = m.end()
    new_text = "".join(out) + text[last:]
    back = [(round(float(e.get("BlackValue")) * top), round(float(e.get("WhiteValue")) * top))
            for e, top in zip(ET.fromstring(new_text.encode("utf-8")).iter("ChannelScalingInfo"), tops)]
    if back != [tuple(r) for r in ranges]:
        raise ValueError("the contrast did not read back as written")
    return _write_text(path, new_text, bom)


def _quarter_turns(attachment):
    """The section's turn (quarter turns clockwise, 0-3) from this viewer's attachment in its .xlif (see write_flip): Rotate="90" (its
    degrees), or, as earlier versions wrote it, Rotate180="1"; 0 without either."""
    if attachment is None:
        return 0
    deg = attachment.get("Rotate")
    if deg is not None:
        try:
            return int(round(float(deg) / 90)) % 4
        except ValueError:
            return 0
    return 2 if attachment.get("Rotate180") == "1" else 0


def _channel_names(attachment):
    """The channel names written by write_channel_names into this viewer's attachment ("" for one left as LAS X has it), or None."""
    raw = attachment.get("ChannelNames") if attachment is not None else None
    if not raw:
        return None
    try:
        names = json.loads(raw)
        return [str(n) for n in names] if isinstance(names, list) else None
    except ValueError:
        return None


def write_channel_names(path, names):
    """Write the channels' names (as renamed in the viewer) into an image's .xlif: into this viewer's attachment (ChannelNames, a JSON
    list: what the viewer reads), and, for a widefield image, as LAS X's own UserDefName of each channel's <WideFieldChannelInfo> too
    (every one listed for it: LAS X lists the active channel twice), so that LAS X shows them. Checked to read back; backed up."""
    text, bom = _read_text(path)
    ids = sorted({m.group(1) for m in re.finditer(r'<WideFieldChannelInfo\b[^>]*\bChannel="([^"]*)"', text)},
                 key=lambda k: int(k) if k.isdigit() else 1 << 30)
    if len(ids) == len(names):
        def one(m):
            tag = m.group(0)
            cid = re.search(r'\bChannel="([^"]*)"', tag).group(1)
            value = _xml_attr(names[ids.index(cid)])
            new, n = re.subn(r'\bUserDefName="[^"]*"', lambda _: f'UserDefName="{value}"', tag)     # (a function: a \ in it is kept)
            return new if n else tag[:-1].rstrip("/").rstrip() + f' UserDefName="{value}"' + ("/>" if tag.endswith("/>") else ">")
        text = re.sub(r'<WideFieldChannelInfo\b[^>]*\bChannel="[^"]*"[^>]*>', one, text)
    return _write_viewer_attachment(path, {"ChannelNames": json.dumps(list(names))}, text, bom)


DERIVED = re.compile(r"[ \t]*<(Derived|Computed)Channel\b.*?</\1Channel>[ \t]*\r?\n?", re.S)


def derived_channels(attachment, base_dir, own=1 << 20):
    """The channels made in this viewer (see channel_subtract), as Channel objects, from its own attachment in an image's .xlif:
      <DerivedChannel Name="Cy5 minus AF555" LUTName="Red" Max="65535" Black="0" White="3000" Base="Cy5" Adjust="AF555" Amount="0.12"
                      Background="310" ByHand="0" ShiftX="0" ShiftY="0" Date="2026-12-27 14:05">
        <DerivedFrame Z="0" File="..%5CSection1--sub01--z00.tif" />                             (full resolution, one per plane)
        <DerivedLevel Level="0" Z="0" File="..." />                                             (per pyramid level and plane)
    LAS X ignores it. (File="..." as in LAS X's own references, so that moving, renaming, copying or deleting the section takes
    these files along: see owned_files, _moved_text, xlef_pyramids.Job.) That is how they were made before 2027; now nothing is written
    but what the channel is made of, and it is worked out when it is read (see MadePlane):
      <ComputedChannel Name="..." (the same, to Date) Id="..." Recipe="{...}"></ComputedChannel>
    (another name, so that an older viewer, which can't show it, passes over it). own: how many channels the image has of its own."""
    out = []
    for d in (attachment if attachment is not None else []):
        if d.tag not in ("DerivedChannel", "ComputedChannel"):
            continue
        try:
            ch = Channel(d.get("Name"), d.get("LUTName") or "Gray", int(d.get("Max")), int(d.get("Black")), int(d.get("White")))
            ch.derived = {"base": d.get("Base"), "adjust": d.get("Adjust"), "amount": float(d.get("Amount")),
                          "background": float(d.get("Background") or 0), "by_hand": d.get("ByHand") == "1",
                          "shift": (float(d.get("ShiftX") or 0), float(d.get("ShiftY") or 0)), "date": d.get("Date"),
                          "frames": {int(f.get("Z")): _resolve(f.get("File"), base_dir) for f in d.iter("DerivedFrame")}, "levels": {}}
            if d.tag == "ComputedChannel":
                recipe = json.loads(d.get("Recipe") or "")
                if not czi_reader.good_recipe(recipe, own):
                    raise ValueError("its recipe isn't one")
                ch.derived.update(recipe=recipe, id=d.get("Id"), amount=float(recipe["amount"]), background=float(recipe["background"]),
                                  shift=tuple(map(float, recipe["shift"])))
            for f in d.iter("DerivedLevel"):
                ch.derived["levels"].setdefault(int(f.get("Level")), {})[int(f.get("Z"))] = _resolve(f.get("File"), base_dir)
        except (KeyError, TypeError, ValueError) as e:
            print(f"Not used: an added channel in {base_dir}: {e!r}")
            continue
        out.append(ch)
    return out


def _first_own(recipe):
    """The image's own channel that a recipe's base channel is, or is made from."""
    while type(recipe) is not int:
        recipe = recipe["base"]
    return recipe


def _place_channel(entry, i, ch):
    """`ch`, a channel made in this viewer, is the image's channel number i: where its pixels come from."""
    for z in range(entry.nz):
        entry.files.pop((z, i), None)
        entry.pages.pop((z, i), None)
    if entry.czi:                           # (worked out by czi_reader)
        entry.files.update({(z, i): entry.vsi[0] for z in range(entry.nz)})
    elif "recipe" in ch.derived:
        first = _first_own(ch.derived["recipe"])
        for z in range(entry.nz):
            if entry.files.get((z, first)):
                entry.files[(z, i)] = entry.files[(z, first)]
                entry.pages[(z, i)] = MadePlane(entry, ch.derived["recipe"], z)
    else:
        entry.files.update({(z, i): f for z, f in ch.derived["frames"].items()})


def attach_channel(entry, ch):
    """`ch`, a channel made in this viewer, as the last of the image's channels."""
    _place_channel(entry, len(entry.channels), ch)
    entry.channels.append(ch)


def _derived_xml(ch, base_dir, nl):
    d, a = ch.derived, _xml_attr
    ref = lambda f: xlef_pyramids._ref(f, base_dir)         # noqa: E731
    tag, more = "DerivedChannel", ""
    if "recipe" in d:
        tag, more = "ComputedChannel", f' Id="{a(d["id"])}" Recipe="{a(json.dumps(d["recipe"]))}"'
    lines = [f'          <{tag} Name="{a(ch.name)}" LUTName="{a(ch.lut)}" Max="{ch.max_value}" Black="{ch.black}" '
             f'White="{ch.white}" Base="{a(d["base"])}" Adjust="{a(d["adjust"])}" Amount="{d["amount"]:g}" '
             f'Background="{d["background"]:g}" ByHand="{int(d["by_hand"])}" ShiftX="{d["shift"][0]:g}" ShiftY="{d["shift"][1]:g}" Date="{a(d["date"])}"{more}>']
    lines += [f'            <DerivedFrame Z="{z}" File="{ref(f)}" />' for z, f in sorted(d["frames"].items())]
    lines += [f'            <DerivedLevel Level="{k}" Z="{z}" File="{ref(f)}" />' for k, fs in sorted(d["levels"].items())
              for z, f in sorted(fs.items())]
    return nl.join(lines + [f"          </{tag}>"]) + nl


def _edit_derived(path, change, there=None):
    """Change the list of <DerivedChannel> and <ComputedChannel> elements (their texts) in an image's .xlif: change(texts, newline) gives the new list. there: how
    many the file should have (ValueError if not: it was changed meanwhile). Nothing else in the file changes. Checked to read back; backed up (see _write_text)."""
    text, bom = _read_text(path)
    nl = "\r\n" if "\r\n" in text else "\n"
    find = lambda t: re.search(rf'(<Attachment\b[^>]*?\bName="{VIEWER_ATTACHMENT}"[^>]*?)\s*(?:/>|>(.*?)[ \t]*</Attachment>)', t, re.S)  # noqa: E731
    m = find(text)
    if m is None:                       # (this viewer has written nothing in the file yet)
        close = re.search(r"([ \t]*)</Image>", text)
        if close is None:
            raise ValueError("no <Image> element in the file")
        text = (text[:close.start()] + f'{close.group(1)}  <Attachment Name="{VIEWER_ATTACHMENT}" Application="{VIEWER_ATTACHMENT}" '
                f'Version="1.0" />{nl}' + text[close.start():])
        m = find(text)
    old = [d.group(0) for d in DERIVED.finditer(m.group(2) or "")]
    if there is not None and len(old) != there:
        raise ValueError(f"the file has {len(old)} channels made in this viewer, not {there}")
    new = change(old, nl)
    body = f">{nl}{''.join(new)}        </Attachment>" if new else " />"
    new_text = text[:m.start()] + m.group(1) + body + text[m.end():]
    mine = [at for at in ET.fromstring(new_text.encode("utf-8")).iter("Attachment") if at.get("Name") == VIEWER_ATTACHMENT]
    if len(mine) != 1 or len(derived_channels(mine[0], os.path.dirname(path))) != len(new):
        raise ValueError("the channel did not read back as written")
    return _write_text(path, new_text, bom)


def add_derived_channel(path, ch):
    """List `ch`, a channel made in this viewer, in the image's .xlif (its files are there already)."""
    return _edit_derived(path, lambda old, nl: old + [_derived_xml(ch, os.path.dirname(path), nl)])


def replace_derived_channel(path, k, ch, there=None):
    """List `ch` in place of the k-th channel made in this viewer (from 0) in the image's .xlif."""
    return _edit_derived(path, lambda old, nl: old[:k] + [_derived_xml(ch, os.path.dirname(path), nl)] + old[k + 1:], there)


def remove_derived_channel(path, k, there=None):
    """Take the k-th channel made in this viewer (from 0) off the image's .xlif."""
    return _edit_derived(path, lambda old, nl: old[:k] + old[k + 1:], there)


def write_derived_channels(path, channels):
    """The names, colour maps and contrast of the image's channels made in this viewer, into its .xlif."""
    return _edit_derived(path, lambda old, nl: [_derived_xml(ch, os.path.dirname(path), nl) for ch in channels], len(channels))


def write_flip(path, flipped, rotated=0):
    """Write "Flip this section" and its turn (Rotate +90°: `rotated` quarter turns clockwise) into an image's .xlif, in this viewer's
    own attachment (LAS X has no flip of its own; it keeps an attachment it doesn't know when it saves the file again):
    <Attachment Name="JhouXlefViewer" Application="JhouXlefViewer" Version="1.0" FlipX="1" Rotate="90" Rotate180="0" />  (Rotate180,
    for earlier versions, which read only that: "1" when turned 180°). Added before </Image> if the file has none. Checked to read
    back; backed up (see _write_text)."""
    q = int(rotated) % 4
    return _write_viewer_attachment(path, {"FlipX": "1" if flipped else "0", "Rotate": str(q * 90), "Rotate180": "1" if q == 2 else "0"})


def write_slide(path, slide, project=None):
    """Write which overview (its id, or None: none) an image dragged into another experiment is on, into its .xlif, in this viewer's own
    attachment (see write_flip): Slide="4b33168e-...". An overview's own id likewise, so that it is known to be another slide's than the one
    the sections there are on; and `project`, the one it was scanned in, which LAS X writes in the sections' files only."""
    return _write_viewer_attachment(path, {"Slide": slide or NO_SLIDE, **({"SlideProject": project} if project else {})})


def _write_viewer_attachment(path, values, text=None, bom=None):
    """Set these attributes of this viewer's own <Attachment> in an image's .xlif (made, before </Image>, if there is none), the
    others it has left as they are; `text` (and bom): the file's text with other changes made already (default: as it is on disk).
    Checked to read back; backed up (see _write_text)."""
    if text is None:
        text, bom = _read_text(path)
    m = re.search(rf'<Attachment\b[^>]*\bName="{VIEWER_ATTACHMENT}"[^>]*>', text)
    if m:
        tag = m.group(0)
        for attr, value in values.items():
            value = _xml_attr(value)                # (e.g. ChannelNames: JSON, with quotes)
            tag, n = re.subn(rf'\b{attr}="[^"]*"', lambda _: f'{attr}="{value}"', tag)     # (a function: a \ in it is kept)
            if n == 0:
                tag = tag[:-1].rstrip("/").rstrip() + f' {attr}="{value}"' + (" />" if tag.endswith("/>") else ">")
        new_text = text[:m.start()] + tag + text[m.end():]
    else:
        close = re.search(r"([ \t]*)</Image>", text)
        if close is None:
            raise ValueError("no <Image> element in the file")
        nl = "\r\n" if "\r\n" in text else "\n"
        new_text = (text[:close.start()] + close.group(1) + "  " + f'<Attachment Name="{VIEWER_ATTACHMENT}" Application='
                    f'"{VIEWER_ATTACHMENT}" Version="1.0"' + "".join(f' {a}="{_xml_attr(v)}"' for a, v in values.items()) + ' />' + nl
                    + text[close.start():])
    back = [{a: at.get(a) for a in values} for at in ET.fromstring(new_text.encode("utf-8")).iter("Attachment")
            if at.get("Name") == VIEWER_ATTACHMENT]
    if back != [values]:
        raise ValueError("it did not read back as written")
    return _write_text(path, new_text, bom)


def write_element_name(path, new_name):
    """Rename an image or folder the way LAS X shows it: only the Name in its own .xlif/.xlcf changes; file names stay."""
    text, bom = _read_text(path)
    return _write_text(path, with_element_name(text, new_name), bom)


def _leica_ref(target, base_dir):
    """A reference to `target` from a file in base_dir, written as LAS X writes them: relative, lower case, backslashes, URL-encoded
    (".%5Cmetadata%5Csection%2017.xlif")."""
    rel = os.path.relpath(target, base_dir).replace("/", "\\")
    if not rel.startswith(".."):
        rel = ".\\" + rel
    return quote(rel.lower(), safe="")


def _retarget(text, base_dir, moved):
    """The text with every File="..." reference to a moved file (moved: normcase(old path) -> new path) pointing at its new path."""
    def fix(m):
        target = moved.get(os.path.normcase(_resolve(m.group(2), base_dir)))
        return m.group(0) if target is None else m.group(1) + _leica_ref(target, base_dir) + m.group(3)
    return re.sub(r'(\bFile=")([^"]*)(")', fix, text)


def plan_disk_rename(item, new_name):
    """Everything renaming an image or folder ON DISK involves, worked out and checked before anything is done:
    [("text", path, new text), ("move", old path, new path)] (texts first, then moves, in this order). Raises ValueError if it can't
    be done safely (a name already taken, an unexpected layout, the referring file unknown).
      image: its .xlif and the channel TIFFs named after it ("<name>--C00.tif") get the new name; its .xlif's references to the TIFFs
             and its <Element Name> are changed, and so is the reference to it in the folder (or experiment) file that lists it.
      folder: its directory and its .xlcf ("<name>/Metadata/<name>.xlcf") get the new name, its <Element Name> too, and the reference
             to it in the file that lists it. What is inside keeps its names (references inside are relative, so they stay right).
    Pyramid files keep their names: they are found through references, not names."""
    if any(c in new_name for c in BAD_NAME_CHARS) or new_name != new_name.strip() or new_name.endswith("."):
        raise ValueError(f'a file name can\'t contain {BAD_NAME_CHARS} or end in a space or a dot')
    if not item.parent_file or not os.path.isfile(item.parent_file):
        raise ValueError("the file that lists it is unknown or unreadable")

    def free(old, new):
        if os.path.normcase(old) != os.path.normcase(new) and os.path.exists(new):
            raise ValueError(f"{os.path.basename(new)} already exists")
    moves = []
    if isinstance(item, ImageEntry):
        own = _real_case(item.xlif_path)
        old = os.path.splitext(os.path.basename(own))[0]
        new_own = os.path.join(os.path.dirname(own), new_name + ".xlif")
        free(own, new_own)
        for f in item.all_files():
            f = _real_case(f)
            b = os.path.basename(f)
            if b.lower().startswith(old.lower() + "--"):
                nf = os.path.join(os.path.dirname(f), new_name + b[len(old):])
                free(f, nf)
                moves.append((f, nf))
        for extra in (cells.SUFFIX, cells.SUFFIX + ".bak"):         # (the cells marked on it go with it)
            if os.path.exists(own + extra):
                free(own + extra, new_own + extra)
                moves.append((own + extra, new_own + extra))
        text, _ = _read_text(own)
        own_text = with_element_name(_retarget(text, os.path.dirname(own), {os.path.normcase(a): b for a, b in moves}), new_name)
        moves.append((own, new_own))
        listed = {os.path.normcase(own): new_own}
    else:
        own = _real_case(item.path) if item.path else None
        meta = os.path.dirname(own or "")
        here = _real_case(os.path.dirname(meta))
        old = os.path.basename(here)
        if (not own or os.path.basename(meta).lower() != "metadata"
                or os.path.splitext(os.path.basename(own))[0].lower() != old.lower()):
            raise ValueError("its files are not laid out as LAS X does (<name>/Metadata/<name>.xlcf)")
        new_here = os.path.join(os.path.dirname(here), new_name)
        free(here, new_here)
        text, _ = _read_text(own)
        own_text = with_element_name(text, new_name)
        moves += [(own, os.path.join(meta, new_name + ".xlcf")), (here, new_here)]
        listed = {os.path.normcase(own): os.path.join(new_here, "Metadata", new_name + ".xlcf")}
    parent_text, _ = _read_text(item.parent_file)
    new_parent_text = _retarget(parent_text, os.path.dirname(item.parent_file), listed)
    if new_parent_text == parent_text:
        raise ValueError("the file that lists it doesn't refer to it")
    return [("text", own, own_text), ("text", item.parent_file, new_parent_text)] + [("move", a, b) for a, b in moves]


IN_USE_WAIT = 5.0          # seconds a rename waits for a file another reader still has open (see _move)


def _same_drive(a, b):
    return os.path.normcase(os.path.splitdrive(os.path.abspath(a))[0]) == os.path.normcase(os.path.splitdrive(os.path.abspath(b))[0])


def _move(a, b, wait=IN_USE_WAIT):
    """Move a file or folder. On the same drive (always so for a rename): a plain rename, never a copy (shutil.move would fall back to
    copying a file that can't be renamed because it is open, which for an online-only OneDrive file means downloading all of it, and
    then could not delete the original). A file still open in another reader (Windows: PermissionError) is tried again for up to
    `wait` seconds, then the error is raised. Between drives: shutil.move (a copy, then the original deleted)."""
    if not _same_drive(a, b):
        shutil.move(a, b)
        return
    end = time.monotonic() + wait
    while True:
        try:
            os.rename(a, b)
            return
        except PermissionError:
            if time.monotonic() >= end:
                raise
            time.sleep(0.2)


def _delete(path, wait=IN_USE_WAIT):
    """Delete a file, waiting for one still open in another reader, as _move does."""
    end = time.monotonic() + wait
    while True:
        try:
            os.remove(path)
            return
        except FileNotFoundError:
            return
        except PermissionError:
            if time.monotonic() >= end:
                raise
            time.sleep(0.2)


def carry_out(plan):
    """Do a plan_disk_rename() plan; if any step fails, undo the steps done (texts restored, moves reversed) and raise."""
    done = []
    try:
        for kind, a, b in plan:
            if kind == "text":
                old_bytes = open(a, "rb").read()
                _write_text(a, b, old_bytes.startswith(b"\xef\xbb\xbf"))
                done.append(("text", a, old_bytes))
            elif kind == "mkdir":
                if not os.path.isdir(a):
                    os.makedirs(a)
                    done.append(("mkdir", a, None))
            else:
                try:
                    _move(a, b)
                except PermissionError as err:
                    raise PermissionError(f"{os.path.basename(a)} is in use by another program or reader, so it could not be "
                                          f"renamed ({err.strerror or err})") from err
                done.append(("move", a, b))
    except Exception:
        for kind, a, b in reversed(done):
            try:
                if kind == "text":
                    with open(a, "wb") as f:
                        f.write(b)
                elif kind == "mkdir":
                    os.rmdir(a)
                else:
                    _move(b, a)
            except OSError:
                pass
        raise


def experiment_home(container):
    """The folder a LAS X experiment or folder keeps its things in: the .xlef's own folder, or for a folder's .xlcf (<name>/Metadata/
    <name>.xlcf) the <name> folder."""
    d = os.path.dirname(container)
    return os.path.dirname(d) if container.lower().endswith(".xlcf") and os.path.basename(d).lower() == "metadata" else d


def owned_files(xlif_path):
    """Every file an image's .xlif brings with it: itself, its channel TIFFs (or .lof), and what it refers to in turn (LAS X's reduced
    copies, _pmd_N, each an .xlif with TIFFs of its own; histograms), and the cells marked on it. Read from the references, not guessed
    from names."""
    out, todo = [], [os.path.normpath(xlif_path)]
    todo += [p for p in (todo[0] + cells.SUFFIX, todo[0] + cells.SUFFIX + ".bak") if os.path.exists(p)]
    while todo:
        path = todo.pop()
        if any(os.path.normcase(path) == os.path.normcase(p) for p in out):
            continue
        out.append(path)
        if not path.lower().endswith(".xlif"):
            continue
        text, _ = _read_text(path)
        for ref in re.findall(r'\bFile="([^"]*)"', text):
            target = _resolve(ref, os.path.dirname(path))
            if not os.path.basename(target).lower().startswith("iomanagerconfigu"):
                todo.append(target)
    return out


def _moved_text(text, old_dir, new_dir, moved):
    """An .xlif's text for its new place: every File="..." reference (read from old_dir) written relative to new_dir, pointing at the
    file's new path if it moves too (moved: normcase(old path) -> new path)."""
    def fix(m):
        old = _resolve(m.group(2), old_dir)
        return m.group(1) + _leica_ref(moved.get(os.path.normcase(old), old), new_dir) + m.group(3)
    return re.sub(r'(\bFile=")([^"]*)(")', fix, text)


def point_at(entry, new):
    """`entry`'s files are at new places (new: old path -> new path): it refers to them there."""
    entry.xlif_path = new(entry.xlif_path)
    entry.files = {k: new(f) for k, f in entry.files.items()}
    entry.pyramid = new(entry.pyramid) if entry.pyramid else None
    for ch in entry.channels:
        if ch.derived is not None:
            ch.derived["frames"] = {z: new(f) for z, f in ch.derived["frames"].items()}
            ch.derived["levels"] = {k: {z: new(f) for z, f in fs.items()} for k, fs in ch.derived["levels"].items()}


def plan_move_image(entry, src_root, dst_container, dst_root, taken=(), new_uuid=None):
    """Moving an image into another experiment (or folder), files and all, as a carry_out() plan: its .xlif goes to the destination's
    Metadata folder, the files beside it (channel TIFFs) to the destination's folder, LAS X's reduced copies (in the experiment's Pyramid
    folder) to the destination experiment's Pyramid folder; the references inside the moved .xlif files are rewritten for their new
    places. src_root/dst_root: the two experiments' folders. If a name is taken there (or in `taken`: normcased paths), the files named after
    the image get another: "Section 1-2" for "Section 1", or -3, ... new_uuid: (old, new) id to write in its .xlif files, if its own is taken
    there. Checked first: raises ValueError (nothing done) if a file is missing or lies outside its experiment. Returns (plan,
    {normcase(old path): new path})."""
    meta = os.path.dirname(entry.xlif_path)          # (an image's .xlif: <folder>/Metadata/<name>.xlif)
    src_home = os.path.dirname(meta) if os.path.basename(meta).lower() == "metadata" else meta
    dst_home = experiment_home(dst_container)
    files = owned_files(entry.xlif_path)
    moved = {}
    stem = os.path.splitext(os.path.basename(_real_case(entry.xlif_path)))[0]
    made = os.path.dirname(os.path.dirname(entry.pyramid)) if pyramid_made_here(entry) else None      # (its Pyramid folder, if this viewer made it)
    for f in files:
        f = _real_case(f)
        if not os.path.exists(f):
            raise ValueError(f"{os.path.basename(f)} is missing")
        pyramid = os.path.join(src_root, "Pyramid")
        if made and os.path.normcase(f).startswith(os.path.normcase(made + os.sep)):       # (it stays known as such: see pyramid_made_here)
            new = os.path.join(dst_root, os.path.basename(dst_root) + xlef_pyramids.SUFFIX, "Pyramid", os.path.relpath(f, made))
        elif os.path.normcase(f).startswith(os.path.normcase(pyramid + os.sep)):
            new = os.path.join(dst_root, "Pyramid", os.path.relpath(f, pyramid))
        elif os.path.normcase(f).startswith(os.path.normcase(src_home + os.sep)):
            new = os.path.join(dst_home, os.path.relpath(f, src_home))
        elif os.path.normcase(f).startswith(os.path.normcase(src_root + os.sep)):
            new = os.path.join(dst_root, os.path.relpath(f, src_root))
        else:
            raise ValueError(f"{os.path.basename(f)} lies outside its experiment's folder")
        moved[os.path.normcase(f)] = new
    in_use = lambda p: os.path.normcase(p) in taken or os.path.exists(p)        # noqa: E731
    first, k = moved, 1
    while any(in_use(p) for p in moved.values()) or in_use(moved[os.path.normcase(_real_case(entry.xlif_path))] + cells.SUFFIX):
        k += 1
        moved = {}
        for old, new in first.items():
            folder, base = os.path.split(new)
            if base.lower().startswith(stem.lower()):
                new = os.path.join(folder, f"{stem}-{k}{base[len(stem):]}")
            elif in_use(new):                       # (not named after the image)
                new = os.path.join(folder, f"{stem}-{k}--{base}")
            moved[old] = new
    plan = [("mkdir", d, None) for d in sorted({os.path.dirname(n) for n in moved.values()})]
    for f in files:
        if f.lower().endswith(".xlif"):
            new = moved[os.path.normcase(_real_case(f))]
            text, _ = _read_text(f)
            text = _moved_text(text, os.path.dirname(f), os.path.dirname(new), moved)
            if new_uuid:
                text = re.sub(re.escape(new_uuid[0]), new_uuid[1], text, flags=re.I)
            plan.append(("text", _real_case(f), text))
    plan += [("move", _real_case(f), moved[os.path.normcase(_real_case(f))]) for f in files]
    return plan, moved


def children_text(container, listed, children):
    """The container's (.xlef/.xlcf) text with the images and folders it shows set to `children`, in that order: [(path, uuid)].
    listed: the paths of those it showed when it was read. Its other references (LAS X's settings file, ...) keep their places; the
    shown ones take the places of those shown before (all together, where the first was). Checked to read back."""
    text, _ = _read_text(container)
    base = os.path.dirname(container)
    if len(re.findall(r"<Children\b", text)) != 1:
        raise ValueError("its list of contents is not laid out as expected")
    nl = "\r\n" if "\r\n" in text else "\n"
    m = re.search(r"([ \t]*)<Children\s*/>", text)
    if m:                                    # (an empty list: <Children />)
        text = text[:m.start()] + f"{m.group(1)}<Children>{nl}{m.group(1)}</Children>" + text[m.end():]
    head_indent = re.search(r"([ \t]*)<Children>", text).group(1)
    m = re.search(r"<Children>(.*?)[ \t]*</Children>", text, re.S)
    refs = re.findall(r"[ \t]*<Reference\b[^>]*/>", m.group(1))
    indent = re.match(r"[ \t]*", refs[0]).group(0) if refs else head_indent + "  "
    shown = {os.path.normcase(p) for p in listed} | {os.path.normcase(p) for p, _ in children}

    def target(ref):
        f = re.search(r'\bFile="([^"]*)"', ref)
        return os.path.normcase(_resolve(f.group(1), base)) if f else ""
    new_lines = [f'{indent}<Reference File="{_leica_ref(p, base)}" UUID="{_xml_attr(u)}" />' for p, u in children]
    out, last = [], 0                # (the shown ones fill the places of those shown before, in the new order; any more go after)
    for ref in refs:
        if target(ref) in shown:
            if new_lines:
                out.append(new_lines.pop(0))
                last = len(out)
        else:
            out.append(ref)
    out[last:last] = new_lines
    new_text = text[:m.start(1)] + nl + "".join(line + nl for line in out) + text[m.end(1):]
    kids = ET.fromstring(new_text.encode("utf-8")).find("Element/Children")
    back = [os.path.normcase(_resolve(r.get("File", ""), base)) for r in (kids if kids is not None else [])]
    if [b for b in back if b in shown] != [os.path.normcase(p) for p, _ in children]:
        raise ValueError("its new list of contents did not read back as written")
    return new_text


def send_to_recycle_bin(paths):
    """Move files to the Windows Recycle Bin, or the macOS Trash (they can be restored from there). Raises OSError if that fails."""
    if sys.platform == "darwin":       # (through Finder, so that Put Back works)
        import subprocess
        names = ", ".join('POSIX file "%s"' % os.path.abspath(p).replace("\\", "\\\\").replace('"', '\\"') for p in paths)
        done = subprocess.run(["osascript", "-e", f'tell application "Finder" to delete {{{names}}}'], capture_output=True, text=True)
        if done.returncode:
            raise OSError(f"Finder could not move them to the Trash ({done.stderr.strip()})")
        return
    import ctypes
    from ctypes import wintypes

    class SHFILEOPSTRUCTW(ctypes.Structure):
        _fields_ = [("hwnd", wintypes.HWND), ("wFunc", ctypes.c_uint), ("pFrom", wintypes.LPCWSTR), ("pTo", wintypes.LPCWSTR),
                    ("fFlags", ctypes.c_ushort), ("fAnyOperationsAborted", wintypes.BOOL), ("hNameMappings", ctypes.c_void_p),
                    ("lpszProgressTitle", wintypes.LPCWSTR)]
    FO_DELETE, FOF_SILENT, FOF_NOCONFIRMATION, FOF_ALLOWUNDO, FOF_NOERRORUI = 3, 0x4, 0x10, 0x40, 0x400
    op = SHFILEOPSTRUCTW(None, FO_DELETE, "\0".join(os.path.abspath(p) for p in paths) + "\0\0", None,
                         FOF_SILENT | FOF_NOCONFIRMATION | FOF_ALLOWUNDO | FOF_NOERRORUI, False, None, None)
    err = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
    if err or op.fAnyOperationsAborted:
        raise OSError(f"Windows could not move them to the Recycle Bin (error {err:#x})")


def has_recycle_bin(path):
    """Does the drive of `path` have a Recycle Bin? Local drives do; network drives don't (Windows would delete outright there).
    macOS: a local disk has a Trash; a network volume (mounted under /Volumes by smbfs, afpfs or nfs) has none."""
    if sys.platform == "darwin":       # (the type of the volume holding it: the mount point that is the longest start of its path)
        import subprocess
        try:
            mounts = subprocess.run(["mount"], capture_output=True, text=True).stdout
        except OSError:
            return False
        where, best, kind = os.path.abspath(path), "", ""
        for line in mounts.splitlines():          # "<device> on <mount point> (<type>, <options>)"
            m = re.match(r".* on (.+) \(([^,)]+)", line)
            if m and (where == m[1] or where.startswith(m[1].rstrip("/") + "/")) and len(m[1]) > len(best):
                best, kind = m[1], m[2].strip()
        return kind not in ("smbfs", "afpfs", "nfs", "webdav")
    import ctypes
    drive = os.path.splitdrive(os.path.abspath(path))[0] + "\\"
    return ctypes.windll.kernel32.GetDriveTypeW(drive) in (2, 3)        # (DRIVE_REMOVABLE, DRIVE_FIXED)


def argb_of(hex_color):
    """'#rrggbb' -> LAS X's color number (opaque ARGB as a signed 32-bit integer, e.g. red = -65536)."""
    v = 0xFF000000 | int(hex_color.lstrip("#"), 16)
    return v - (1 << 32) if v >= 1 << 31 else v


def _num(v):
    """A number as LAS X writes them (e.g. 0.00090446, 1.121371E-06)."""
    return f"{float(v):.7G}"


def _xml_attr(value):
    return (str(value).replace("&", "&amp;").replace('"', "&quot;").replace("<", "&lt;").replace(">", "&gt;")
            .replace("\r", "&#xD;").replace("\n", "&#xA;"))


def _filetime(hex_value):
    """A LAS X time stamp (Windows FILETIME, hexadecimal: 100 ns steps since 1601) as a local datetime."""
    import datetime
    t = datetime.datetime(1601, 1, 1, tzinfo=datetime.timezone.utc) + datetime.timedelta(microseconds=int(hex_value, 16) // 10)
    return t.astimezone()


def _clock(t):
    """'1:49:40.365 PM' (LAS X's way)."""
    return f"{t.hour % 12 or 12}:{t:%M:%S}.{t.microsecond // 1000:03d} {'AM' if t.hour < 12 else 'PM'}"


def _dec(v, digits=1):
    return f"{float(v):.{digits}f}"


def _made_properties(entry):
    """The channels made in this viewer, for image_properties: [(title, [lines])]."""
    return [(f"Channel added in this viewer: {ch.name}", [f"{d['base']} minus {100 * d['amount']:g}% of {d['adjust']}"
                                                          + (f" above its background ({d['background']:g})" if d["background"] else "")
                                                          + (f", shifted by {d['shift'][0]:g}, {d['shift'][1]:g} px (x, y)" if any(d["shift"]) else "")
                                                          + (f" at the center of each of the camera's tiles, {channel_subtract.scaling(*channel_subtract.grow_of(ch))}"
                                                             if any(channel_subtract.grow_of(ch)) else ""),
                                                          f"Made {d['date']}"])
            for ch, d in ((c, c.derived) for c in entry.channels) if d is not None]


def image_properties(entry, experiment_path):
    """What LAS X's Properties window shows for an image, read from its .xlif: {"header": [(label, value)], "sections": [(title,
    [lines])], "stamps": [(frame, relative s, clock, date)]}. Parts LAS X stores only as codes this viewer can't name are left out."""
    if entry.side_source:           # (an Olympus .vsi: what slideio gives, no LAS X metadata; or a TIFF)
        header = [("Image", entry.name), ("File Location", entry.side_source[0]),
                  ("Dimensions", f"{entry.width} x {entry.height} px" + (f", {entry.nz} z planes" if entry.nz > 1 else ""))]
        if entry.pixel_um:
            header.append(("Pixel size", f"{entry.pixel_um:.4f} µm"))
        if entry.full_bytes:
            header.append(("Size", f"{entry.full_bytes / 1e6:,.1f} MB"))
        lines = [f"{c.name}: shown {c.black} to {c.white} (of 0 to {c.max_value})" for c in entry.channels]
        sections = [("Channels (display limits from cellSens)" if entry.whole_blocks else "Channels", lines)]
        if entry.tiff and entry.annotations:
            named = [a.label for a in entry.annotations if a.label]
            sections.append(("Annotations", [f"{len(entry.annotations)} (ImageJ ROIs, or drawn here)"] + named[:40]))
        sections += _made_properties(entry)
        return {"header": header, "sections": sections, "stamps": []}
    root = ET.parse(entry.xlif_path).getroot()
    el = root.find("Element")
    n = len(entry.own_channels)
    header = [("Image", entry.name), ("File Location", experiment_path or entry.xlif_path)]
    mem = el.find("Memory")
    if mem is not None and mem.get("Size"):
        header.append(("Size", f"{int(mem.get('Size')) / 1e6:,.2f} MB"))
    stamps_el = el.find(".//TimeStampList")
    times = [_filetime(h) for h in (stamps_el.text or "").split()] if stamps_el is not None else []
    if times:
        header += [("Start Time", f"{times[0].month}/{times[0].day}/{times[0].year} {_clock(times[0])}"),
                   ("End Time", f"{times[-1].month}/{times[-1].day}/{times[-1].year} {_clock(times[-1])}")]
        frames = max(1, len(times) // max(n, 1))
        header.append(("Total Exposures", f"{len(times)} ({n} channels, {frames} frame{'s' * (frames != 1)})"))
    sections = []
    # Sample
    pattern = el.find(".//SamplePattern")
    dyes = []                                    # (name, fluorochrome), from the dye list (Name / Fluochrome / LutName)
    for d in el.iter():
        if d.find("Fluochrome") is not None and d.find("Name") is not None and d.find("LutName") is not None:
            dyes.append((d.findtext("Name"), d.findtext("Fluochrome")))
    if pattern is not None:
        lines = [", ".join(x for x in (pattern.findtext("ProjectName"), pattern.findtext("SampleName")) if x)]
        carrier = pattern.find("CarrierInfo")
        if carrier is not None:
            try:
                count = int(carrier.findtext("MultiCarrierCount") or 1)
                w, h = float(carrier.findtext("Width")) * 1000, float(carrier.findtext("Height")) * 1000
                cw, ch = float(carrier.findtext("CoverGlassWidth")) * 1000, float(carrier.findtext("CoverGlassHeight")) * 1000
                mask = int(carrier.findtext("MultiCarrierMask") or 0)
                positions = [str(k + 1) for k in range(count) if mask >> k & 1]
                lines.append(f"{count} x Slide {w:.0f}x{h:.0f}, Coverslip {cw:.0f}mm x {ch:.0f}mm"
                             + (f", Position{'s' * (len(positions) != 1)} {', '.join(positions)}" if positions else ""))
            except (TypeError, ValueError):
                pass
        medium, index = pattern.findtext("MountingMedium"), pattern.findtext("RefractiveIndex")
        if medium:
            lines.append(f"in {medium}" + (f", n={float(index):g}" if index else ""))
        if dyes:
            lines.append("Staining: " + ", ".join(nm if nm == fl or not fl else f"{nm} | {fl}" for nm, fl in dyes))
        sections.append(("Sample", [l for l in lines if l]))
    # Objective
    cam = next((c for c in el.iter("ATLCameraSettingDefinition") if c.get("ObjectiveName")), None)
    if cam is not None:
        obj = re.sub(r"(\d+)\s*x\b", r"\1x", re.sub(r"\s+", " ", cam.get("ObjectiveName", "")).strip())
        na, immersion = cam.get("NumericalAperture"), cam.get("Immersion")
        if na and "/" not in obj:               # (the name usually has the aperture and immersion already: "... 10x/0.32 DRY")
            obj += f"/{float(na):.2f}" + (f" {immersion}" if immersion else "")
        sections.append(("Objective", [obj]))
    # Fluorescence settings: one per channel, the one it was taken with (as LAS X numbers them: "Setting 2", ..., when the first was left
    # out), from LAS X's list of them (see las_x_settings).
    if entry.warning:
        header.append(("Warning", entry.warning))
    infos, _ = las_x_settings(el)
    for i, ch in enumerate(entry.own_channels):
        k = ch.setting if ch.setting is not None else i
        if k >= len(infos) or infos[k] is None:
            continue
        info = infos[k]
        nm, fl = (dyes[k] if k < len(dyes) and (ch.setting is not None or len(dyes) == n)
                  else (info.get("UserDefName") or ch.name, ch.dye or ""))
        lines = ["Dyes:", "    " + (nm if nm == fl or not fl else f"{nm} | {fl}")]
        leds = [f"    LED {info.get(f'ILLEDWavelength{j}')}: {_dec(info.get(f'ILLEDIntensity{j}', 0))}%"
                for j in range(int(info.get("ILLEDMaxWavelengths") or info.get("ILLEDMaxUsedChannels") or 0))
                if info.get(f"ILLEDActiveState{j}") == "1"]
        if leds:
            lines += ["Illumination:"] + leds
        cams = list(info.iter("IndividualCameraInfo"))
        if cams:
            lines.append(f"Exposure {float(cams[0].get('ExposureTime', 0)) * 1000:.1f}ms")
            gains = [_dec(c.get("Gain", 0)) for c in cams]
            lines.append("Gain " + (gains[0] if len(set(gains)) == 1 else " / ".join(gains)))
        sections.append((f"Fluorescence Setting {k + 1} (WF)", lines))
    sections += _made_properties(entry)
    # Image detector
    if entry.width and entry.pixel_um:
        sections.append(("Image Detector", [f"Image: {entry.width}px x {entry.height}px",
                                            f"Field of view: {entry.width * entry.pixel_um / 1000:.3f}mm x {entry.height * entry.pixel_um / 1000:.3f}mm",
                                            f"Pixelsize: {entry.pixel_um * 1000:.0f}nm"]))
    if entry.annotations:
        sections.append(("Annotations", [f"{len(entry.annotations)} (lines, shapes and text drawn in LAS X or here)"]))
    stamps = [(k + 1, f"{(t - times[0]).total_seconds():.3f}", _clock(t), f"{t.month}/{t.day}/{t.year}") for k, t in enumerate(times)]
    return {"header": header, "sections": sections, "stamps": stamps}


_LIF_BLOCKS = {}      # normcase(.lif / .lifext path) -> {block id: [where its data starts, its size, checked against its header]}


def _lif_header(path):
    """A .lif's (or .lifext's) XML, parsed, and where the header of its first data block is. Reads only the start of the file."""
    with open(path, "rb") as fh:
        head = fh.read(13)
        if len(head) < 13 or int.from_bytes(head[:4], "little") != 0x70 or head[8:9] != b"*":
            raise ValueError(f"{os.path.basename(path)} is not a LAS X .lif file")
        n = int.from_bytes(head[9:13], "little")
        xml = fh.read(n * 2)
    return ET.fromstring(xml.decode("utf-16-le")), 13 + n * 2


def _predict_blocks(path, tops, first):
    """Where each data block of a .lif / .lifext is, from its XML alone: LAS X writes one block per element of its tree (tops and
    their <Children>, in that order; folders too, with no data), each after a header naming it (0x70, its length, its size, its id).
    Checked when a block is first read (see lif_block_start)."""
    blocks, pos = {}, first

    def walk(el):
        nonlocal pos
        m = el.find("Memory")
        if m is not None and m.get("MemoryBlockID"):
            block, size = m.get("MemoryBlockID"), int(m.get("Size") or 0)
            start = pos + 22 + 2 * len(block)
            blocks[block] = [start, size, False]
            pos = start + size
        kids = el.find("Children")
        for k in (kids if kids is not None else []):
            if k.tag == "Element":
                walk(k)

    for t in tops:
        walk(t)
    _LIF_BLOCKS[os.path.normcase(path)] = blocks


def _scan_blocks(path):
    """A .lif's / .lifext's data blocks found by walking their headers, one after another (one small read each: on a network drive
    a round trip each, so only when the XML's order didn't hold, see lif_block_start)."""
    blocks = {}
    size = os.path.getsize(path)
    with open(path, "rb", buffering=0) as fh:
        fh.seek(9)
        pos = 13 + 2 * int.from_bytes(fh.read(4), "little")
        while pos + 22 <= size:
            fh.seek(pos)
            head = fh.read(22)
            if int.from_bytes(head[:4], "little") != 0x70:
                break
            n = int.from_bytes(head[18:22], "little")
            block = fh.read(2 * n).decode("utf-16-le", "replace")
            start, length = pos + 22 + 2 * n, int.from_bytes(head[9:17], "little")
            blocks[block] = [start, length, True]
            pos = start + length
    return blocks


def lif_block_start(path, block):
    """Where data block `block` starts in a .lif / .lifext: as worked out from its XML when it was opened (see _predict_blocks),
    checked against the block's header the first time (one small read); if that doesn't match, from walking the file's headers."""
    key = os.path.normcase(path)
    blocks = _LIF_BLOCKS.get(key)
    b = blocks.get(block) if blocks else None
    if b is not None and not b[2]:
        n = 22 + 2 * len(block)
        with open(path, "rb") as fh:
            fh.seek(max(0, b[0] - n))
            head = fh.read(n)
        if (len(head) == n and int.from_bytes(head[:4], "little") == 0x70 and int.from_bytes(head[9:17], "little") == b[1]
                and head[22:].decode("utf-16-le", "replace") == block):
            b[2] = True
        else:
            b = None
    if b is None:
        _LIF_BLOCKS[key] = blocks = _scan_blocks(path)
        b = blocks.get(block)
        if b is None:
            raise ValueError(f"{os.path.basename(path)} has no data block {block}")
    return b[0]


def _lifext_levels(path):
    """LAS X's pyramid of the images of a .lif, from the .lifext next to it: {image's block id: key of its first level (_pmd_0)}.
    Each level is an ImageEntry whose pixels are a block of the .lifext, put where pyramid_level finds it (_PYRAMID_LEVELS), each
    naming the next (its .pyramid). {} if there is no .lifext, or it can't be read. Reads only the start of the .lifext (its XML)."""
    try:
        root, first = _lif_header(path)
    except (OSError, ValueError, ET.ParseError):
        return {}
    groups = root.findall("ChildrenOf")              # (one per image: MemoryBlockID is the image's block in the .lif)
    _predict_blocks(path, [e for g in groups for e in g.findall("Element")], first)

    def level_in(elements):
        return next((e for e in elements if e.tag == "Element" and "_pmd_" in (e.get("Name") or "")), None)

    out, base = {}, os.path.dirname(path)
    for g in groups:
        el, prev = level_in(g), None
        while el is not None:
            image, mem = el.find("Data/Image"), el.find("Memory")
            if image is None or mem is None or not mem.get("MemoryBlockID"):
                break
            block = mem.get("MemoryBlockID")
            key = f"{path}|{block}"
            level = _image_entry(el.get("Name") or "", path, el, image, base, lif=(path, block, int(mem.get("Size") or 0)))
            _PYRAMID_LEVELS[os.path.normcase(key)] = level
            if prev is None:
                out[g.get("MemoryBlockID")] = key
            else:
                prev.pyramid = key
            prev = level
            kids = el.find("Children")
            el = level_in(kids if kids is not None else [])
    return out


def load_lif(path):
    """A .lif (LAS X's single-file format: every image of the experiment in one file) as a FolderEntry, as load_experiment gives an
    .xlef: its folders and images from the XML at the start of the file, each image's pixels a data block of the file (see
    _raw_planes, lif_block_start), and LAS X's pyramid from the .lifext next to it, if there is one (see _lifext_levels). Read only:
    nothing is ever written into it (see ImageEntry.read_only)."""
    root, first = _lif_header(path)
    tops = root.findall("Element")
    _predict_blocks(path, tops, first)
    levels = _lifext_levels(os.path.splitext(path)[0] + ".lifext")
    base = os.path.dirname(path)

    def add(el, folder):
        image, mem = el.find("Data/Image"), el.find("Memory")
        if image is not None and mem is not None and mem.get("MemoryBlockID"):
            block = mem.get("MemoryBlockID")
            entry = _image_entry(el.get("Name") or "", path, el, image, base, lif=(path, block, int(mem.get("Size") or 0)))
            entry.pyramid = levels.get(block)
            entry.ref_uuid = el.get("UniqueID") or ""
            folder.children.append(entry)
            return
        sub = FolderEntry(el.get("Name") or "")
        sub.read_only = True
        add_children(el, sub)
        if sub.children:
            folder.children.append(sub)

    def add_children(el, folder):
        kids = el.find("Children")
        for k in (kids if kids is not None else []):
            if k.tag == "Element":
                add(k, folder)

    project = FolderEntry(os.path.splitext(os.path.basename(path))[0])
    project.read_only = True
    for t in tops:              # (the experiment itself; its children are what the project lists)
        if t.find("Data/Image") is not None:
            add(t, project)
        else:
            add_children(t, project)
    return project


# (What follows is for a .vsi's scenes, and the same for a TIFF, which is one image: "the .vsi" is either. See ImageEntry.side_source.)
VSI_EDITS_SUFFIX = ".edits.json"     # a .vsi's sidecar: "Image_B3.vsi.edits.json" next to "Image_B3.vsi"


def vsi_edits_path(vsi):
    """Where the edits made in the viewer to a .vsi's sections are saved: a small file next to it (see write_vsi_edits)."""
    return vsi + VSI_EDITS_SUFFIX


def _vsi_state(entry):
    """What of a .vsi section the sidecar keeps: its name, flip, turn, each channel's name, color map and contrast, and its
    annotations (in this viewer's terms: their attributes and vertices, as in LAS X's files)."""
    return {"name": entry.name, "flipped": bool(entry.flipped), "rotated": int(entry.rotated) % 4,
            "channels": [{"name": c.name, "lut": c.lut, "black": int(c.black), "white": int(c.white)} for c in entry.channels],
            "annotations": [{"attrs": dict(a.attrs), "verts": [list(v) for v in a.verts]} for a in entry.annotations]}


def _made_state(channels):
    """What a .czi's sidecar keeps of the channels made in it by subtraction (see channel_subtract), as it was last saved or, for one just
    made, as it is."""
    keep = ("base", "adjust", "amount", "background", "by_hand", "date", "id", "recipe")
    return [{"name": c.saved_name, "lut": c.saved_lut, "black": int(c.saved_black), "white": int(c.saved_white),
             **{k: c.derived[k] for k in keep}, "shift": list(c.derived["shift"])} for c in channels if c.derived is not None]


def _made_channels(entry, made):
    """_made_state's list as Channel objects. What isn't one (it was changed by hand?) is left out."""
    out, n = [], len(entry.own_channels)
    for m in made if isinstance(made, list) else []:
        try:
            r = m["recipe"]
            if not czi_reader.good_recipe(r, n):
                raise ValueError("its recipe isn't one")
            ch = Channel(str(m["name"]), str(m["lut"]), int(r["top"]), int(m["black"]), int(m["white"]))
            ch.derived = {"base": str(m["base"]), "adjust": str(m["adjust"]), "amount": float(m["amount"]), "background": float(m["background"]),
                          "by_hand": bool(m.get("by_hand")), "shift": tuple(map(float, m["shift"])), "date": str(m.get("date", "")),
                          "id": str(m["id"]), "recipe": r, "frames": {}, "levels": {}}
            out.append(ch)
        except (KeyError, TypeError, ValueError) as e:
            print(f"Not used: a channel made in {entry.name}: {e!r}")
    return out


def _made_known(entry):
    """Tell czi_reader what the channels made in a .czi's scene are now."""
    czi_reader.set_made(*entry.vsi, [c.derived["recipe"] for c in entry.channels if c.derived is not None])


def write_made_channels(changes):
    """Write the channels made in scenes of one .czi into its sidecar, at once and nothing else: what else was edited waits for Save.
    changes: [(a scene's entry, all of the channels made in it)]. The file is written once for all of them."""
    path = changes[0][0].vsi[0]
    scenes = (read_vsi_edits(path) or {"scenes": []})["scenes"]
    for entry, channels in changes:
        index = entry.vsi[1]
        scene = next((sc for sc in scenes if isinstance(sc, dict) and sc.get("index") == index), None)
        scenes = [sc for sc in scenes if sc is not scene]
        if scene is None or scene.get("scene") != entry.vsi_scene:
            scene = {"index": index, "scene": entry.vsi_scene}
        scene.pop("made", None)
        made = _made_state(channels)
        if made:
            scene["made"] = made
        if len(scene) > 2:
            scenes.append(scene)
    _write_edits_file(path, scenes)


def _vsi_changes(entry):
    """The section's state (see _vsi_state), only what differs from the .vsi itself (vsi_original): what its sidecar keeps."""
    now, orig = _vsi_state(entry), entry.vsi_original
    out = {k: now[k] for k in ("name", "flipped", "rotated") if now[k] != orig[k]}
    chans = [{k: c[k] for k in c if c[k] != o[k]} for c, o in zip(now["channels"], orig["channels"])]
    if any(chans):
        out["channels"] = chans
    if now["annotations"] != orig["annotations"]:        # (a TIFF's may have come with some: an overlay saved in it)
        out["annotations"] = now["annotations"]
    if any(c.derived is not None for c in entry.channels):
        out["made"] = [{**m, "name": c["name"], "lut": c["lut"], "black": c["black"], "white": c["white"]}
                       for m, c in zip(_made_state(entry.channels), now["channels"][len(entry.own_channels):])]
    return out


def read_vsi_edits(vsi):
    """The sidecar of a .vsi, as written by write_vsi_edits ({"scenes": [...]}), or None if there is none. ValueError if it is there
    but can't be read."""
    path = vsi_edits_path(vsi)
    if not os.path.exists(path):
        return None
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError) as e:
        raise ValueError(f"{os.path.basename(path)} can't be read: {e}")
    if not isinstance(data, dict) or not isinstance(data.get("scenes"), list):
        raise ValueError(f"{os.path.basename(path)} is not an edits file of this viewer")
    return data


def apply_vsi_edits(entry, scene):
    """Show a .vsi section as its sidecar's entry `scene` says (see _vsi_changes), as saved."""
    if "name" in scene:
        entry.name = entry.saved_name = str(scene["name"])
    if "flipped" in scene:
        entry.flipped = entry.saved_flipped = bool(scene["flipped"])
    if "rotated" in scene:
        entry.rotated = entry.saved_rotated = int(scene["rotated"]) % 4
    for ch, c in zip(entry.channels, scene.get("channels") or []):
        if "name" in c:
            ch.name = ch.saved_name = str(c["name"])
            ch.named = True
        if "lut" in c:
            ch.lut = ch.saved_lut = str(c["lut"])
        if "black" in c or "white" in c:
            black, white = int(c.get("black", ch.black)), int(c.get("white", ch.white))
            ch.black, ch.white = ch.saved_black, ch.saved_white = max(0, black), min(ch.max_value, max(black + 1, white))
    if entry.czi and "made" in scene:
        for ch in _made_channels(entry, scene["made"]):
            attach_channel(entry, ch)
    if "annotations" not in scene:
        return
    notes = [Annotation({str(k): str(v) for k, v in a["attrs"].items()}, [tuple(map(float, v)) for v in a["verts"]])
             for a in scene.get("annotations") or [] if isinstance(a, dict) and "attrs" in a and "verts" in a]
    entry.annotations = notes


def write_vsi_edits(vsi, entries):
    """Save the edits of these sections of a .vsi (all of it that is open: see XlefViewer.save_annotations) into its sidecar, the .vsi
    itself untouched: for each, only what differs from the .vsi (see _vsi_changes), with its scene's index and name in the .vsi (a
    section whose scene isn't that one any more is left as it was). Sections the file has and these aren't are kept. Written to a
    temporary file first and checked to read back, then moved over the old one (whose copy is kept as .bak, as an .xlif's is)."""
    old = read_vsi_edits(vsi) or {"scenes": []}
    mine = {e.side_source[1]: e for e in entries}
    scenes = [sc for sc in old["scenes"] if isinstance(sc, dict) and sc.get("index") not in mine]
    for index, e in sorted(mine.items()):
        changes = _vsi_changes(e)
        if changes:
            scenes.append({"index": index, "scene": e.vsi_scene, **changes})
    return _write_edits_file(vsi, scenes)


def _write_edits_file(vsi, scenes):
    path = vsi_edits_path(vsi)
    scenes.sort(key=lambda sc: sc.get("index", 0))
    data = {"about": f"Edits made in the JhouLab XLEF viewer to {os.path.basename(vsi)}, which the viewer never changes. Each scene: its "
                     "index and name in the .vsi, and only what differs from the .vsi (names, flip, turn in quarter turns clockwise, "
                     "channels' names, color maps and contrast, annotations: LAS X's attributes, vertices in metres from the centre; made: the channels made by subtraction, whose recipe gives the "
                     "channels by their numbers in the file, from 0).",
            "version": 1, "scenes": scenes}
    text = json.dumps(data, indent=1, ensure_ascii=False)
    if json.loads(text) != data:
        raise ValueError("the edits did not read back as written")
    if not scenes and not os.path.exists(path):
        return None
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text + "\n")
        if os.path.exists(path):
            shutil.copy2(path, path + BACKUP_SUFFIX)
        safe_replace.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    return path


def load_vsi(path):
    """An Olympus cellSens / VS200 .vsi as a FolderEntry, as load_lif gives a .lif: an ImageEntry for each scanned region (scene) of
    the slide, its channels named as in cellSens and with the contrast (display limits) set there, colored by their names (see
    vsi_reader.lut_for). Read only. Its pixels are read with slideio (see vsi_reader), from the .ets files next to it.
    Or a Zeiss .czi, each scene an image, in ZEN's colors and contrast (see czi_reader); or a .jpx, each section one (see jpx_reader)."""
    reader = czi_reader if czi_reader.is_czi(path) else jpx_reader if jpx_reader.is_jpx(path) else vsi_reader
    if not reader.available():
        raise RuntimeError(reader.MISSING)
    project = FolderEntry(os.path.splitext(os.path.basename(path))[0])
    project.read_only = project.vsi = True
    for sc in vsi_reader.describe(path):
        entry = ImageEntry(sc["name"], path)
        entry.vsi, entry.read_only = (path, sc["index"]), True
        entry.width, entry.height, entry.nz, entry.pixel_um = sc["width"], sc["height"], sc["nz"], sc["pixel_um"]
        entry.vsi_dtype = sc["dtype"]
        entry.full_bytes = sc["bytes"]
        entry.vsi_pyramid = sc.get("pyramid", True)
        entry.photo = sc.get("photo", False)
        if entry.czi:
            entry.z_um = sc["z_um"]
        for k, (name, top, black, white) in enumerate(sc["channels"]):
            ch = Channel(name, (sc["luts"][k] if "luts" in sc else None) or vsi_reader.lut_for(name), top, black, white)
            entry.channels.append(ch)
        entry.files = {(z, c): path for z in range(entry.nz) for c in range(len(entry.channels))}     # (for what is asked of the
        entry.sidecar = vsi_edits_path(path)                                                            # file: online-only, ...)
        entry.vsi_efi = sc.get("efi")       # (the EFI image cellSens saved with this region, if any: see OpenImage.saved_efi_z)
        if entry.vsi_efi:
            entry.files.update({(entry.nz + 2, c): path for c in range(len(entry.channels))})
        entry.vsi_scene, entry.vsi_original = sc["name"], _vsi_state(entry)
        project.children.append(entry)
    try:                            # (edits saved before, in the sidecar: see write_vsi_edits)
        edits = read_vsi_edits(path)
    except ValueError as e:
        print(f"Not used: {e}")
        edits = None
    for scene in (edits or {}).get("scenes", []):
        e = next((x for x in project.children if isinstance(scene, dict) and x.vsi[1] == scene.get("index")
                  and x.vsi_scene == scene.get("scene")), None)
        if e is not None:
            apply_vsi_edits(e, scene)
        else:
            print(f"Not used: {os.path.basename(vsi_edits_path(path))} has edits of scene {scene.get('index')} "
                  f"({scene.get('scene')!r}), which the .vsi doesn't have")
    for e in project.children:
        if e.czi:
            _made_known(e)
    return project


def load_tiff(path):
    """A TIFF as ImageJ saves one (see imagej_tiff.describe) as a FolderEntry holding its one image: its channels (or the colors of an RGB
    picture) with ImageJ's color maps and contrast, its slices as z planes, its overlay as annotations. Read only: edits go into a
    sidecar, as a .vsi's do. ImageJ's planes are stored plain, one after another, so a part of one is read straight from the file (a
    RawPlane), however large the file."""
    info = imagej_tiff.describe(path)
    project = FolderEntry(os.path.splitext(os.path.basename(path))[0])
    project.read_only = project.tiff = True
    entry = ImageEntry(project.name, path)
    entry.tiff, entry.read_only, entry.sidecar = (path, 0), True, vsi_edits_path(path)
    entry.width, entry.height, entry.nz = info["width"], info["height"], info["nz"]
    entry.pixel_um, entry.z_um, entry.tiff_note = info["pixel_um"], info["z_um"], info["note"]
    entry.full_bytes = os.path.getsize(path)
    for ch in info["channels"]:
        entry.channels.append(Channel(ch["name"], ch["lut"], ch["max"], ch["black"], ch["white"], named=ch["named"]))
    for key, (kind, value) in info["planes"].items():
        entry.files[key] = path
        entry.pages[key] = (RawPlane(WHOLE_FILE, value, info["dtype"], (entry.height, entry.width)) if kind == "at"
                            else TiffSample(*value) if kind == "sample" else value)
    entry.annotations = roi_annotations(entry, info["rois"])
    entry.vsi_scene, entry.vsi_original = entry.name, _vsi_state(entry)
    project.children.append(entry)
    try:
        for scene in (read_vsi_edits(path) or {}).get("scenes", []):
            if isinstance(scene, dict) and scene.get("index") == 0:
                apply_vsi_edits(entry, scene)
    except ValueError as e:
        print(f"Not used: {e}")
    return project


_UNNAMED_ROI = re.compile(r"\d{3,}-\d{3,}(-\d+)*")      # ("0412-0380": the place ImageJ names an outline by when the user doesn't)


def roi_annotations(entry, shapes):
    """ImageJ's shapes (see imagej_tiff.parse_roi: in the image's pixels) as annotations of `entry`, with the names they were given."""
    k = entry.ann_um * 1e-6
    out, labelled = [], {}
    for sh in shapes:
        pts = [((x - entry.width / 2) * k, (y - entry.height / 2) * k) for x, y in sh["points"]]
        kind = sh["kind"]
        xs, ys = [p[0] for p in pts], [p[1] for p in pts]
        centre = ((min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2)
        if kind == "text":
            a = Annotation.new("text", sh["color"], pts[0], [], text=sh["text"])
        elif kind in ("rectangle", "ellipse"):
            a = Annotation.new(kind, sh["color"], centre, [])
            a.set_half_size((max(xs) - min(xs)) / 2, (max(ys) - min(ys)) / 2)
        else:
            a = Annotation.new(kind, sh["color"], centre, [(x - centre[0], y - centre[1]) for x, y in pts])
        name = sh["name"].strip()
        if name and kind != "text" and not _UNNAMED_ROI.fullmatch(name):
            area = (max(xs) - min(xs)) * (max(ys) - min(ys))
            before = labelled.get(name)
            if before is None or area > before[0]:       # (an ROI of several outlines: its name once, on the largest)
                if before is not None:
                    before[1].attrs.pop("roiLabel", None)
                a.attrs["roiLabel"] = name
                labelled[name] = (area, a)
        out.append(a)
    return out


def roi_name(entry, a):
    """What the ROI Manager calls an annotation: its name; a text's first line; else its place, as ImageJ does ("0412-0380": y, then x), the
    name it also gets in a .zip for ImageJ (see imagej_tiff.write_rois)."""
    if a.label:
        return a.label
    if a.kind == "text" and a.text.strip():
        return a.text.strip().split("\n")[0]
    pts, k = a.points(), 1e6 / entry.ann_um
    if not pts:
        return a.kind
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    return (f"{max(0, round(entry.height / 2 + (min(ys) + max(ys)) / 2 * k)):04d}-"
            f"{max(0, round(entry.width / 2 + (min(xs) + max(xs)) / 2 * k)):04d}")


def measure_label(a, start, end, k=1.0):
    """A measuring line's length: (its text, its font, the middle of its box), the box beside the line (not on it), MEASURE_GAP from it,
    on the side above it (right of an upright one); `start`, `end`: its ends on screen, or in a picture whose pixels are 1/k screen
    pixels (an export: the text is k times larger there)."""
    name, size, weight = a.font
    font = (name, int(round(size * MEASURE_FONT_SCALE)) or 1, weight)
    text = a.length_label()
    f = tkfont.Font(font=font)
    w, h = f.measure(text) * k, f.metrics("linespace") * k
    (x0, y0), (x1, y1) = start, end
    d = max(np.hypot(x1 - x0, y1 - y0), 1e-9)
    nx, ny = (y1 - y0) / d, -(x1 - x0) / d          # (across the line)
    if ny > 1e-6 or (abs(ny) <= 1e-6 and nx < 0):
        nx, ny = -nx, -ny                           # (up, or right)
    out = MEASURE_GAP * k + (abs(nx) * w + abs(ny) * h) / 2      # (from the middle of the box to its edge, across the line)
    return text, font, ((x0 + x1) / 2 + nx * out, (y0 + y1) / 2 + ny * out)


def annotation_shapes(entry, annotations):
    """Annotations of `entry` as ImageJ's shapes, in the image's pixels (the other way round from roi_annotations), for
    imagej_tiff.write_rois. A turned rectangle or ellipse becomes a polygon (ImageJ's can't be turned); a measuring line, a line."""
    k = 1e6 / entry.ann_um
    out = []
    for a in annotations:
        pts = [(entry.width / 2 + x * k, entry.height / 2 + y * k) for x, y in a.points()]
        kind = {"measure": "line", "other": "polyline"}.get(a.kind, a.kind)
        if not pts or (kind != "text" and len(pts) < 2):
            continue
        if kind in ("rectangle", "ellipse"):
            if abs(a.rotation / 90 - round(a.rotation / 90)) < 1e-9:
                pts = [(min(x for x, _ in pts), min(y for _, y in pts)), (max(x for x, _ in pts), max(y for _, y in pts))]
                if kind == "ellipse":                # (from its axes: its corner points needn't be at its furthest)
                    (ha, hb), (cx, cy) = a.half_size(), a.center
                    ha, hb = (hb, ha) if round(a.rotation / 90) % 2 else (ha, hb)
                    cx, cy = entry.width / 2 + cx * k, entry.height / 2 + cy * k
                    pts = [(cx - ha * k, cy - hb * k), (cx + ha * k, cy + hb * k)]
            else:
                kind, pts = "polygon", pts[:-1] if kind == "ellipse" else pts
        out.append({"kind": kind, "points": pts, "name": a.label, "color": a.color, "text": a.text if kind == "text" else "",
                    "size": abs(a.font[1])})
    return out


def without_repeats(entry, annotations):
    """Those of `annotations` that `entry` doesn't have yet: the same kind, name and words, every corner within 0.02 pixel (ImageJ's files
    keep fewer digits than this viewer)."""
    have = {}
    key = lambda sh: (sh["kind"], sh["name"], sh["text"], len(sh["points"]))
    for sh in annotation_shapes(entry, entry.annotations):
        have.setdefault(key(sh), []).append(np.array(sh["points"]))
    out = []
    for a in annotations:
        sh = next(iter(annotation_shapes(entry, [a])), None)
        if sh is None or not any(np.abs(p - sh["points"]).max() < 0.02 for p in have.get(key(sh), [])):
            out.append(a)
    return out


def load_experiment(path):
    """The .xlef (or .lif, see load_lif; an Olympus .vsi, a Zeiss .czi or a .jpx, see load_vsi; or a TIFF, see load_tiff) as a FolderEntry (its images and
    sub-folders)."""
    if imagej_tiff.is_tiff(path):
        return load_tiff(path)
    if path.lower().endswith(".lif"):
        return load_lif(path)
    if path.lower().endswith((".vsi", ".czi", ".jpx")):
        return load_vsi(path)
    entry = load_entry(path)
    if isinstance(entry, FolderEntry):
        entry.name = entry.saved_name = os.path.splitext(os.path.basename(path))[0]     # (the project: not renamed in the viewer)
        return entry
    folder = FolderEntry(os.path.splitext(os.path.basename(path))[0])
    if entry is not None:
        folder.children.append(entry)
    return folder


# ---------------------------------------------------------------------------------------------------------------------- pixels

_SAME = object()      # (a default for _start_prefetch: the pyramid level of the sharp view on show)


class StaleRead(Exception):
    """A read that was asked for, and is no longer wanted (the user has moved on to another plane) by the time its turn comes."""


_DECODE_LOCK = threading.Lock()     # a compressed plane is decoded in full (hundreds of MB, using every core): one at a time


class OpenImage:
    """The selected image's TIFFs, memory-mapped (or read in full when a TIFF can't be mapped, e.g. compressed)."""

    def __init__(self, entry):
        self.entry = entry
        self.planes = {}         # (z, c) -> 2-D array
        self.decoded = set()     # the keys of `planes` that were decoded in full (hundreds of MB each), not memory-mapped
        self.overviews = {}      # (z, c) -> downsampled array, in the image's own pixel values, every ov_step-th pixel
        self.stashed = {}        # step -> overviews at that step, while another step is the one on show (see use_step)
        self.compressed = {}     # (z, c) -> whether its plane is in a compressed TIFF (see is_compressed)
        self.step_lock = threading.Lock()
        self.layouts = {}        # (z, c) -> where its file keeps the pixels, or None (see raw_layout)
        self.ov_step = max(1, int(np.ceil(max(entry.width, entry.height) / OVERVIEW_MAX)))
        if entry.vsi:                           # (a power of 2: read from the .vsi's pyramid in place, see vsi_reader's note)
            self.ov_step = vsi_reader.pow2_above(self.ov_step)
        self.pyramid = self.usable_level(OVERVIEW_MAX)
        if self.pyramid is not None:
            self.ov_step = self.pyramid[1]
        # A z-stack's planes made of all its planes, each kept as one more "plane" after the last: its max projection (the brightest
        # value of each pixel), and its extended focus (each pixel from the plane where it is sharpest: see focus_stack); and a .vsi
        # region's extended focus as cellSens saved it (read from its own file: see vsi_reader's EFI).
        self.max_z = entry.nz if entry.nz > 1 else None
        self.efi_z = entry.nz + 1 if entry.nz > 1 else None
        self.saved_efi_z = entry.nz + 2 if getattr(entry, "vsi_efi", None) else None

    def combined(self, z):
        """Plane z is made of all the real planes (the max projection, or the computed extended focus)."""
        return z is not None and z in (self.max_z, self.efi_z)

    def layers(self, z):
        """The real planes that plane z is made of: all of them for the max projection and extended focus (see max_z), else z itself."""
        return range(self.entry.nz) if self.combined(z) else (z,)

    def combine(self, z, arrays):
        """The planes' arrays (of the same part, at the same step) made into combined plane z: their max, or their extended focus."""
        if z == self.efi_z:
            return focus_stack.focus_stack(arrays)
        out = np.array(arrays[0])
        for a in arrays[1:]:
            np.maximum(out, a, out=out)
        return out

    def _vsi_z(self, z):
        """The z that vsi_reader reads plane z as: its EFI for the saved extended focus."""
        return vsi_reader.EFI if z is not None and z == self.saved_efi_z else z

    def _combined_reader(self, z, readers):
        """One row reader for combined plane z from a reader per real plane."""
        if len(readers) == 1:
            return readers[0]
        if z == self.efi_z:
            return focus_stack.BlockFocusReader(readers, self.entry.width, self.entry.height)
        return _MaxRowReader(readers)

    def files_of(self, z, c):
        """The image's files that plane (z, c) is read from, those that are named."""
        return [f for k in self.layers(z) for f in self.entry.plane_files(k, c)]

    def file_of(self, z, c):
        """A file of plane (z, c) (the first plane's, for the max projection), or None: for what is asked of the drive (its speed, ...)."""
        return self.entry.files.get((self.layers(z)[0], c))

    def is_compressed(self, z, c):
        """Plane (z, c) is in a compressed TIFF: reading any of it decodes the whole plane (seconds). Asked once, from the file's header."""
        if self.entry.vsi:
            return False                    # (tiles, read a block at a time: nothing is decoded whole, see vsi_reader.BlockReader)
        if self.combined(z):
            return any(self.is_compressed(k, c) for k in self.layers(z))
        key = (z, c)
        page = self.entry.pages.get(key)
        if isinstance(page, MadePlane):
            return any(self.is_compressed(z, k) for k in page.parts())
        if key not in self.compressed:
            path = self.entry.files.get(key)
            self.compressed[key] = bool(path) and not isinstance(self.entry.pages.get(key), (int, RawPlane)) and tiff_compression(path) not in (None, "none")
        return self.compressed[key]

    def overview_step(self):
        """The step of the overviews that overview() reads: the pyramid's, else ov_step."""
        return self.pyramid[1] if self.pyramid is not None else self.ov_step

    def use_step(self, step):
        """Show overviews at `step` (a coarser one first, from a small pyramid level; later the pyramid's own): the ones kept at the step
        being left wait, and the ones kept for the new step come back. Overviews at different steps are never in `overviews` together:
        the picture takes its pixels as every ov_step-th, so an array of another step shows the wrong part of the image."""
        with self.step_lock:
            if step != self.ov_step:
                self.stashed[self.ov_step] = self.overviews
                self.overviews = self.stashed.pop(step, {})
                self.ov_step = step

    def _keep_overview(self, z, c, small, step):
        """Keep an overview made at `step` for plane z, channel c: with the ones on show if that is their step, else for when it is."""
        with self.step_lock:
            target = self.overviews if step == self.ov_step else self.stashed.setdefault(step, {})
            target.setdefault((z, c), small)

    def quick_level(self, size):
        """(level, step) of a smaller pyramid level, at least `size` across (the fit view's size on screen), to show first while the
        overview's own level is read; None if there is no smaller one."""
        quick = self.usable_level(size) if self.pyramid is not None else None
        return quick if quick is not None and quick[1] > self.pyramid[1] else None

    def usable_level(self, size):
        """(level, step) when a view can come from LAS X's pyramid: the smallest level at least `size` across, stored on this computer,
        8-bit, exactly 1/step of the image's size, with the image's layers (a z-stack's pyramid has a file per layer). None otherwise
        (no pyramid, a level file that needs asking, ...)."""
        e = self.entry
        if not e.pyramid:
            return None
        try:
            level = pyramid_level(e, size)
            if level is None or not level.width or level.nz != e.nz:
                return None
            step = round(e.width / level.width)
            if step < 2 or step & (step - 1) or e.width // step != level.width or e.height // step != level.height:
                return None
            files = [level.files.get((0, c)) for c in range(len(e.channels))]
            if not all(files) or needs_asking_all(level.files.values()):
                return None
            return level, step
        except (OSError, ET.ParseError):
            return None

    def usable_at_most(self, size):
        """As usable_level(size), but when that level can't be used (e.g. it is online-only and too large to download without asking),
        the next coarser one that can: (level, step), or None if none can."""
        for _ in range(16):
            found = self.usable_level(size)
            if found is not None or size < 1:
                return found
            size /= 2
        return None

    def plane(self, z, c, stale=None, keep=True):
        """Plane (z, c), whole. One that can't be memory-mapped (compressed) is decoded here, one at a time (_DECODE_LOCK; a zoom starts
        a read at each wheel click, and decoding the same plane in all of them at once made each crawl and filled the memory), and only
        the current layer's are kept (none, with keep=False: for a layer being read ahead, see XlefViewer._start_prefetch). stale(), if
        given, says the read is no longer wanted, asked when its turn comes (see StaleRead)."""
        key = (z, c)
        a = self.planes.get(key)
        if a is not None:
            return a
        if self.entry.vsi:
            return None                     # (never whole: read in blocks, see row_reader)
        if self.combined(z):
            return self._combined_plane(z, c, stale, keep)
        path = self.entry.files.get(key)
        if path is None:
            return None
        page = self.entry.pages.get(key)
        if isinstance(page, MadePlane):     # (from the planes it is made of, which are likely to be in memory)
            a = page.combine(lambda k: self.plane(z, k, stale, keep), 1)
            if keep:
                for k in [k for k in self.decoded if k[0] != z]:
                    self.decoded.discard(k)
                    self.planes.pop(k, None)
                self.decoded.add(key)
                self.planes[key] = a
            return a

        def one_plane(a):
            while a.ndim > 2:        # a z stack in one file: pick the plane; extra sample axes: take the first
                a = a[z if a.shape[0] == self.entry.nz else 0]
            return a
        try:
            a = one_plane(memmap_plane(path, page))
            self.planes[key] = a
            return a
        except (ValueError, OSError):
            pass
        with _DECODE_LOCK:
            a = self.planes.get(key)          # (decoded by another read while this one waited)
            if a is None:
                if stale is not None and stale():
                    raise StaleRead()
                a = one_plane(read_whole(path, page))
                if not keep:
                    return a
                for k in [k for k in self.decoded if k[0] != z]:      # (a z stack scrolled through would fill the memory)
                    self.decoded.discard(k)
                    self.planes.pop(k, None)
                self.decoded.add(key)
                self.planes[key] = a
        return a

    def _combined_plane(self, z, c, stale, keep):
        """Channel c of combined plane z (max projection or extended focus), whole: the max read one plane at a time (none of them kept);
        the extended focus from all of them; kept as the current layer's decoded plane is (see plane)."""
        out, got = None, []
        for k in self.layers(z):
            a = self.planes.get((k, c))
            if a is None:
                a = self.plane(k, c, stale=stale, keep=False)
            if a is None:
                return None
            if z == self.max_z:
                out = np.array(a) if out is None else np.maximum(out, a, out=out)
            else:
                got.append(a)
        if z == self.efi_z:
            out = focus_stack.focus_stack(got)
        if keep and out is not None:
            for k in [k for k in self.decoded if k[0] != z]:
                self.decoded.discard(k)
                self.planes.pop(k, None)
            self.decoded.add((z, c))
            self.planes[(z, c)] = out
        return out

    def overview(self, z, c, progress=None, stale=None):
        """Channel c's overview for plane z (read once). progress(fraction), if given, is called as it is read from the image itself.
        stale(), if given, says whether the read is no longer wanted: asked when a compressed plane's turn to be decoded comes (see
        StaleRead)."""
        key = (z, c)
        step = self.overview_step()
        have = self.overviews if step == self.ov_step else self.stashed.get(step, {})
        if key in have:
            return have[key]
        if self.combined(z):                # (made from the planes' overviews, each kept: the z slider then moves to any of them at once)
            zs = self.layers(z)
            smalls = []
            for i, k in enumerate(zs):
                a = self.overview(k, c, None if progress is None else (lambda f, i=i: progress((i + f) / len(zs))), stale)
                if a is None:
                    return None
                smalls.append(a)
            small = self.combine(z, smalls)
            self._keep_overview(z, c, small, step)
            return small
        if self.entry.vsi:                  # (from the .vsi's own pyramid: see vsi_reader)
            e = self.entry
            small = vsi_reader.overview(*e.vsi, c, self._vsi_z(z), e.width, e.height, step)
            if progress is not None:
                progress(1.0)
            self._keep_overview(z, c, small, step)
            return small
        page = self.entry.pages.get(key)
        if isinstance(page, MadePlane):     # (from the overviews of the channels it is made of, each kept)
            parts, smalls = page.parts(), {}
            for i, k in enumerate(parts):
                smalls[k] = self.overview(z, k, None if progress is None else (lambda f, i=i: progress((i + f) / len(parts))), stale)
                if smalls[k] is None:
                    return None
            small = page.combine(smalls.__getitem__, step)
            self._keep_overview(z, c, small, step)
            return small
        small = self._from_pyramid(c, z=z) if self.pyramid is not None else None
        if small is None:
            small = read_plain_rows(self.entry.files.get(key), step, progress=progress,      # (several rows at once)
                                    page=self.entry.pages.get(key))
        if small is None:
            p = self._plane_for_overview(z, c, stale)
            if p is None:
                return None
            s = step
            small = np.empty((-(-p.shape[0] // s), -(-p.shape[1] // s)), p.dtype)
            for i in range(0, small.shape[0], 64):          # (in chunks of rows, so that the progress can be shown)
                small[i:i + 64] = p[i * s:(i + 64) * s:s, ::s]
                if progress is not None:
                    progress(min(1.0, (i + 64) / small.shape[0]))
        self._keep_overview(z, c, small, step)
        return small

    def remember_overview(self, z, c, p):
        """Plane (z, c)'s overview, from the plane p as it was just read for something else (so that moving to this layer later needs
        no second read of it); not if there is one already, or the overviews come from a pyramid."""
        if (z, c) not in self.overviews and self.pyramid is None:
            self._keep_overview(z, c, np.ascontiguousarray(p[::self.ov_step, ::self.ov_step]), self.ov_step)

    def _plane_for_overview(self, z, c, stale):
        """Plane (z, c) to take an overview from. A TIFF that can be memory-mapped is kept (the map costs nothing until it is read). A compressed
        one is decoded in full, one plane at a time (_DECODE_LOCK), and NOT kept: it is about half a gigabyte, and a z stack scrolled through
        would fill the memory with them (and, decoded all at once by the many reads that moving the slider starts, would make every one of
        them crawl)."""
        key = (z, c)
        if key in self.planes:
            return self.planes[key]
        path = self.entry.files.get(key)
        if path is None:
            return None
        page = self.entry.pages.get(key)
        try:
            a = memmap_plane(path, page)
            keep = True
        except (ValueError, OSError):
            with _DECODE_LOCK:
                if stale is not None and stale():
                    raise StaleRead()
                a = read_whole(path, page)
            keep = False
        while a.ndim > 2:        # a z stack in one file: pick the plane; extra sample axes: take the first
            a = a[z if a.shape[0] == self.entry.nz else 0]
        if keep:
            self.planes[key] = a
        return a

    def _from_pyramid(self, c, level_step=None, z=0):
        """Channel c of layer z from a pyramid level (default: the overview's; a file of a few MB), converted back to the image's own
        values with LAS X's fixed gamma (see PYRAMID_GAMMA): the image's own files are not touched. None if the level can't be used (the
        overview is then read from the image itself)."""
        level, s = level_step or self.pyramid
        if self.combined(z):
            got = []
            for k in self.layers(z):
                a = self._from_pyramid(c, level_step, k)
                if a is None:
                    return None
                got.append(a)
            return self.combine(z, got)
        try:
            small = read_whole(level.files[(z, c)], level.pages.get((z, c)))
        except (OSError, ValueError, KeyError):
            return None
        while small.ndim > 2:
            small = small[0]
        if small.dtype != np.uint8 and not isinstance(level.pages.get((z, c)), MadePlane):
            return None
        return pyramid_to_original(small, self.entry.channels[c].max_value, self.entry)

    def has_all(self, z):
        """All channels' overviews for plane z are in (at whatever step)."""
        return all((z, c) in self.overviews for c in range(len(self.entry.channels)))

    def complete(self, z):
        """All channels' overviews for plane z are in, at the overview's own (sharp) step."""
        return (all((z, c) in self.overviews for c in range(len(self.entry.channels)))
                and (self.pyramid is None or self.ov_step == self.pyramid[1]))

    def nbytes(self):
        return sum(a.nbytes for a in self.overviews.values()) + sum(a.nbytes for d in self.stashed.values() for a in d.values())

    def raw_layout(self, z, c):
        """(offset, dtype) of channel c's plane z when it can be read row by row from its file (see raw_layout), else None; asked once.
        The max projection: the first plane's, if every plane can be read so."""
        if self.entry.vsi:
            return ("vsi", None)            # (read row by row too: see row_reader)
        if self.combined(z):
            got = [self.raw_layout(k, c) for k in self.layers(z)]
            return got[0] if all(g is not None for g in got) else None
        key = (z, c)
        if key not in self.layouts:
            self.layouts[key] = raw_layout(self.entry.files.get(key), self.entry.pages.get(key), (self.entry.height, self.entry.width))
        return self.layouts[key]

    def level_layout(self, level, z, c):
        """(offset, dtype) of a pyramid level's channel c, layer z, read row by row (see raw_layout), else None; asked once."""
        if self.combined(z):
            got = [self.level_layout(level, k, c) for k in self.layers(z)]
            return got[0] if all(g is not None for g in got) else None
        key = (id(level), z, c)
        if key not in self.layouts:
            self.layouts[key] = raw_layout(level.files.get((z, c)), level.pages.get((z, c)), (level.height, level.width))
        return self.layouts[key]

    def row_reader(self, z, c):
        """A reader of rows of plane (z, c) from the image's own files (see _RowReader; the max projection: a _MaxRowReader over all the
        planes), or None if it can't be read row by row."""
        e = self.entry
        if e.vsi:
            readers = [vsi_reader.BlockReader(*e.vsi, c, self._vsi_z(k), e.width, e.height, e.vsi_dtype) for k in self.layers(z)]
            return self._combined_reader(z, readers)
        if self.raw_layout(z, c) is None:
            return None
        readers = [e.pages[(k, c)].reader() if isinstance(e.pages.get((k, c)), MadePlane) else
                   _RowReader(e.files[(k, c)], *self.raw_layout(k, c)[:2], e.width, self.raw_layout(k, c)[2]) for k in self.layers(z)]
        return self._combined_reader(z, readers)

    def level_reader(self, level, z, c, step):
        """As row_reader, from a pyramid level (see _LevelRowReader)."""
        if self.level_layout(level, z, c) is None or not all(level.files.get((k, c)) for k in self.layers(z)):
            return None
        readers = [level.pages[(k, c)].reader(step) if isinstance(level.pages.get((k, c)), MadePlane) else
                   _LevelRowReader(level.files[(k, c)], *self.level_layout(level, k, c)[:2], level.width, step,
                                   self.entry.channels[c].max_value, self.level_layout(level, k, c)[2], self.entry)
                   for k in self.layers(z)]
        return self._combined_reader(z, readers)

    def close(self):
        self.planes.clear()
        self.decoded.clear()
        self.overviews.clear()
        self.stashed.clear()


class StorageSpeed:
    """How fast each storage location (a drive, or a network share) is: the wait per read request and the transfer rate, so that
    the time a read would take can be told before it is done (see XlefViewer._slow). Not by the kind of drive: a network drive can be
    faster than a local disk, and the same one slower over wifi.
    - Only the transfer rate decides whether a drive is slow (see SLOW_RATE): the images are large, read in few, long reads, so a long
      wait per read (a network share at 60 ms and 100 MB/s) delays a picture little. The wait is measured and shown all the same.
    - Measured (probe) by reading a few small pieces from random places in the middle of a large image file: those are almost never
      in Windows' file cache, so this times the storage itself. Again after PROBE_INTERVAL (e.g. moved from wifi to a cable).
    - Kept up to date by the viewer's own reads (observe). One served from the cache looks too fast; the estimate then says "fast",
      the next sharp view is read, and that read, from the storage, puts it right."""

    def __init__(self):
        self.lock = threading.Lock()
        self.found = {}              # location -> {"latency": s, "rate": bytes/s, "when": time.time()}
        self.measured = 0            # (one more for each measurement: the viewer then sees whether to ask about a slow drive)
        self.probing = set()

    @staticmethod
    def location(path):
        return os.path.normcase(os.path.splitdrive(os.path.abspath(path))[0])

    def estimate(self, path, nbytes):
        """Seconds to transfer nbytes from where `path` is (not the waits before each read: see above); None if not measured yet."""
        e = self.found.get(self.location(path))
        return None if e is None else nbytes / e["rate"]

    @staticmethod
    def is_slow(e):
        """What was measured (as in `found`; None: nothing) counts as slow."""
        return e is not None and e["rate"] < SLOW_RATE

    def observe(self, path, nbytes, requests, parallel, seconds):
        """A read was done: the estimate moves halfway (on a log scale) to what it took, the wait and the rate each by its share of
        the time expected (so that slow small reads, nearly all waiting, don't make the transfer rate look slow)."""
        with self.lock:
            e = self.found.get(self.location(path))
            if e is None or seconds <= 0:
                return
            waiting = requests * e["latency"] / max(1, parallel)
            predicted = max(waiting + nbytes / e["rate"], 1e-6)
            f = min(10.0, max(0.1, seconds / predicted)) ** 0.5
            share = min(1.0, waiting / predicted)
            e["latency"] *= f ** share
            e["rate"] /= f ** (1 - share)

    def due(self, path):
        """Not measured yet (or not for PROBE_INTERVAL), and not being measured now."""
        where = self.location(path)
        e = self.found.get(where)
        return (e is None or time.time() - e["when"] > PROBE_INTERVAL) and where not in self.probing

    def probe(self, path):
        """Measure the location of `path` (a large file, stored on this computer or the network: not an online-only one, whose read
        would download it): timed PROBE_ROUNDS times (see time_file) and the middle of each kept, so that one hiccup (a drive
        waking up, a virus scanner busy on a new computer) doesn't make a fast drive count as slow."""
        where = self.location(path)
        with self.lock:
            if where in self.probing:
                return
            self.probing.add(where)
        try:
            if os.path.getsize(path) < PROBE_MIN_BYTES or is_online_only(path):
                return
            self.test(path, PROBE_ROUNDS)
        except OSError:
            pass
        finally:
            with self.lock:
                self.probing.discard(where)

    @staticmethod
    def time_file(path):
        """(seconds per read request, bytes per second) of where `path` is (a file of PROBE_MIN_BYTES or more): the middle of 3 reads
        of 4 KB, and one of 4 MB, at random places in the middle of the file. OSError if it can't be read."""
        size = os.path.getsize(path)
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0))
        try:
            def timed(n):
                os.lseek(fd, random.randrange(size // 5, size * 4 // 5 - n), os.SEEK_SET)
                t, got = time.perf_counter(), 0
                while got < n:
                    chunk = os.read(fd, n - got)
                    if not chunk:
                        break
                    got += len(chunk)
                return time.perf_counter() - t
            latency = sorted(timed(4096) for _ in range(3))[1]
            return latency, (4 << 20) / max(timed(4 << 20) - latency, 1e-4)
        finally:
            os.close(fd)

    def test(self, path, times=PROBE_ROUNDS):
        """Where `path` is, timed `times` times (see time_file) and the middle of each kept (see probe; also File > Test drive
        speed): it replaces what was measured before. Returns that {"latency", "rate", "when"}; OSError if the file can't be read."""
        runs = [self.time_file(path) for _ in range(times)]
        e = {"latency": sorted(r[0] for r in runs)[len(runs) // 2], "rate": sorted(r[1] for r in runs)[len(runs) // 2],
             "when": time.time()}
        with self.lock:
            self.found[self.location(path)] = e
            self.measured += 1
        return e

    def describe(self):
        """For Settings: what has been measured, e.g. ["M:  4 ms per read, 25 MB/s"]."""
        return [f"{where.upper() or '(this folder)'}  {e['latency'] * 1000:.0f} ms per read, {e['rate'] / 1e6:.0f} MB/s"
                for where, e in sorted(self.found.items())]


SPEED = StorageSpeed()

DRIVE_KINDS = {2: "removable", 3: "local", 4: "network", 6: "RAM disk"}      # (Windows' GetDriveTypeW; 5, a CD/DVD drive: not tested)
_SKIP_DIRS = {"windows", "$recycle.bin", "system volume information", "program files", "program files (x86)", "programdata",
              "$windows.~bt", "$windows.~ws", "recovery", "appdata"}


def lettered_drives():
    """The drives to test (File > Test drive speed): [(root, kind)], e.g. [("C:\\", "local"), ("M:\\", "network")]; on a Mac or
    Linux (no drive letters: one storage location, as StorageSpeed counts them), [("/", "this computer")]."""
    if sys.platform != "win32":
        return [("/", "this computer")]
    import ctypes
    mask, drives = ctypes.windll.kernel32.GetLogicalDrives(), []
    for k in range(26):
        if mask >> k & 1:
            root = f"{chr(65 + k)}:\\"
            kind = DRIVE_KINDS.get(ctypes.windll.kernel32.GetDriveTypeW(root))
            if kind is not None:
                drives.append((root, kind))
    return drives


def timing_files(root, prefer=(), deadline=None):
    """Files to time a drive with (see StorageSpeed.time_file): of PROBE_MIN_BYTES or more, stored on this computer (not
    online-only: reading one would download it). First those in `prefer` (the open projects' files) on that drive, largest first;
    then any found looking through the drive's folders (the shallowest first, system folders skipped) until `deadline`
    (time.monotonic()): one of 1 GB or more at once, the others after, largest first. A generator: the next is tried if one
    can't be read."""
    where = StorageSpeed.location(root)
    mine = sorted({f for f in prefer if f and StorageSpeed.location(f) == where}, key=lambda f: -_size_or_0(f))
    for f in mine:
        if _size_or_0(f) >= PROBE_MIN_BYTES and not is_online_only(f):
            yield f
    found, dirs, mine = [], collections.deque([root]), set(mine)
    while dirs and (deadline is None or time.monotonic() < deadline):
        try:
            with os.scandir(dirs.popleft()) as it:
                entries = list(it)
        except OSError:
            continue
        for d in entries:
            try:
                st = d.stat(follow_symlinks=False)          # (Windows: from the folder's listing, no more asking)
                attrs = getattr(st, "st_file_attributes", 0)
                if attrs & (0x2 | 0x4 | 0x400 | _CLOUD_ONLY_ATTRS):    # hidden, system, a link, online-only
                    continue
                if d.is_dir(follow_symlinks=False):
                    if d.name.lower() not in _SKIP_DIRS and not d.name.startswith("."):
                        dirs.append(d.path)
                elif st.st_size >= PROBE_MIN_BYTES and d.path not in mine:
                    if st.st_size >= 1 << 30:
                        yield d.path
                    else:
                        found.append((st.st_size, d.path))
            except OSError:
                continue
    yield from (f for _, f in sorted(found, reverse=True))


def _size_or_0(path):
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


READ_THREADS = 8
_READ_POOL = concurrent.futures.ThreadPoolExecutor(max_workers=READ_THREADS)     # (reads of rows for a sharp view: see _RowReader)


def plain_tiff(path, sample=None):
    """Where a plain TIFF keeps its pixels: (offset, dtype, (rows, columns), stride) when the file holds one uncompressed, untiled 2-D
    image, stored in one run of bytes, so that any row can be read straight from the file; else None (compressed, tiled, a z stack in
    one file, ...). sample: one colour of an RGB TIFF whose colours are interleaved (each pixel's together, as in LAS X's pyramid of
    a colour image): its offset is that colour's first value, and stride the number of values per pixel (1 for a grey TIFF).
    Reads only the file's header."""
    try:
        with tifffile.TiffFile(path) as t:
            if len(t.pages) != 1:
                return None
            p = t.pages[0]
            k = p.samplesperpixel
            if p.compression != 1 or p.is_tiled:
                return None
            if k == 1 and len(p.shape) == 2:
                shape = tuple(p.shape)
            elif sample is not None and 0 <= sample < k and p.planarconfig == 1 and len(p.shape) == 3 and p.shape[2] == k:
                shape = tuple(p.shape[:2])                  # (rows, columns, samples: interleaved)
            else:
                return None
            offs, counts = list(p.dataoffsets), list(p.databytecounts)
            dtype = np.dtype(p.dtype).newbyteorder(t.byteorder)
            if any(o + n != nxt for o, n, nxt in zip(offs, counts, offs[1:])) or sum(counts) != shape[0] * shape[1] * k * dtype.itemsize:
                return None
            return offs[0] + (sample or 0) * dtype.itemsize, dtype, shape, k
    except (OSError, ValueError, IndexError, tifffile.TiffFileError):
        return None


_LOF_STARTS = {}      # normcase(.lof path) -> where its pixels start


def lof_data_start(path):
    """Where a .lof file's pixels start: after its header block (0x70, the block's length, then LAS X's tags and the pixels' size).
    Read once per file (a round trip to the server on a network drive), then remembered."""
    key = os.path.normcase(path)
    if key not in _LOF_STARTS:
        with open(path, "rb") as fh:
            head = fh.read(8)
        if len(head) < 8 or int.from_bytes(head[:4], "little") != 0x70:
            raise ValueError(f"{os.path.basename(path)} is not a LAS X .lof file")
        _LOF_STARTS[key] = 8 + int.from_bytes(head[4:8], "little")
    return _LOF_STARTS[key]


WHOLE_FILE = "file"      # a RawPlane's `block` for a plane `at` bytes into the file itself (a TIFF's: see load_tiff)


def raw_start(path, page):
    """Where a RawPlane's pixels start in its file."""
    if page.block == WHOLE_FILE:
        return page.at
    return (lof_data_start(path) if page.block is None else lif_block_start(path, page.block)) + page.at


def plain_layout(path, page=None):
    """(offset, dtype, (rows, columns), stride) of a plane whose rows can be read straight from its file: a plain TIFF, or one colour
    of an RGB TIFF's (page: a TiffSample of its image; see plain_tiff), or a channel in a .lof or .lif (page: a RawPlane); else None
    (also an OME-TIFF's page)."""
    if path is None:
        return None
    if isinstance(page, RawPlane):
        try:
            return raw_start(path, page), page.dtype, page.shape, 1
        except (OSError, ValueError):
            return None
    if isinstance(page, TiffSample):
        return plain_tiff(path, page.sample) if page.page is None else None
    return plain_tiff(path) if page is None else None


def memmap_plane(path, page=None):
    """A plane through a memory map: a TIFF's image (or an OME-TIFF's page), or a channel in a .lof or .lif."""
    if isinstance(page, MadePlane):
        raise ValueError("this channel is worked out from others: it is in no file")
    if isinstance(page, RawPlane):
        return np.memmap(path, page.dtype, "r", raw_start(path, page), page.shape)
    if isinstance(page, TiffSample):
        return _sample(tifffile.memmap(path, mode="r", page=page.page), page.sample)
    return tifffile.memmap(path, mode="r", page=page)


def read_whole(path, page=None, progress=None):
    """A plane read in full (when it can't be memory-mapped, e.g. a compressed TIFF). progress: told now and then how much of the file
    is read (0-1)."""
    if isinstance(page, MadePlane):
        return page.whole(progress)
    if page is None and progress is not None:
        size = os.path.getsize(path)
        data = bytearray(size)
        with open(path, "rb") as fh, memoryview(data) as view:
            at = 0
            while at < size:
                n = fh.readinto(view[at:at + (8 << 20)])
                if not n:
                    raise OSError(f"{path}: it ends too early")
                at += n
                progress(at / size)
        return tifffile.imread(io.BytesIO(data))
    if isinstance(page, RawPlane):
        with open(path, "rb") as fh:
            fh.seek(raw_start(path, page))
            n = page.shape[0] * page.shape[1]
            return np.frombuffer(fh.read(n * page.dtype.itemsize), page.dtype, n).reshape(page.shape)
    if isinstance(page, TiffSample):
        return _sample(tifffile.imread(path, key=page.page or 0), page.sample)
    return tifffile.imread(path) if page is None else tifffile.imread(path, key=page)


def raw_layout(path, page, shape):
    """(offset, dtype, stride) of a plane that can be read row by row (see plain_layout) holding an image of `shape` (rows, columns);
    else None. For a channel worked out from others (page: a MadePlane; its rows are read by MadePlane.reader), of its base channel, if all
    of them can be."""
    if isinstance(page, MadePlane):
        return page.layout(tuple(shape))
    found = plain_layout(path, page)
    return (found[0], found[1], found[3]) if found is not None and found[2] == tuple(shape) else None


class _RowReader:
    """Parts of rows of a plain TIFF (see raw_layout), read straight from the file by several threads at once (_READ_POOL): on a
    network drive each read is a round trip to the server, and with several on their way at once the waits overlap. (Reading the same
    pixels through a memory map fetched them a small piece at a time, one after another: 4-6 times slower on the network drive.)
    Each thread opens the file once; close() closes them all."""

    def __init__(self, path, offset, dtype, width, stride=1):
        self.path, self.offset, self.dtype, self.width, self.stride = path, offset, dtype, width, stride    # (stride: see plain_tiff)
        self.out_dtype = dtype.newbyteorder("=")
        self.local, self.opened, self.lock = threading.local(), [], threading.Lock()

    def row(self, r, x0, n, step):
        """Every step-th pixel of row r, n of them from column x0."""
        fh = getattr(self.local, "fh", None)
        if fh is None:
            fh = self.local.fh = open(self.path, "rb", buffering=0)
            with self.lock:
                self.opened.append(fh)
        size = _RowReader.cost(self, n, step)        # (not a subclass's: its step is the level's by now)
        fh.seek(self.offset + (r * self.width + x0) * self.stride * self.dtype.itemsize)
        data = fh.read(size)
        if len(data) != size:
            raise OSError(f"{os.path.basename(self.path)} ends early")
        return np.frombuffer(data, self.dtype)[::step * self.stride]

    def cost(self, n, step):
        """Bytes read from the file for row(r, x0, n, step)."""
        return ((n - 1) * step * self.stride + 1) * self.dtype.itemsize

    def close(self):
        with self.lock:
            for fh in self.opened:
                fh.close()
            self.opened.clear()


class _LevelRowReader(_RowReader):
    """Parts of rows of a pyramid level (a plain 8-bit TIFF, 1/level_step of the image), asked for in the image's own pixels, as
    _RowReader does, and given as the image's own values (see pyramid_to_original): a sharp view read from the level instead of the
    image's files (on slow storage, see XlefViewer._read_plan)."""

    def __init__(self, path, offset, dtype, width, level_step, max_value, stride=1, entry=None):
        super().__init__(path, offset, dtype, width, stride)
        self.level_step, self.lut = level_step, pyramid_lut(max_value, entry)     # (entry: the image, see pyramid_lut)
        self.out_dtype = self.lut.dtype

    def row(self, r, x0, n, step):
        s = self.level_step
        return self.lut[super().row(r // s, x0 // s, n, step // s)]

    def cost(self, n, step):
        return super().cost(n, step // self.level_step)


class MadePlane:
    """Layer z of a channel made in this viewer (Subtract channels), in an image or a level of its pyramid: no file has it, it is worked out from
    the image's own channels whenever it is read. It stands where a page of the channel's file would (ImageEntry.pages), so that what reads a
    plane needn't know: read_whole, raw_layout and read_plain_rows ask it. recipe: what it is made of (see czi_reader.set_made: channels
    by their number); source: the ImageEntry whose files have them. For a pyramid level: step, 1/step of the image's size, and image, what
    pyramid_lut asks of the image, with tops, its channels' highest values. The values are the image's own, for a level too (as 16-bit
    numbers, so that they aren't taken for the level's 8-bit ones), each from the level's pixels of the same place."""

    def __init__(self, source, recipe, z, step=1, image=None):
        self.source, self.recipe, self.z, self.step, self.image = source, recipe, z, step, image

    def parts(self, recipe=None):
        """The numbers of the image's own channels it is made from."""
        recipe = self.recipe if recipe is None else recipe
        return [recipe] if type(recipe) is int else sorted({*self.parts(recipe["base"]), *self.parts(recipe["adjust"])})

    def files(self):
        return [f for f in (self.source.files.get((self.z, c)) for c in self.parts()) if f]

    @property
    def shape(self):
        return self.source.height, self.source.width

    def _layout(self, c):
        return raw_layout(self.source.files.get((self.z, c)), self.source.pages.get((self.z, c)), self.shape)

    def layout(self, shape):
        """(offset, dtype, stride) of its base channel (see raw_layout), if the channels can be read row by row, else None."""
        found = {c: self._layout(c) for c in self.parts()} if tuple(shape) == self.shape else {0: None}
        if any(v is None or (self.image is not None and v[1] != np.uint8) for v in found.values()):
            return None
        return found[_first_own(self.recipe)]

    def reader(self, level_step=None):
        """Its rows (see _MadeRowReader); for a level, level_step: asked for in the image's pixels (as a _LevelRowReader's), else in its own."""
        readers, scale = {}, level_step or 1
        for c in self.parts():
            path, (offset, dtype, stride) = self.source.files[(self.z, c)], self._layout(c)
            if self.image is None:
                readers[c] = _RowReader(path, offset, dtype, self.source.width, stride)
            else:
                readers[c] = _LevelRowReader(path, offset, dtype, self.source.width, scale, self.image.tops[c], stride, self.image)
        return _MadeRowReader(self.recipe, readers, self.source.width * scale, self.source.height * scale, self.step / scale)

    def combine(self, plane, spacing, progress=None, cancelled=lambda: False):
        """It, from the channels' arrays, plane(c), in the image's own values, all of the same part, their pixels `spacing` of the image's apart."""
        return self._made(self.recipe, plane, spacing, progress, cancelled)

    @staticmethod
    def _made(recipe, plane, spacing, progress, cancelled):
        # (not a function inside combine: one that calls itself stays in memory a while, and with it the files that `plane` has mapped, which
        # then can't be renamed or deleted)
        if type(recipe) is int:
            return np.asarray(plane(recipe))
        base, adjust = (MadePlane._made(recipe[k], plane, spacing, None, cancelled) for k in ("base", "adjust"))
        return channel_subtract.subtract_plane(base, adjust, recipe["amount"], recipe["background"], recipe["top"],
                                               tuple(s / spacing for s in recipe["shift"]), cancelled, progress, base.size > 1 << 20)

    def whole(self, progress=None, cancelled=lambda: False):
        """All of it."""
        have = {}

        def plane(c):
            if c not in have:
                path, page = self.source.files[(self.z, c)], self.source.pages.get((self.z, c))
                try:
                    a = memmap_plane(path, page)
                except (ValueError, OSError):
                    a = read_whole(path, page)
                while a.ndim > 2:
                    a = a[self.z if a.shape[0] == self.source.nz else 0]
                if self.image is not None:
                    if a.dtype != np.uint8:
                        raise ValueError(f"{path} is not an 8-bit pyramid level")
                    a = pyramid_lut(self.image.tops[c], self.image)[a]
                have[c] = a
            return have[c]
        return self.combine(plane, self.step, progress, cancelled)


class _MadeRowReader:
    """Rows of a channel worked out from others (see MadePlane), from a reader for each of those (readers: {number: _RowReader}). width, height:
    of what the rows are of; unit: how many of the image's pixels one of its is (the shift is in the image's). A shifted row needs up to 6 rows
    of the other channel: those read are kept for the next rows."""
    KEEP = 256

    def __init__(self, recipe, readers, width, height, unit):
        self.recipe, self.readers, self.width, self.height, self.unit = recipe, readers, width, height, unit
        self.base, self.adjust = (readers[r] if type(r) is int else _MadeRowReader(r, readers, width, height, unit)
                                  for r in (recipe["base"], recipe["adjust"]))
        self.out_dtype = self.base.out_dtype
        self.kept, self.lock = collections.OrderedDict(), threading.Lock()

    def _rows(self, r, x0, n, step):
        """Row r of the two channels, n pixels from column x0; 0 in both outside the image."""
        key = (r, x0, n, step)
        with self.lock:
            got = self.kept.get(key)
            mine = got is None
            if mine:
                got = self.kept[key] = concurrent.futures.Future()
                while len(self.kept) > self.KEEP:
                    self.kept.popitem(last=False)
        if mine:
            try:
                lo, hi = max(0, -(x0 // step)), min(n, -(-(self.width - x0) // step))
                out = [np.zeros(n, a.out_dtype) for a in (self.base, self.adjust)]
                if 0 <= r < self.height and hi > lo:
                    for a, reader in zip(out, (self.base, self.adjust)):
                        a[lo:hi] = reader.row(r, x0 + lo * step, hi - lo, step)
                got.set_result(out)
            except BaseException as e:
                got.set_exception(e)
        return got.result()

    def row(self, r, x0, n, step):
        q = self.recipe
        sx, sy = (s / (step * self.unit) for s in q["shift"])
        if not (sx or sy):
            return channel_subtract.subtract(self.base.row(r, x0, n, step), self.adjust.row(r, x0, n, step), q["amount"], q["background"], q["top"],
                                             np.empty(n, self.out_dtype))
        ix, iy = int(np.floor(sx)), int(np.floor(sy))
        fx, fy = sx - ix, sy - iy
        left, up = 3 if fx else 0, 3 if fy else 0
        cols = n + (5 if fx else 0)
        pairs = [self._rows(r - (iy + k) * step, x0 - (ix + left) * step, cols, step) for k in (range(3, -3, -1) if fy else (0,))]
        base, adjust = (np.stack([p[i] for p in pairs]) for i in (0, 1))
        moved = channel_subtract.shifted_rows(adjust, base, up, 1, (fx, fy), q["background"])[:, left:left + n]
        here, other = self._rows(r, x0, n, step)
        return channel_subtract.subtract(here[None], moved, q["amount"], q["background"], q["top"], np.empty((1, n), self.out_dtype),
                                         ((here == 0) & (other == 0))[None])[0]

    def cost(self, n, step):
        return self.base.cost(n, step) + self.adjust.cost(n, step)

    def close(self):
        for reader in self.readers.values():
            reader.close()


class _MaxRowReader:
    """Rows of a max projection: the same part of a row read from each plane (see _RowReader), the brightest value of each pixel."""

    def __init__(self, readers):
        self.readers = readers
        self.out_dtype = readers[0].out_dtype

    def row(self, r, x0, n, step):
        out = np.array(self.readers[0].row(r, x0, n, step))
        for reader in self.readers[1:]:
            np.maximum(out, reader.row(r, x0, n, step), out=out)
        return out

    def cost(self, n, step):
        return sum(reader.cost(n, step) for reader in self.readers)

    def close(self):
        for reader in self.readers:
            reader.close()


def read_level_crop(img, level, z, channels, step, rect):
    """The view rect = (i0, j0, i1, j1: columns and rows of a [::step, ::step] array, `step` being the level's) of layer z from a pyramid
    level, in the image's own values: a list with an array for each of `channels` (None for the others). None if a channel's level file
    cannot be read row by row."""
    i0, j0, i1, j1 = rect
    rows, cols = j1 - j0, i1 - i0
    out = [None] * len(img.entry.channels)
    for c in channels:
        reader = img.level_reader(level, z, c, step)
        if reader is None:
            return None
        try:
            futures = [_READ_POOL.submit(reader.row, (j0 + k) * step, i0 * step, cols, step) for k in range(rows)]
            a = np.empty((rows, cols), reader.out_dtype)
            for k, f in enumerate(futures):
                a[k] = f.result()
        finally:
            reader.close()
        out[c] = a
    return out


def _fill_row(out, c, y, i0, step, sources):
    """One row of a sharp view being read (out: its pixels, every step-th of image row y, from column i0 * step): the parts of it
    that sharp pixels kept from before have (sources: [(their step, i0, j0, arrays)], see XlefViewer._sharp_sources) are copied in;
    returns the runs still to read from the file: [(first, end)] (indices into out)."""
    n = len(out)
    have = np.zeros(n, bool)
    for st, ri0, rj0, arrays in sources:
        a = arrays[c] if c < len(arrays) else None
        if a is None or y % st:
            continue
        ry = y // st - rj0
        if not 0 <= ry < a.shape[0]:
            continue
        lo = max(0, -(-ri0 * st // step) - i0)                     # (the columns of out that fall within its columns)
        hi = min(n, -(-(ri0 + a.shape[1]) * st // step) - i0)
        if hi <= lo:
            continue
        first = (i0 + lo) * step // st - ri0
        out[lo:hi] = a[ry, first:first + (hi - lo - 1) * (step // st) + 1:step // st]
        have[lo:hi] = True
    if have.all():
        return []
    edges = np.flatnonzero(np.diff(np.concatenate(([True], have, [True])).astype(np.int8)))
    return list(zip(edges[::2].tolist(), edges[1::2].tolist()))


def read_plain_rows(path, step, wait=None, progress=None, chunk=64, page=None):
    """Every step-th row and column of a plain TIFF or a .lof's channel (see plain_layout), several rows read at once (see _RowReader:
    on a network drive several times faster than through a memory map, which fetches them one after another); None if it isn't one.
    wait() and progress(fraction), if given, as for read_rows."""
    if isinstance(page, MadePlane):
        h, w = page.shape
        if page.layout((h, w)) is None:
            return None
        reader = page.reader()
    else:
        found = plain_layout(path, page)
        if found is None:
            return None
        offset, dtype, (h, w), stride = found
        reader = _RowReader(path, offset, dtype, w, stride)
    try:
        rows, cols = -(-h // step), -(-w // step)
        out = np.empty((rows, cols), reader.out_dtype)
        for i in range(0, rows, chunk):
            if wait is not None:
                state = wait()
                if state != "go":
                    return state
            futures = [_READ_POOL.submit(reader.row, k * step, 0, cols, step) for k in range(i, min(rows, i + chunk))]
            for k, f in enumerate(futures):
                out[i + k] = f.result()
            if progress is not None:
                progress(min(1.0, (i + chunk) / rows))
        return out
    finally:
        reader.close()


def read_rows(path, step, wait, progress, chunk=64, page=None):
    """Every step-th row and column of a TIFF (step 1: all of it), read in chunks of rows so that a background read can pause between
    them: wait() is called before each chunk and blocks while it should pause; anything but "go" from it ends the read and is returned.
    progress(fraction) is called after each chunk. Returns the array, or wait()'s answer, or "skip" for a compressed image that is too
    big to read whole in the background. A plain TIFF's or a .lof's rows are read several at once (see read_plain_rows)."""
    if step > 1:
        a = read_plain_rows(path, step, wait, progress, chunk, page)
        if a is not None:
            return a
    try:
        src = memmap_plane(path, page)          # (page: one of an OME-TIFF's channels, or a .lof's; None: the file's image)
    except (ValueError, OSError):
        if step != 1:
            return "skip"
        a = read_whole(path, page or 0)            # (a small compressed pyramid level: read whole)
        while a.ndim > 2:
            a = a[0]
        progress(1.0)
        return a
    while src.ndim > 2:
        src = src[0]
    h, w = src.shape
    rows = -(-h // step)
    out = np.empty((rows, -(-w // step)), src.dtype)
    for i in range(0, rows, chunk):
        state = wait()
        if state != "go":
            return state
        out[i:i + chunk] = src[i * step:(i + chunk) * step:step, ::step]
        progress(min(1.0, (i + chunk) / rows))
    return out


def make_luts(channels, settings):
    """Per shown channel, its lookup tables: [(color component 0-2, (65536,) uint16 table: pixel value -> that component, 0-255)], only
    for the components its color uses (red uses one, yellow two), since each table lookup is the slow part of drawing. None if off."""
    luts = []
    x = np.arange(65536, dtype=np.float32)
    for ch, st in zip(channels, settings):
        if not st["on"]:
            luts.append(None)
            continue
        lo, hi = st["lo"], max(st["hi"], st["lo"] + 1)
        table, under, over = lut_table(getattr(ch, "lut", "Gray"))
        idx = np.rint(np.clip((x - lo) / (hi - lo), 0, 1) * 255).astype(np.intp)
        rgb = table[idx] * 255                          # (65536, 3): the channel's colour map through its black/white levels
        if under is not None:
            rgb[0] = under * 255                        # (LAS X's (U) maps: zero marked)
        if over is not None:
            rgb[int(ch.max_value):] = over * 255        # ((O) maps: the maximum value marked)
        luts.append([(i, rgb[:, i].astype(np.uint16)) for i in range(3) if rgb[:, i].any()])
    return luts


def composite(arrays, luts, shape=(1, 1)):
    """The arrays (one per channel, same shape, or None) mixed into an RGB uint8 image by their lookup tables (additive); black, of
    the shape given, if there are none."""
    shape = next((a.shape for a in arrays if a is not None), shape)
    planes = [None, None, None]
    for a, lut in zip(arrays, luts):
        if a is None or lut is None:
            continue
        if a.dtype not in (np.uint8, np.uint16):
            a = np.clip(a, 0, 65535).astype(np.uint16)
        for i, table in lut:
            if planes[i] is None:
                planes[i] = table[a]
            else:
                planes[i] += table[a]
    out = np.zeros(shape + (3,), np.uint8)
    for i, p in enumerate(planes):
        if p is not None:
            out[..., i] = np.minimum(p, 255, out=p)
    return out


def travel_path(start, end, size):
    """The way from one view to another, to be followed by eye: views are (cx, cy, scale), size the canvas's. (view(p), seconds): the
    view at fraction p (0 to 1) of the way, and how long to take. A place within about a screen, at the same zoom, is panned to; for
    one farther away, or at another zoom, the view also draws back on the way as far as needed for the picture to pass at a steady
    pace (van Wijk & Nuij 2003, "Smooth and efficient zooming and panning"): at one zoom it would only be a blur."""
    (x0, y0, s0), (x1, y1, s1) = start, end
    dx, dy = x1 - x0, y1 - y0
    d, across = float(np.hypot(dx, dy)), min(size)
    w0, w1 = across / s0, across / s1                       # (image pixels across the view, at either end)
    zoom = float(np.log(w1 / w0))
    if abs(zoom) < 0.05 and abs(dx) * s0 <= size[0] and abs(dy) * s0 <= size[1]:
        def at(p):
            return p, w0 * float(np.exp(zoom * p))
        length = d / w0
    elif d * s0 < 1:
        def at(p):
            return p, w0 * float(np.exp(zoom * p))
        length = abs(zoom) / TRAVEL_RHO
    else:
        r2 = TRAVEL_RHO ** 2
        r0 = -float(np.arcsinh((w1 ** 2 - w0 ** 2 + (r2 * d) ** 2) / (2 * w0 * r2 * d)))
        r1 = -float(np.arcsinh((w1 ** 2 - w0 ** 2 - (r2 * d) ** 2) / (2 * w1 * r2 * d)))
        length = (r1 - r0) / TRAVEL_RHO

        def at(p):
            r = r0 + (r1 - r0) * p
            return w0 / r2 * float(np.cosh(r0) * np.tanh(r) - np.sinh(r0)) / d, w0 * float(np.cosh(r0) / np.cosh(r))

    def view(p):
        if p >= 1:
            return end
        u, w = at(p * p * (3 - 2 * p))                      # (setting off and arriving gently)
        return x0 + dx * u, y0 + dy * u, across / w
    return view, min(TRAVEL_LEAST + TRAVEL_MORE * length, TRAVEL_MOST)


def mix_panels(arrays, luts, panels):
    """composite() once per canvas: all channels together (panels == [None]), or each channel in `panels` on its own (separated)."""
    if panels == [None]:
        return [composite(arrays, luts)]
    shape = next((a.shape for a in arrays if a is not None), (1, 1))        # (a channel still being read: black, as large as the others)
    return [composite([a if i == c else None for i, a in enumerate(arrays)], [t if i == c else None for i, t in enumerate(luts)], shape)
            for c in panels]


# How pixels are drawn when the view is zoomed in past them (one image pixel bigger than one screen pixel). Compared on section 17 at
# 16x: bilinear turns a bright pixel into a plus; Lanczos rings; B-spline and wide Gaussians dim small bright spots. Mitchell-Netravali
# is round, with almost no ringing.
ENLARGE_METHODS = {"mitchell": "Mitchell-Netravali (smooth, no halos; default)", "bicubic": "Bicubic (sharper, faint halos)",
                   "gaussian": "Gaussian (softer)", "bilinear": "Bilinear", "nearest": "Hard pixels (the true pixels as squares)"}


def _cubic(B, C):
    def k(x):
        x = np.abs(x)
        return np.where(x < 1, ((12 - 9 * B - 6 * C) * x ** 3 + (-18 + 12 * B + 6 * C) * x ** 2 + (6 - 2 * B)) / 6,
                        np.where(x < 2, ((-B - 6 * C) * x ** 3 + (6 * B + 30 * C) * x ** 2 + (-12 * B - 48 * C) * x
                                         + (8 * B + 24 * C)) / 6, 0))
    return k


_KERNELS = {"mitchell": _cubic(1 / 3, 1 / 3), "bicubic": _cubic(0, 0.5), "gaussian": lambda x: np.exp(-0.5 * (x / 0.5) ** 2)}


def _taps(n_in, n_out, kernel, a0=0.0, a1=None):
    """For each of n_out output pixels along one axis: the 4 input pixels it is made of and their weights (summing to 1). The output
    spans input a0..a1 (pixel edges, fractions too: see XlefViewer._geom); all of it by default."""
    a1 = n_in if a1 is None else a1
    x = a0 + (np.arange(n_out) + 0.5) * ((a1 - a0) / n_out) - 0.5   # (where each output pixel's centre falls in the input)
    idx = np.floor(x).astype(int)[:, None] + np.arange(-1, 3)[None, :]
    w = kernel(x[:, None] - idx).astype(np.float32)
    w /= w.sum(axis=1, keepdims=True)
    return np.clip(idx, 0, n_in - 1), w


@functools.lru_cache(maxsize=16)
def _weights(n_in, n_out, method, a0=0.0, a1=None):
    """The (n_out, n_in) matrix that resamples one axis (mostly zeros: 4 weights per row), over input a0..a1 (see _taps). Kept:
    redraws at one zoom (a slider, a channel) reuse it."""
    idx, w = _taps(n_in, n_out, _KERNELS[method], a0, a1)
    m = np.zeros((n_out, n_in), np.float32)
    np.add.at(m, (np.repeat(np.arange(n_out), 4), idx.ravel()), w.ravel())       # (add: at the edges taps repeat a pixel)
    return m


def enlarge(rgb, w, h, method="mitchell", box=None):
    """An RGB uint8 array enlarged to w x h (a PIL image), the way ENLARGE_METHODS names: each output pixel a weighted sum of the 4 x 4
    nearest input pixels (cubic or Gaussian weights), done as two matrix products per color (rows, then columns), which is fast
    (~10-25 ms for a 1200 x 800 view, 35-100 ms at full screen). Bilinear and hard pixels come from Pillow. box: the part of the array
    (x0, y0, x1, y1, fractions of a pixel too) that becomes the w x h picture; all of it by default."""
    if method not in _KERNELS:
        return Image.fromarray(rgb).resize((w, h), Image.NEAREST if method == "nearest" else Image.BILINEAR, box=box)
    if box is None:
        box = (0.0, 0.0, rgb.shape[1], rgb.shape[0])
    q = lambda v: round(float(v), 4)          # (so that redraws of one view find the matrices made for it: see _weights)
    rows = _weights(rgb.shape[0], h, method, q(box[1]), q(box[3]))
    cols = _weights(rgb.shape[1], w, method, q(box[0]), q(box[2]))
    a = np.moveaxis(rgb, 2, 0).astype(np.float32)            # (3, rows, columns): each color one matrix product of each kind
    o = rows @ a @ cols.T
    o += 0.5                                                 # (in place: at full screen each pass over the result is ~10 ms)
    np.clip(o, 0, 255, out=o)
    b = o.astype(np.uint8)
    return Image.merge("RGB", [Image.fromarray(b[c]) for c in range(3)])


def nice_length(um):
    """The largest 1/2/5 x 10^n not above um."""
    if um <= 0:
        return 0
    e = 10 ** np.floor(np.log10(um))
    for m in (5, 2, 1):
        if m * e <= um:
            return m * e
    return e


# ---------------------------------------------------------------------------------------------------------------------- the window

HIST_BINS = 4096              # (a channel's counts are kept in this many bins over 0..its largest value: fine enough for a dim 16-bit image)
HIST_SAMPLE = 1_000_000      # (pixels: an overview larger than this is sampled evenly for its histogram)
HIST_HEIGHT = 120
HIST_TIP = ("Histogram axes are log scaled. Drag or shift-drag vertical lines for coarse/fine adjustment of black/white levels; "
            "Button at top right of histogram panel docks or undocks it from main window")


class HistogramView(tk.Canvas):
    """The histogram of the channels switched on, each in its own color, translucent so that they show through one another; counts are
    drawn on a log scale (the background is most of an image). A channel's black and white levels are vertical bars in its color, and
    its histogram is darker outside them. The axis runs from 0 to the largest of the white levels and the brightest pixels (its end is
    written under the right corner). show() is given the channels: dicts {index, bins, width (of a bin, in pixel values), color (r, g,
    b: 0-1), black, white, max}; bins None while the image is not read yet.
    A bar can be dragged (Shift: 10x slower): command(index, black, white, first) is called on every change (first: the drag's first),
    and the axis keeps its end until the mouse is let go (else it would move under a white level being dragged up). Where bars lie on
    one another, the one grabbed is the channel with the most pixels there. The button in the top right corner (its symbol: corner)
    calls popout(), as does a double click away from the bars.
    The pointer over the histogram shows what is under it: the brightness (the values the pixel column stands for) and, for each channel, how
    many pixels have those values (see _show_readout). Dict keys for it: name, and scale (how many pixels each counted one stands for, when
    the plane was sampled). A channel may also give draw_bins: bins to draw in place of its bins, which the readout and the axis' end still use."""

    FILL = 0.6          # (how opaque a histogram is)
    OUTSIDE = 0.3       # (its brightness outside the black/white levels)
    REACH = 5           # (px: how near a bar the mouse must be to grab it)

    def __init__(self, parent, command=None, popout=None, corner="\u21f1", help=None):
        super().__init__(parent, highlightthickness=0, background=PAL["bg"], width=170, height=HIST_HEIGHT)
        self.help = help             # (how the histogram is used: at the foot of the readout)
        self.channels, self.picture = [], None
        self.command, self.popout, self.corner = command, popout, corner
        self.heights = {}           # (channel index: its drawn height at each x, to choose between bars on one another)
        self.top = None             # (the axis' end while a bar is dragged)
        self.drag = self.hover = None
        self.readout = self.readout_text = None      # (the note that follows the pointer, and what it says now)
        self.bind("<Configure>", lambda e: self._draw())
        self.bind("<Motion>", self._move)
        self.bind("<Leave>", self._leave)
        self.bind("<ButtonPress-1>", self._press)
        self.bind("<B1-Motion>", self._motion)
        self.bind("<ButtonRelease-1>", self._release)
        self.bind("<Double-Button-1>", lambda e: self.popout and self._bar_at(e.x) is None and self.popout())

    def show(self, channels):
        self.channels = channels
        self._draw()

    @staticmethod
    def span(channels):
        """The top of the axis: the white levels, or where 99.9% of the pixels are below, whichever is higher (+3%)."""
        top = 1.0
        for c in channels:
            top = max(top, c["white"])
            if c["bins"] is not None:
                cum = np.cumsum(c["bins"])
                if cum[-1] > 0:
                    top = max(top, (np.searchsorted(cum, 0.999 * cum[-1]) + 1) * c["width"])
        return top * 1.03

    def _axis(self):
        return self.top if self.top is not None else self.span(self.channels)

    def _x(self, value, top):
        W = self.winfo_width()
        return min(max(value / top * W, 0), W - 1)

    def _bar_at(self, x):
        """The bar nearest x, within REACH: (channel index, "black" or "white"); None if there is none."""
        best, top = None, self._axis()
        for c in self.channels:
            for which in ("black", "white"):
                bx = self._x(c[which], top)
                d = abs(x - bx)
                if d > self.REACH:
                    continue
                if c["black"] == c["white"]:             # (both bars in one place: the one on the mouse's side)
                    which = "white" if x >= bx else "black"
                h = self.heights.get(c["index"])
                tall = h[int(min(bx, len(h) - 1))] if h is not None and len(h) else 0
                rank = (round(d), -tall)                 # (nearest first; of bars on one another, the most pixels)
                if best is None or rank < best[0]:
                    best = (rank, (c["index"], which))
        return best and best[1]

    def _set_hover(self, bar):
        if bar != self.hover:
            self.hover = bar
            self.configure(cursor="sb_h_double_arrow" if bar else "")
            self._draw()

    def _move(self, event):
        if self.drag is None and not self._on_corner():
            self._set_hover(self._bar_at(event.x) if self.command else None)
            self._show_readout(event)
        else:
            self._hide_readout()

    def _leave(self, event):
        self._hide_readout()
        if self.drag is None:
            self._set_hover(None)

    def _readout_rows(self, x):
        """(the brightness the pixel column x stands for, [(color, text)] for each channel): its pixels, counted as the column is drawn."""
        W = max(self.winfo_width(), 1)
        top = self._axis()
        v0 = int(x / W * top)
        v1 = max(int((x + 1) / W * top) - 1, v0)
        head = f"brightness {v0:,}" if v1 <= v0 else f"brightness {v0:,} \u2013 {v1:,}"
        rows = []
        for c in self.channels:
            name = c.get("name") or f"channel {c['index'] + 1}"
            color = "#%02x%02x%02x" % tuple(int(k * 255) for k in c["color"])
            if c["bins"] is None:
                rows.append((color, f"{name}: not read yet"))
                continue
            cum = np.concatenate(([0.0], np.cumsum(c["bins"])))
            at = np.arange(len(cum))
            lo, hi = v0 / c["width"], (v1 + 1) / c["width"]
            n = np.interp(hi, at, cum) - np.interp(lo, at, cum)
            if c.get("draw_bins") is not None:
                # (From a pyramid's few levels: a column between two levels holds none of the image's pixels, or a fraction of those of the level it
                # lies in, which would read "0 pixels" where the curve is clearly above 0. So where a column is narrower than a level it gives
                # the curve's own height there, the pixels of the level it is in; where it is wider, the pixels of the levels it takes in.)
                shape = np.concatenate(([0.0], np.cumsum(c["draw_bins"])))
                height = (np.interp(hi, at, shape) - np.interp(lo, at, shape)) / max(v1 + 1 - v0, 1)
                n = max(n, height)
            n = n * c.get("scale", 1)
            approx = "\u2248 " if c.get("scale", 1) > 1 else ""
            plural = "s" if round(n) != 1 else ""
            rows.append((color, f"{name}: {approx}{n:,.0f} pixel{plural}"))
        return head, rows

    def _show_readout(self, event):
        """A thin line at the pointer, and a note beside it with the brightness there and each channel's pixel count (the plane's pixels: a
        large one is sampled, which the \u2248 says; pixels of value 0 are not counted, as the histogram leaves them out)."""
        if not self.channels or self.winfo_width() < 8:
            return self._hide_readout()
        self.delete("guide")
        self.create_line(event.x, 0, event.x, self.winfo_height() - 14, fill=PAL["muted"], width=1, tags=("guide",))
        head, rows = self._readout_rows(event.x)
        if self.readout is None:
            self.readout = tip_window(self)                 # (not Tk's frameless pop-up: see tooltip.tip_window)
            self.readout_text = None
        if self.readout_text != (head, rows):
            self.readout_text = (head, rows)
            for w in self.readout.winfo_children():
                w.destroy()
            box = tk.Frame(self.readout, background="#ffffe0", relief=tk.SOLID, borderwidth=1)
            box.pack()
            tk.Label(box, text=head, background="#ffffe0", foreground="black", font=("Segoe UI", 9, "bold")).grid(row=0, column=0, columnspan=2,
                                                                                                                 sticky="w", padx=4, pady=(2, 0))
            for r, (color, text) in enumerate(rows, start=1):
                tk.Label(box, background=color, width=1).grid(row=r, column=0, padx=(4, 3), pady=1, sticky="ns")
                tk.Label(box, text=text, background="#ffffe0", foreground="black", font=("Segoe UI", 9), anchor="w").grid(
                    row=r, column=1, sticky="w", padx=(0, 4))
            if self.help:                                   # (after the readings: what the histogram is, and how to use it)
                tk.Frame(box, background="#c8c8a0", height=1).grid(row=len(rows) + 1, column=0, columnspan=2, sticky="ew", padx=4, pady=(3, 2))
                tk.Label(box, text=self.help, background="#ffffe0", foreground="gray30", font=("Segoe UI", 8), justify=tk.LEFT,
                         wraplength=250).grid(row=len(rows) + 2, column=0, columnspan=2, sticky="w", padx=4, pady=(0, 3))
        place_on_monitor(self.readout, event.x_root + 14, event.y_root + 18, avoid_y=self.winfo_rooty())
        show_tip_window(self.readout)

    def _hide_readout(self):
        self.delete("guide")
        if self.readout is not None:
            self.readout.destroy()
            self.readout = self.readout_text = None

    def _on_corner(self):
        return "corner" in self.gettags("current")

    def _press(self, event):
        self._hide_readout()
        if self._on_corner():
            if self.popout:
                self.popout()
            return
        bar = self._bar_at(event.x) if self.command else None
        if bar is None:
            return
        c = next(c for c in self.channels if c["index"] == bar[0])
        self.top = self._axis()
        self.drag = (bar[0], bar[1], event.x, c["black"], c["white"], True)
        self._set_hover(bar)
        self._draw()

    def _motion(self, event):
        if self.drag is None:
            return
        i, which, x0, black, white, first = self.drag
        c = next((c for c in self.channels if c["index"] == i), None)
        if c is None:
            return
        dv = round((event.x - x0) / max(self.winfo_width(), 1) * self.top * (0.1 if event.state & 0x0001 else 1))
        if which == "black":
            lo, hi = min(max(black + dv, 0), white), white
        else:
            lo, hi = black, max(min(white + dv, c["max"]), black)
        if (lo, hi) != (c["black"], c["white"]):
            self.drag = (i, which, x0, black, white, False)
            self.command(i, lo, hi, first)

    def _release(self, event):
        if self.drag is not None:
            self.drag, self.top, self.hover = None, None, None
            self._set_hover(self._bar_at(event.x))
            self._draw()

    def _draw(self):
        self.delete("all")
        self.picture = None
        W, H = self.winfo_width(), self.winfo_height()
        if W < 8 or H < 30:
            return
        plot = H - 14                                       # (the rest: the axis' end values)
        if self.channels:
            top = self._axis()
            bg = np.array([k / 257 for k in self.winfo_rgb(PAL["bg"])])
            img = np.empty((plot, W, 3))
            img[:] = bg
            edges = np.linspace(0, top, W + 1)
            rows = np.arange(plot)[::-1, None]              # (distance from the bottom)
            bars = []
            self.heights = {}
            for c in self.channels:
                rgb = np.array(c["color"]) * 255
                x_lo, x_hi = self._x(c["black"], top), self._x(c["white"], top)
                if c["bins"] is not None:
                    cum = np.concatenate(([0.0], np.cumsum(c["bins"] if c.get("draw_bins") is None else c["draw_bins"])))
                    counts = np.diff(np.interp(edges / c["width"], np.arange(len(cum)), cum))
                    logs = np.log1p(np.maximum(counts, 0))
                    if logs.max() > 0:
                        height = np.where(counts > 0, np.maximum(logs / logs.max() * plot, 1), 0)
                        self.heights[c["index"]] = height
                        fill = rows < height[None, :]
                        x = np.arange(W)
                        color = np.where(((x >= x_lo) & (x <= x_hi))[:, None], rgb, rgb * self.OUTSIDE)
                        img = np.where(fill[:, :, None], img * (1 - self.FILL) + color[None, :, :] * self.FILL, img)
                bars.append((c, x_lo, x_hi, "#%02x%02x%02x" % tuple(int(k) for k in rgb)))
            self.picture = ImageTk.PhotoImage(Image.fromarray(np.clip(img, 0, 255).astype(np.uint8)), master=self)
            self.create_image(0, 0, anchor=tk.NW, image=self.picture)
            for c, x_lo, x_hi, color in bars:
                for which, x in (("black", x_lo), ("white", x_hi)):
                    lit = self.hover == (c["index"], which)
                    self.create_line(x, 0, x, plot, fill=color, width=4 if lit else 2)
                    if lit and self.drag is not None:       # (the value being set, beside the bar, on the side with room)
                        left = x > W / 2
                        self.create_text(x - 5 if left else x + 5, 2, anchor=tk.NE if left else tk.NW, text=f"{which} {c[which]}",
                                         fill=PAL["fg"], font=("Segoe UI", 8))
            self.create_text(1, H - 1, anchor=tk.SW, text="0", fill=PAL["muted"], font=("Segoe UI", 8))
            self.create_text(W - 1, H - 1, anchor=tk.SE, text=str(int(top)), fill=PAL["muted"], font=("Segoe UI", 8))
        if self.popout:
            self.create_text(W - 2, 0, anchor=tk.NE, text=self.corner, fill=PAL["muted"], font=("Segoe UI", 11), tags=("corner",))
            self.tag_bind("corner", "<Enter>", lambda e: self.drag is None and self.configure(cursor="hand2"))
            self.tag_bind("corner", "<Leave>", lambda e: self.drag is None and self.configure(cursor=""))


class RangeSlider(tk.Canvas):
    """One slider with two handles: black level and white level (left/right, or bottom/top when vertical). Drag a handle to move it,
    drag the bar between them to shift both, click elsewhere on the track to bring the nearer handle there. Shift while dragging moves
    10x slower. Vertical: click the number above or below the track to type the white or black level (see edit). command(lo, hi) is
    called on every change made with the mouse or typed (not on set())."""

    HANDLE_W = 7
    MIN_GAP = 12             # (px: the handles are drawn at least this far apart; their values may still meet)
    NUMBER_GAP = 10          # (px, vertical: between the numbers, which are clicked to type, and the ends of the track: a handle at its end
                             # reaches half its width into it, and a press that just misses the handle still takes it, not the number)
    typing = None            # (the level being typed, in any slider: its commit function; see edit)

    def __init__(self, parent, max_value, lo, hi, color, command=None, vertical=False):
        bg = PAL["bg"]
        size = {"width": 36, "height": 200} if vertical else {"height": 36}
        super().__init__(parent, highlightthickness=0, background=bg, cursor="sb_v_double_arrow" if vertical else "sb_h_double_arrow",
                         **size)
        self.max_value, self.color, self.command, self.vertical = max_value, color, command, vertical
        self.number_h = max(16, tkfont.Font(root=self, font=("Segoe UI", 8)).metrics("linespace") + 2) if vertical else 0
        self.pad = self.number_h + self.NUMBER_GAP if vertical else 8       # (vertical: room for the values above and below the track)
        self.active = True                      # (False: drawn grey, for a channel that is switched off; it can still be moved)
        self.lo, self.hi = lo, hi
        self.drag = None
        self.bind("<Configure>", lambda e: self._draw())
        self.bind("<ButtonPress-1>", self._press)
        self.bind("<B1-Motion>", self._motion)
        self.bind("<ButtonRelease-1>", lambda e: setattr(self, "drag", None))
        if vertical:
            self.bind("<Motion>", lambda e: self.configure(cursor="xterm" if self._number_at(e) else "sb_v_double_arrow"))
            root = self._root()
            if not getattr(root, "slider_clicks_bound", False):     # (once per window: a click anywhere else ends the typing)
                root.slider_clicks_bound = True
                self.bind_all("<ButtonPress-1>", RangeSlider._click_elsewhere, add="+")

    def set(self, lo, hi):
        self.lo, self.hi = int(lo), int(hi)
        self._draw()

    def set_active(self, active):
        self.active = active
        self._draw()

    def set_color(self, color):
        self.color = color
        self._draw()

    def _dimmed(self):
        """The bar's color for a channel switched off: its own color, 60% of the way to the background (so it is still told apart)."""
        (r, g, b), (R, G, B) = self.winfo_rgb(self.color), self.winfo_rgb(PAL["bg"])
        mix = lambda a, z: int((0.4 * a + 0.6 * z) / 257)
        return "#%02x%02x%02x" % (mix(r, R), mix(g, G), mix(b, B))

    def _length(self):
        return self.winfo_height() if self.vertical else self.winfo_width()

    def _span(self):
        return max(self._length() - 2 * self.pad, 1)

    def _x(self, v):
        """Where value v is along the track (0 = the black end)."""
        return self.pad + v / self.max_value * self._span()

    def _value(self, x):
        return (x - self.pad) / self._span() * self.max_value

    def _shown(self):
        """Where the two handles are drawn along the track: at their values, but never closer than MIN_GAP (about a handle's width), as
        LAS X does, so that both can be seen and grabbed even when the values are equal; pushed apart about their middle, and kept on
        the track."""
        al, ah = self._x(self.lo), self._x(self.hi)
        a0, a1 = self.pad, self.pad + self._span()
        gap = min(self.MIN_GAP, a1 - a0)
        if ah - al < gap:
            mid = min(max((al + ah) / 2, a0 + gap / 2), a1 - gap / 2)
            al, ah = mid - gap / 2, mid + gap / 2
        return al, ah

    def _along(self, event):
        """The mouse position along the track, measured from the black end."""
        return self._length() - event.y if self.vertical else event.x

    def _pt(self, a, t):
        """Canvas point at `a` along the track and `t` across it (from the track's middle line)."""
        if self.vertical:
            return self.winfo_width() / 2 + t, self._length() - a
        return a, 24 + t

    def _draw(self):
        self.delete("all")
        hw = self.HANDLE_W
        a0, a1 = self.pad, self.pad + self._span()
        al, ah = self._shown()
        on = self.active
        p = PAL
        self.configure(background=p["bg"])
        text_color = p["slider_text"] if on else p["off_fg"]
        self.create_rectangle(*self._pt(a0, -2), *self._pt(a1, 2), fill=p["track"] if on else p["off_track"], outline="")
        self.create_rectangle(*self._pt(al, -4), *self._pt(ah, 4), fill=self.color if on else self._dimmed(),
                              outline=p["handle_line"] if on else p["off_line"])
        for a, fill in ((al, "black" if on else p["off_black"]), (ah, "white" if on else p["off_white"])):
            shape = [(-hw / 2, 9), (hw / 2, 9), (hw / 2, -5), (0, -9), (-hw / 2, -5)]       # (a pointer, across the track)
            self.create_polygon(*[c for da, t in shape for c in self._pt(a + da, t)], fill=fill,
                                outline=p["handle_line"] if on else p["off_line"])
        if self.vertical:      # (just the numbers: the white handle's above, the black handle's below)
            w, h = self.winfo_width(), self._length()
            self.create_text(w / 2, 1, anchor=tk.N, text=str(self.hi), fill=text_color, font=("Segoe UI", 8))
            self.create_text(w / 2, h - 1, anchor=tk.S, text=str(self.lo), fill=text_color, font=("Segoe UI", 8))
        else:
            self.create_text(a0, 1, anchor=tk.NW, text=f"black {self.lo}", fill=text_color)
            self.create_text(a1, 1, anchor=tk.NE, text=f"white {self.hi}", fill=text_color)

    def _number_at(self, event):
        """Vertical: "hi" for a point on the white level's number (above the track), "lo" on the black level's (below it), else None."""
        if not self.vertical:
            return None
        return "hi" if event.y < self.number_h else "lo" if event.y > self._length() - self.number_h else None

    @staticmethod
    def _click_elsewhere(event):
        """A click anywhere while a level is being typed, but in its box: the typed level is set (as Return would)."""
        commit = RangeSlider.typing
        if commit is not None and event.widget is not commit.box and not isinstance(event.widget, RangeSlider):
            commit(True)                    # (a slider's own press does this itself, before what the press does)

    def edit(self, which):
        """A box over the white ("hi") or black ("lo") level's number to type it in: Return, Tab or clicking elsewhere sets it (one step
        of Undo; kept within 0 and the maximum, and not past the other level), Escape leaves it as it was."""
        if RangeSlider.typing is not None:
            RangeSlider.typing(True)
        box = tk.Entry(self, justify=tk.CENTER, font=("Segoe UI", 8), bd=1, relief=tk.SOLID, background=PAL["field"],
                       foreground=PAL["field_fg"], insertbackground=PAL["field_fg"])
        box.insert(0, str(getattr(self, which)))
        box.select_range(0, tk.END)
        top = which == "hi"
        box.place(x=self.winfo_width() / 2, y=0 if top else self._length(), anchor=tk.N if top else tk.S, width=self.winfo_width())

        def commit(keep):
            if RangeSlider.typing is not commit:
                return
            RangeSlider.typing = None
            try:
                text = box.get().strip()
                box.destroy()
            except tk.TclError:             # (the slider is gone: another section's sliders were built)
                return
            try:
                value = round(float(text))
            except ValueError:
                return
            if keep and self.winfo_exists():
                self.before_press = (self.lo, self.hi)
                self.presses = getattr(self, "presses", 0) + 1     # (its own step of Undo, as a click)
                self._apply(which, value - getattr(self, which))
        commit.box = box
        RangeSlider.typing = commit
        box.bind("<Return>", lambda e: (commit(True), "break")[1])
        box.bind("<KP_Enter>", lambda e: (commit(True), "break")[1])
        box.bind("<Tab>", lambda e: (commit(True), "break")[1])
        box.bind("<Escape>", lambda e: (commit(False), "break")[1])
        for key in ("z", "y", "Shift-Z"):
            box.bind(f"<{SHORTCUT}-{key}>", lambda e: "break")      # (not the viewer's Undo and Redo while typing)
        box.bind("<FocusOut>", lambda e: commit(True))
        box.focus_set()

    def _press(self, event):
        if RangeSlider.typing is not None:
            RangeSlider.typing(True)
        which = self._number_at(event)
        if which:
            self.drag = None
            self.edit(which)
            return
        x = self._along(event)
        self.before_press = (self.lo, self.hi)
        self.presses = getattr(self, "presses", 0) + 1         # (the viewer makes each press one step of Undo)
        xl, xh = self._shown()          # (the handles where they are drawn, which is where they are clicked)
        reach = self.HANDLE_W
        if min(abs(x - xl), abs(x - xh)) <= reach:
            which = "hi" if abs(x - xh) < abs(x - xl) else "lo"
        elif xl < x < xh:
            which = "both"
        else:      # on the track outside the range: bring the nearer handle here
            which = "lo" if x < xl else "hi"
            self._apply(which, round(self._value(x)) - getattr(self, which))
        self.drag = (which, x, self.lo, self.hi)

    def _motion(self, event):
        if not self.drag:
            return
        which, x0, lo0, hi0 = self.drag
        dv = (self._along(event) - x0) / self._span() * self.max_value * (0.1 if event.state & 0x0001 else 1)
        self._apply(which, round(dv), lo0, hi0)

    def undo_press(self):
        """Put back the handles as they were before the last click (whose first press, of a double click, may have moved one)."""
        lo, hi = getattr(self, "before_press", (self.lo, self.hi))
        self.drag = None
        self._apply("lo", lo - self.lo)
        self._apply("hi", hi - self.hi)

    def _apply(self, which, dv, lo=None, hi=None):
        """Move handle(s) `which` by dv from (lo, hi) (default: where they are now)."""
        lo, hi, top = self.lo if lo is None else lo, self.hi if hi is None else hi, self.max_value
        if which == "both":
            dv = min(max(dv, -lo), top - hi)
            lo, hi = lo + dv, hi + dv
        elif which == "lo":
            lo = min(max(lo + dv, 0), hi)       # (black and white may meet: the image is then two-level)
        else:
            hi = max(min(hi + dv, top), lo)
        if (lo, hi) != (self.lo, self.hi):
            self.lo, self.hi = lo, hi
            self._draw()
            if self.command:
                self.command(lo, hi)


THUMB_FILES = (".npz", ".npz.tmp", ".png", ".png.tmp")     # this viewer's files in THUMB_CACHE (.tmp: one cut off mid-write; .png:
                                                             # the old kind, colored when saved: see _old_thumb_path)


def thumb_cache_size():
    """(number of thumbnails, bytes) saved in THUMB_CACHE."""
    count = size = 0
    try:
        with os.scandir(THUMB_CACHE) as it:
            for f in it:
                if f.is_file() and f.name.endswith(THUMB_FILES):
                    count += f.name.endswith((".npz", ".png"))
                    size += f.stat().st_size
    except OSError:
        pass
    return count, size


def clear_thumb_cache():
    """Delete the saved thumbnails (only this viewer's files in THUMB_CACHE): they are made again as they are needed."""
    _remove_thumb_files(THUMB_FILES)


def _remove_thumb_files(endings):
    try:
        with os.scandir(THUMB_CACHE) as it:
            names = [f.path for f in it if f.is_file() and f.name.endswith(endings)]
    except OSError:
        return
    for path in names:
        try:
            os.remove(path)
        except OSError:
            pass


def _old_thumb_path(entry, size):
    """Where an earlier version saved the thumbnail of `entry`: a colored picture, named by its contrast too. Used only when the image's
    files are online-only (so that no new one can be made without downloading them): it shows every channel, as it was then."""
    h = hashlib.sha1(f"{size}|lasx-contrast|{'|'.join(f'{c.lut}:{c.black}-{c.white}' for c in entry.channels)}".encode())
    for f in entry.all_files():
        st = os.stat(f)
        h.update(f"{os.path.normcase(f)}|{st.st_size}|{st.st_mtime_ns}".encode())
    if entry.lif_block:
        h.update(f"|{entry.lif_block}".encode())
    if entry.vsi:                    # (the scenes of a .vsi share its one file)
        h.update(f"|vsi{entry.vsi[1]}".encode())
    return os.path.join(THUMB_CACHE, h.hexdigest() + ".png")


def _thumb_cache_path(entry, size):
    """Where the thumbnail of `entry` is cached: named by its files' paths, sizes and dates (os.stat only: no download). What is saved
    is each channel's small grey picture (see thumb_arrays): contrast, colors and channel switches are applied when it is shown, so
    they don't change it."""
    h = hashlib.sha1(f"{size}|channels-1".encode())     # (the second part changes whenever thumbnails are saved differently)
    if any(c.max_value > 4095 for c in entry.channels):  # (an image of more than 12 bits: those saved before 2026-11-24 used the
        h.update(b"|gamma-by-depth")                     # 12-bit gamma for its pyramid, too bright; see xlef_pyramids.gamma_for)
    if all(c.max_value <= 255 for c in entry.channels):  # (an 8-bit image: those saved before 2026-11-30 undid a gamma LAS X's levels
        h.update(b"|8-bit-linear")                       # of it don't have, too dark)
    measured = sorted({xlef_pyramids.MEASURED[c.max_value] for c in entry.channels if c.max_value in xlef_pyramids.MEASURED})
    if measured and not pyramid_made_here(entry):        # (its pyramid decoded with a gamma measured here: see measure_pyramid_gamma)
        h.update(("|measured-gamma" + ",".join(f"{g:.3f}" for g in measured)).encode())
    for f in entry.all_files():
        try:
            st = os.stat(f)
            h.update(f"{os.path.normcase(f)}|{st.st_size}|{st.st_mtime_ns}".encode())
        except FileNotFoundError:        # (only its metadata and pyramid were copied: the thumbnail comes from the pyramid, and is
            h.update(f"{os.path.normcase(f)}|missing".encode())     # made again if the file comes back)
    if entry.lif_block:              # (the images of a .lif share its one file)
        h.update(f"|{entry.lif_block}".encode())
    if entry.vsi:                    # (and the scenes of a .vsi)
        h.update(f"|vsi{entry.vsi[1]}".encode())
    made = [c.derived["recipe"] for c in entry.channels if c.derived is not None and "recipe" in c.derived]
    if made:                         # (channels that no file is written for)
        h.update(json.dumps(made, sort_keys=True).encode())
    return os.path.join(THUMB_CACHE, h.hexdigest() + ".npz")


PYRAMID_GAMMA = xlef_pyramids.GAMMA     # LAS X's 8-bit pyramid levels of a 12-bit image: level = 255 * (original / max) ** (1 / 1.8)
                         # (measured 2026-10-29: fit 1.804, median error 4.6 of 4095 over 6 sections x 4 channels, LAS X 1.15). A 16-bit
                         # image's levels have a gamma of their own (2.48): see xlef_pyramids.gamma_for, which says which.


def pyramid_made_here(entry):
    """True if `entry`'s pyramid was made by Make pyramids or Save as .xlef of a .czi (in <name>_pyramid/Pyramid/Metadata beside the experiment), not by LAS X: the
    two encode an 8-bit image's levels differently (see xlef_pyramids.gamma_for). From its path alone (nothing is read)."""
    path = getattr(entry, "pyramid", None) if entry is not None else None
    if not path:
        return False
    meta = os.path.dirname(path)
    pyr = os.path.dirname(meta)
    return (os.path.basename(meta).lower() == "metadata" and os.path.basename(pyr).lower() == "pyramid"
            and os.path.basename(os.path.dirname(pyr)).lower().endswith(xlef_pyramids.SUFFIX.lower()))


def pyramid_lut(max_value, entry=None):
    """The image's own value (0..max_value) for each of a pyramid level's 256 values, undoing the levels' gamma for that bit depth (and
    for who made them: `entry`, the image, see pyramid_made_here)."""
    gamma = xlef_pyramids.gamma_for(max_value, pyramid_made_here(entry))
    return np.round(max_value * (np.arange(256) / 255) ** gamma).astype(np.uint16)


def pyramid_to_original(small, max_value, entry=None):
    """A pyramid level's 8-bit values as the image's own values (0..max_value), undoing the levels' gamma (see pyramid_lut). (Of a channel worked
    out from others, they are the image's own already: see MadePlane.)"""
    if small.dtype != np.uint8:
        return small
    return pyramid_lut(max_value, entry)[small]


_PYRAMID_LEVELS = {}      # normcase(.xlif path) -> its ImageEntry (None: no such file)


def _channel_number(k):
    """Sort key of a WideFieldChannelInfo's Channel ("2000", "2001", ...)."""
    return int(k) if (k or "").isdigit() else 1 << 30


def las_x_settings(element):
    """LAS X's settings of an image, in the order of its list of them (LDM_Block_Sequential_List: the order the channels'
    SequentialSettingIndex counts in): the WideFieldChannelInfo of each (None for one without), less the autofocus setting LAS X adds
    at the end. And a warning (None if none): each setting's Channel number is 2000 + its place in the list in every file seen so far,
    and a file numbered otherwise may be one whose settings this viewer reads wrongly. Without such a list (overview scans, colour
    scans), the infos in the order of their numbers instead, the first of each (LAS X lists the active one first, again)."""
    lists = list(element.iter("LDM_Block_Sequential_List"))
    if not lists:
        infos = {}
        for info in element.iter("WideFieldChannelInfo"):
            infos.setdefault(info.get("Channel"), info)
        return [infos[c] for c in sorted(infos, key=_channel_number)], None
    out = []
    for d in lists[0].findall("ATLCameraSettingDefinition"):
        cfg = d.find("WideFieldChannelConfigurator")
        if cfg is not None and cfg.get("ThisIsHSAutofocusInstance") == "1":
            continue
        out.append(next(d.iter("WideFieldChannelInfo"), None))
    odd = [(k, info.get("Channel")) for k, info in enumerate(out) if info is not None and info.get("Channel") != str(2000 + k)]
    warning = None
    if odd:
        k, number = odd[0]
        warning = (f"LAS X numbered this image's settings in an unusual way (setting {k + 1} in its list is numbered {number}, not "
                   f"{2000 + k}). The channels' names, dyes and settings are taken from the settings' order in the list, which "
                   f"may not be right for this file: check them against LAS X's Properties.")
    return out, warning


def channel_light(element, info, top):
    """How bright a setting (WideFieldChannelInfo) makes the same tissue: (its LED's intensity x exposure time x camera gain, (the LED's
    wavelength, objective, binning, the largest pixel value)); only channels alike in the latter can be compared. None if the file doesn't
    say, or more than one LED was on. A MICA has a camera for each LED, in the same order, and lists the settings of all four. Gain is a
    factor, not in dB: the MICA's largest is 5.0117, which is 14 dB, and all are multiples of 1/256."""
    try:
        on = [k for k in range(int(info.get("ILLEDMaxWavelengths") or info.get("ILLEDMaxUsedChannels") or 0))
              if info.get(f"ILLEDActiveState{k}") == "1" and float(info.get(f"ILLEDIntensity{k}") or 0) > 0]
        cams = list(info.iter("IndividualCameraInfo"))
        if len(on) != 1 or not cams or len(cams) > 1 and on[0] >= len(cams):
            return None
        cam = cams[on[0]] if len(cams) > 1 else cams[0]
        light = float(info.get(f"ILLEDIntensity{on[0]}")) * float(cam.get("ExposureTime")) * float(cam.get("Gain"))
    except (TypeError, ValueError):
        return None
    objective = next((c.get("ObjectiveName") for c in element.iter("ATLCameraSettingDefinition") if c.get("ObjectiveName")), None)
    binning = next((c.get("Binning") for c in element.iter("CameraFormat") if c.get("Binning")), None)
    return (light, (info.get(f"ILLEDWavelength{on[0]}"), objective, binning, top)) if 0 < light < float("inf") else None


def channel_settings(descs):
    """Which of LAS X's settings each channel (ChannelDescription) was taken with: its SequentialSettingIndex (0 for the first
    setting). Setting k's name, dye, light and exposure are the k-th (WideFieldChannelInfo Channel 2000 + k, the k-th dye in the dye
    list). None when not every channel says, or they don't make sense: then channel k is taken to be setting k."""
    out = []
    for cd in descs:
        v = next((p.findtext("Value") for p in cd.iter("ChannelProperty") if p.findtext("Key") == "SequentialSettingIndex"), None)
        try:
            out.append(int(v))
        except (TypeError, ValueError):
            return None
    if not out or min(out) < 0 or len(set(out)) != len(out):
        return None
    return out


def _pyramid_entry(path):
    """A pyramid level's .xlif, read once and then remembered: opening an image, its quick picture, its thumbnail and the background
    loader each walk the levels, and on a network drive each read is a round trip to the server. (LAS X's levels don't change.)"""
    key = os.path.normcase(path)
    if key not in _PYRAMID_LEVELS:
        _PYRAMID_LEVELS[key] = load_entry(path) if os.path.isfile(path) else None
    return _PYRAMID_LEVELS[key]


def _level_of(entry, path, k):
    """Level k (from 0) of `entry`'s pyramid, `path` its .xlif: as LAS X made it (see _pyramid_entry), with the reduced copies of the
    channels made in this viewer, which that .xlif doesn't list, as its last channels. (A pyramid made by Make pyramids after they
    were has them already.)"""
    level = _pyramid_entry(path)
    if not isinstance(level, ImageEntry) or level.problem or len(level.channels) >= len(entry.channels):
        return level
    more = entry.channels[len(level.channels):]
    if any(c.derived is None for c in more):
        return level
    files = [c.derived["levels"].get(k, {}) for c in more]
    recipes = [c.derived.get("recipe") for c in more]
    key = (os.path.normcase(path), json.dumps(recipes), tuple(tuple(sorted(f.items())) for f in files))
    if key not in _PYRAMID_LEVELS:
        full = copy.copy(level)
        full.channels, full.files, full.pages = list(level.channels), dict(level.files), dict(level.pages)
        image = types.SimpleNamespace(pyramid=entry.pyramid, tops=[c.max_value for c in entry.own_channels])
        for c, f, r in zip(more, files, recipes):
            i = len(full.channels)
            if r is not None:
                f = {z: full.files.get((z, _first_own(r))) for z in range(level.nz)}
                full.pages.update({(z, i): MadePlane(full, r, z, max(1, round(entry.width / level.width)), image) for z in f})
            full.files.update({(z, i): p for z, p in f.items() if p})
            full.channels.append(c)
        _PYRAMID_LEVELS[key] = full
    return _PYRAMID_LEVELS[key]


def measure_pyramid_gamma(img, side=768):
    """LAS X's pyramid gamma for this image's bit depth, measured: a patch of its largest pyramid level that is on this computer
    against the full-resolution pixels under it (side x side of them, about 1 MB a channel; more for a smaller level, for enough of its
    pixels; where the picture has the widest range of brightness, as the smallest level shows it), fitted by xlef_pyramids.fit_gamma. Twice the gamma was assumed for a bit depth it had not been measured for, and
    was wrong (16-bit: 2-4x too bright zoomed out; 8-bit: up to 14x too dark), hence this check (see XlefViewer._check_pyramid_gamma).
    Reads only files that are on this computer (nothing is downloaded), and only plain TIFFs (row by row). Returns {"gamma", "error",
    "blocks", "channel"}, or None if this image can't tell (no LAS X pyramid, files online-only or compressed, too little signal)."""
    e = img.entry
    if not e.pyramid or pyramid_made_here(e) or e.vsi or e.lif_block:
        return None
    here, path = [], e.pyramid          # (the levels whose files are all on this computer, largest first)
    for k in range(12):
        if not path or not os.path.isfile(path) or is_online_only(path):
            break
        lv = _level_of(e, path, k)
        if not isinstance(lv, ImageEntry) or lv.problem or len(lv.channels) != len(e.channels) or not lv.width:
            break
        if all(lv.files.get((0, c)) and os.path.isfile(lv.files[(0, c)]) and not is_online_only(lv.files[(0, c)])
               for c in range(len(e.channels))):
            here.append(lv)
        path = lv.pyramid
    if not here or here[0].width * 32 < e.width:        # (to 1/32: smaller, a patch would need too much of the image read)
        return None
    level = here[0]
    small = here[-1]                    # (the smallest: where in the picture to measure)
    s = round(e.width / level.width)
    if s < 2 or abs(level.width * s - e.width) > s or abs(level.height * s - e.height) > s:
        return None
    side = min(max(side, 96 * s), e.width, e.height) // s * s
    top = max(c.max_value for c in e.channels)
    best = None
    for c in range(len(e.own_channels)):
        full, lev = e.files.get((0, c)), level.files.get((0, c))
        if not full or not lev or not os.path.isfile(full) or not os.path.isfile(lev) or is_online_only(full) or is_online_only(lev):
            continue
        if raw_layout(full, e.pages.get((0, c)), (e.height, e.width)) is None:
            continue
        if raw_layout(lev, level.pages.get((0, c)), (level.height, level.width)) is None:
            continue
        # where: the tile of the smallest level with the widest spread of brightness, neither black nor saturated
        x0 = y0 = 0
        score = 0.0
        if True:
            try:
                a = read_whole(small.files[(0, c)], small.pages.get((0, c)) or 0)
                while a.ndim > 2:
                    a = a[0]
                f = a.shape[1] / e.width
                t = max(4, int(side * f))
                for ty in range(0, a.shape[0] - t + 1, t // 2):
                    for tx in range(0, a.shape[1] - t + 1, t // 2):
                        tile = a[ty:ty + t, tx:tx + t].astype(np.float32)
                        mid = ((tile >= 3) & (tile <= 252)).mean()
                        sc = float(tile.std()) * mid
                        if sc > score:
                            score, x0, y0 = sc, int(tx / f), int(ty / f)
            except Exception:
                pass
        if best is None or score > best[0]:
            best = (score, c, x0, y0)
    if best is None:
        return None
    _, c, x0, y0 = best
    x0 = min(max(0, x0 // s * s), (e.width - side) // s * s)
    y0 = min(max(0, y0 // s * s), (e.height - side) // s * s)
    full_reader = _RowReader(e.files[(0, c)], *raw_layout(e.files[(0, c)], e.pages.get((0, c)), (e.height, e.width))[:2], e.width,
                             raw_layout(e.files[(0, c)], e.pages.get((0, c)), (e.height, e.width))[2])
    lay = raw_layout(level.files[(0, c)], level.pages.get((0, c)), (level.height, level.width))
    level_reader = _RowReader(level.files[(0, c)], lay[0], lay[1], level.width, lay[2])
    try:
        rows = np.stack([full_reader.row(y0 + r, x0, side, 1) for r in range(side)]).astype(np.float64)
        n = side // s
        means = rows.reshape(n, s, n, s).mean(axis=(1, 3))
        small_rows = np.stack([level_reader.row(y0 // s + r, x0 // s, n, 1) for r in range(n)])
    finally:
        full_reader.close()
        level_reader.close()
    if small_rows.dtype != np.uint8:
        return None
    got = xlef_pyramids.fit_gamma(small_rows, means, top)
    if got is None:
        return None
    return {"gamma": got[0], "error": got[1], "blocks": got[2], "channel": c}


DAMAGED_LEVELS = set()   # (normcase) pyramid files found to be damaged (see pyramid_check): pyramid_level leaves their levels out


def pyramid_damaged(level):
    return bool(DAMAGED_LEVELS) and any(os.path.normcase(f) in DAMAGED_LEVELS for f in level.files.values() if f)


def pyramid_level(entry, size):
    """The smallest level of LAS X's pyramid (reduced 8-bit copies, _pmd_0 = 1/2 size, _pmd_1 = 1/4, ...) that is still at least `size`
    on its longest side, as an ImageEntry, or None if there is no pyramid. Reads only the levels' small .xlif files. Not one with a file
    known to be damaged: then the next larger (or, if there is none, the next smaller)."""
    best, path = None, entry.pyramid
    for k in range(16):
        if not path:
            break
        level = _level_of(entry, path, k)
        if not isinstance(level, ImageEntry) or level.problem or len(level.channels) != len(entry.channels):
            break
        if best is not None and max(level.width, level.height) < size:
            break
        best, path = best if pyramid_damaged(level) else level, level.pyramid
    return best


def _thumb_source(entry, size):
    """What to make the thumbnail from: the pyramid level for `size` when its files can be read without asking (on this computer, or
    online-only but small: see needs_asking_all), else the image itself if its files can; (None, "cloud") when neither can."""
    for source in (pyramid_level(entry, size), entry):
        if source is None or not source.files:
            continue
        files = [source.files.get((0, c)) for c in range(len(source.channels))]
        if not needs_asking_all(files):
            return source, files
    return None, "cloud"


def _shrink(a, size):
    """A channel's array shrunk to fit `size` (longest side; smoothly: bilinear), keeping its type (uint8 or uint16)."""
    h, w = a.shape
    scale = size / max(h, w)
    if scale >= 1:
        return np.ascontiguousarray(a)
    small = Image.fromarray(a.astype(np.float32)).resize((max(1, round(w * scale)), max(1, round(h * scale))), Image.BILINEAR)
    out = np.rint(np.asarray(small))
    kind = a.dtype if a.dtype in (np.uint8, np.uint16) else np.dtype(np.uint16)
    return np.clip(out, 0, np.iinfo(kind).max).astype(kind)


def thumb_arrays(entry, size=THUMB_SIZE, preview=None):
    """(each channel's small array, at most `size` on its longest side, "ok"), or (None, "cloud") when the files are online-only (they are
    NOT read), or (None, "none"). Saved in THUMB_CACHE, and read from there next time.
    Made from the image's preview if it is in memory (`preview`: each channel's array of layer 0, at any step: nothing is read), else
    from the smallest fitting level of LAS X's pyramid if there is one (a few KB per channel), else from every n-th row and column
    of the image itself."""
    if entry.problem or not entry.files or not entry.width:
        return None, "none"
    n = len(entry.channels)
    try:
        cache = _thumb_cache_path(entry, size)
        if os.path.isfile(cache):
            try:
                with open(cache, "rb") as fh, np.load(fh) as z:  # (the file opened here: so that it is closed, and can be deleted,
                    arrays = [z[f"c{c}"] for c in range(n)]       # even when np.load fails on it)
                return arrays, "ok"
            except Exception:                                   # (a broken one, e.g. cut short (zipfile.BadZipFile): deleted and made again)
                try:
                    os.remove(cache)
                except OSError:
                    pass
        if preview is not None and all(a is not None for a in preview) and max(preview[0].shape) >= size:
            source, files = None, None
        else:
            source, files = _thumb_source(entry, size)
            if source is None:
                return None, files
    except (OSError, ET.ParseError):
        return None, "none"
    arrays = []
    if source is None:
        step = max(1, max(preview[0].shape) // size)
        arrays = [np.ascontiguousarray(a[::step, ::step]) for a in preview]
    else:
        step = max(1, max(source.width, source.height) // size)       # (rounded down: _shrink below makes it exactly `size`)
    for c, f in enumerate(files or []):
        if f is None:
            arrays.append(None)
            continue
        page = source.pages.get((0, c))                         # (one of an OME-TIFF's pages, a .lof's channel, or None)
        if isinstance(page, MadePlane) and all(arrays[k] is not None for k in page.parts()):       # (from the channels before it)
            arrays.append(page.combine(arrays.__getitem__, step * page.step))
            continue
        if entry.vsi:                                           # (from its smallest pyramid level that is large enough)
            arrays.append(vsi_reader.overview(*entry.vsi, c, 0, entry.width, entry.height, vsi_reader.pow2_below(step)))
            continue
        small = read_plain_rows(f, step, page=page)             # (several rows at once)
        if small is None:
            try:
                a = memmap_plane(f, page)
            except (ValueError, OSError):
                if os.path.getsize(f) > THUMB_MAX_READ:
                    return None, "none"
                a = read_whole(f, page or 0)
            while a.ndim > 2:
                a = a[0]
            small = np.ascontiguousarray(a[::step, ::step])
            del a
        if source is not entry and small.dtype == np.uint8:      # a pyramid level: back to the image's own values
            small = pyramid_to_original(small, entry.channels[len(arrays)].max_value, entry)
        arrays.append(small)
    shape = next((a.shape for a in arrays if a is not None), None)
    if shape is None or len(arrays) != n:
        return None, "none"
    arrays = [_shrink(a if a is not None else np.zeros(shape, np.uint16), size) for a in arrays]
    try:
        os.makedirs(THUMB_CACHE, exist_ok=True)
        tmp = cache + ".tmp"                    # (written whole first, then renamed: an exit mid-write leaves no broken thumbnail)
        with open(tmp, "wb") as out:
            np.savez_compressed(out, **{f"c{c}": a for c, a in enumerate(arrays)})
        os.replace(tmp, cache)
    except OSError:
        pass
    return arrays, "ok"


def make_thumbnail(entry, size=THUMB_SIZE, preview=None, shown=None):
    """(PIL image, "ok"), or (None, "cloud") / (None, "none"): see thumb_arrays, whose channels are colored and mixed here with the image's
    contrast (LAS X's, or as changed in the viewer) and colors, as the main view shows it. shown: None (every channel), or per channel
    whether it is drawn: the viewer's channel switches, for images of the same channels as the one on show (see XlefViewer._thumb_shown)."""
    arrays, state = thumb_arrays(entry, size, preview)
    if arrays is None and state == "cloud":
        try:
            return Image.open(_old_thumb_path(entry, size)).convert("RGB"), "ok"
        except Exception:                       # (none saved by an earlier version, or broken)
            pass
    if arrays is None:
        return None, state
    luts = make_luts(entry.channels, [{"on": shown is None or shown[c], "lo": ch.black, "hi": ch.white} for c, ch in enumerate(entry.channels)])
    return Image.fromarray(composite(arrays, luts)), "ok"


SLIDE_HEIGHT = 260       # the slide overview's height above the list, screen pixels


class SlideOverview(ttk.Frame):
    """The slide (LAS X's "Sample Overview" image) with the outline of each image of the experiment on it, the open one highlighted;
    clicking an outline calls on_click(item), and resting the pointer on one shows name_of(item) beside it. Images are placed by their
    stage positions: an image's position and the overview's are both of their CENTRES, in stage um (worked out on Tyler's BF567 slide:
    the outlines then sit on the tissue)."""

    def __init__(self, parent, on_click, name_of=str):
        super().__init__(parent)
        self.on_click, self.name_of = on_click, name_of
        self.tip = None           # (the name's note while the pointer is on an outline: [window, label, item])
        self.canvas = tk.Canvas(self, height=SLIDE_HEIGHT, background="#202020", highlightthickness=0)
        self.canvas.keep_colors = True        # (dark in both themes, like LAS X's)
        self.title = ttk.Label(self, font=("Segoe UI", 9, "bold"))       # (which overview it is, when there are several: see set_title)
        self.canvas.pack(fill=tk.X)
        self.canvas.bind("<Configure>", lambda e: self.title.configure(wraplength=max(e.width - 4, 60)), add="+")
        self.extent = None        # (left, top, width, height) of the overview on the stage, um
        self.boxes = []           # (item, (x0, y0, x1, y1) stage um)
        self.picture = None       # PIL image of the slide
        self.photo = None
        self.current = None
        self.canvas.bind("<Configure>", lambda e: self.draw(), add="+")
        self.canvas.bind("<ButtonPress-1>", self._click)
        self.canvas.bind("<Motion>", self._hover)
        self.canvas.bind("<Leave>", lambda e: self._hide_tip())

    def set_slide(self, extent, boxes):
        self.extent, self.boxes, self.picture, self.current = extent, boxes, None, None
        self._hide_tip()
        self.draw()

    def set_title(self, text):
        """The overview's name, above it ("": none)."""
        if text == self.title.cget("text") and bool(text) == bool(self.title.winfo_manager()):
            return
        self.title.configure(text=text)
        if text:
            self.title.pack(fill=tk.X, pady=(0, 2), before=self.canvas)
        else:
            self.title.pack_forget()

    def set_picture(self, image):
        self.picture = image
        self.draw()

    def set_current(self, item):
        self.current = item
        self.draw()

    def _transform(self):
        """(scale, offset x, offset y): canvas = offset + scale * (stage um - overview corner)."""
        cw, ch = max(self.canvas.winfo_width(), 1), max(self.canvas.winfo_height(), 1)
        _, _, w, h = self.extent
        k = min((cw - 8) / w, (ch - 8) / h)
        return k, (cw - k * w) / 2, (ch - k * h) / 2

    def draw(self):
        c = self.canvas
        c.delete("all")
        if not self.extent:
            return
        k, ox, oy = self._transform()
        left, top, w, h = self.extent
        if self.picture is not None:
            size = (max(1, round(k * w)), max(1, round(k * h)))
            self.photo = ImageTk.PhotoImage(self.picture.resize(size, Image.BILINEAR), master=c)
            c.create_image(ox, oy, anchor=tk.NW, image=self.photo)
        else:
            c.create_rectangle(ox, oy, ox + k * w, oy + k * h, outline="#666")
            c.create_text(ox + k * w / 2, oy + k * h / 2, text="slide\n(loading or\nonline-only)", fill="#888", justify=tk.CENTER)
        for item, (x0, y0, x1, y1) in self.boxes:          # (the open one last, on top)
            if item != self.current:
                c.create_rectangle(ox + k * (x0 - left), oy + k * (y0 - top), ox + k * (x1 - left), oy + k * (y1 - top),
                                   outline="#e0b030", width=1, tags=("box", f"i:{item}"))
        for item, (x0, y0, x1, y1) in self.boxes:
            if item == self.current:
                c.create_rectangle(ox + k * (x0 - left), oy + k * (y0 - top), ox + k * (x1 - left), oy + k * (y1 - top),
                                   outline="#ff3030", width=3, tags=("box", f"i:{item}"))

    def _item_at(self, event):
        """The image whose outline the pointer is in (overlapping outlines: the one whose centre is nearest), or None."""
        if not self.extent:
            return None
        k, ox, oy = self._transform()
        left, top, _, _ = self.extent
        x, y = left + (event.x - ox) / k, top + (event.y - oy) / k
        hits = [(abs((x0 + x1) / 2 - x) + abs((y0 + y1) / 2 - y), item) for item, (x0, y0, x1, y1) in self.boxes
                if x0 <= x <= x1 and y0 <= y <= y1]
        return min(hits)[1] if hits else None

    def _click(self, event):
        item = self._item_at(event)
        if item is not None:
            self._hide_tip()
            self.on_click(item)

    def _hover(self, event):
        """The pointer on an outline: the section's name beside the pointer (and a hand: a click opens it)."""
        item = self._item_at(event)
        self.canvas.configure(cursor="hand2" if item is not None else "")
        if item is None:
            self._hide_tip()
            return
        if self.tip is None:
            self.tip = PointerTip(self.canvas)
        self.tip.show(self.name_of(item), event.x_root, event.y_root)

    def _hide_tip(self):
        if self.tip is not None:
            self.tip.hide()
            self.tip = None


class PointerTip:
    """A small note beside the pointer that follows it (for things that aren't widgets of their own: outlines on the slide, a cloud
    after a name in the list); show() moves it and sets its text, hide() removes it."""

    def __init__(self, widget):
        self.win = tip_window(widget)                       # (not Tk's frameless pop-up: see tooltip.tip_window)
        self.label = tk.Label(self.win, background="#ffffe0", foreground="black", relief=tk.SOLID, borderwidth=1, padx=4, pady=2,
                              justify=tk.LEFT, wraplength=360)
        self.label.pack()
        self.text = None

    def show(self, text, x_root, y_root):
        if text != self.text:
            self.label.configure(text=text)
            self.text = text
        place_on_monitor(self.win, x_root + 14, y_root + 16, avoid_y=y_root)        # (kept on the pointer's monitor)
        show_tip_window(self.win)

    def hide(self):
        self.win.destroy()


def is_overview(e):
    """LAS X's scan of the whole slide ("Sample Overview"), placed on the stage."""
    return "overview" in e.name.lower() and bool(e.stage_um and e.width and e.pixel_um)


def _stage_box(e):
    """An image's (left, top, right, bottom) on the stage, um."""
    w, h = e.width * e.pixel_um, e.height * e.pixel_um
    return e.stage_um[0] - w / 2, e.stage_um[1] - h / 2, e.stage_um[0] + w / 2, e.stage_um[1] + h / 2


BY_PROJECT = "project:"      # (ImageEntry.slide_of of an image known only by the project it was scanned in: this, then its name)


def link_slides(entries, name=""):
    """The experiment `name` was read: which overview each of its images is on (its slide_of: that
    overview's id). One brought from another experiment says so in its file (slide_mark). The others are on an overview that wasn't
    brought here: the experiment's own. If it has several, the last one taken before the image, of those the image lies on (stage
    positions alone can't tell: those of all slides are alike). If it has one, but its images were scanned in different projects (scanned_in:
    they were brought together before slide_mark was written), it is that of one project only: the one the experiment is named after,
    else the one whose images were taken soonest after it, else the one of most of them; the others are known by their project's name, for when that one's overview is brought too (see on_slide)."""
    overviews = [e for e in entries if is_overview(e)]
    for e in overviews:
        e.slide_of = (e.slide_mark or getattr(e, "ref_uuid", "") or e.xlif_path).lower()
    own = sorted((e for e in overviews if not e.slide_mark), key=lambda e: -e.width * e.height * e.pixel_um ** 2)       # (the largest first)
    rest = [e for e in entries if not is_overview(e) and not e.slide_mark]
    projects = collections.Counter(e.scanned_in for e in rest if e.scanned_in)
    main = next((p for p in sorted(projects, key=len, reverse=True) if name.lower().startswith(p)), None)
    if main is None and len(projects) > 1 and own and own[0].acquired:
        first = {p: min((e.acquired for e in rest if e.scanned_in == p and e.acquired), default=0) for p in projects}
        main = min((p for p in first if first[p] >= own[0].acquired), key=first.get, default=None)
    main = main or next((p for p, _ in projects.most_common(1)), None)
    for e in entries:
        if not is_overview(e) and e.slide_mark:
            e.slide_of = None if e.slide_mark == NO_SLIDE else e.slide_mark.lower()
    for e in rest:
        on = own[0] if own and (len(own) > 1 or e.scanned_in in (None, main)) else None
        if len(own) > 1 and e.stage_um:
            under = [o for o in own if _stage_box(o)[0] <= e.stage_um[0] <= _stage_box(o)[2] and _stage_box(o)[1] <= e.stage_um[1] <= _stage_box(o)[3]]
            before = [o for o in under if e.acquired and o.acquired and o.acquired <= e.acquired]
            on = max(before, key=lambda o: o.acquired) if before else (under or own)[0]
        e.slide_of = on.slide_of if on is not None else BY_PROJECT + e.scanned_in if e.scanned_in else None
    for o in own:                       # (an overview's own file doesn't say its project: that of the images on it does)
        on_it = collections.Counter(e.scanned_in for e in rest if e.scanned_in and e.slide_of == o.slide_of)
        o.scanned_in = o.scanned_in or next((p for p, _ in on_it.most_common(1)), None)


def on_slide(e, ov):
    """Is image `e` on the overview `ov`? (See link_slides.)"""
    return e.slide_of is not None and (e.slide_of == ov.slide_of or bool(ov.scanned_in) and e.slide_of == BY_PROJECT + ov.scanned_in)


def slide_layout(entries, ov):
    """For the slide overview `ov`: (its extent (left, top, width, height) in stage um, [(item, box in stage um)] of the images on it).
    `entries` is {item: ImageEntry}."""
    x0, y0, x1, y1 = _stage_box(ov)
    return (x0, y0, x1 - x0, y1 - y0), [(i, _stage_box(e)) for i, e in entries.items()
                                       if on_slide(e, ov) and not is_overview(e) and e.stage_um and e.width and e.pixel_um]


def turned(image, quarters):
    """A PIL image turned `quarters` quarter turns clockwise."""
    q = int(quarters) % 4
    return image.transpose((Image.ROTATE_270, Image.ROTATE_180, Image.ROTATE_90)[q - 1]) if q else image


class ThumbGrid(ttk.Frame):
    """The images as a grid of thumbnails (folders as headings), in the order of the list. Clicking one calls on_click(item); the arrow keys
    move through them. Thumbnails arrive later, with set_thumb()."""

    GAP, NAME_H = 8, 30

    def __init__(self, parent, on_click, size=THUMB_SIZE, on_menu=None, on_drop=None, name_tip=None, mark_text=None, orient=None,
                 overlay=None):
        super().__init__(parent)
        self.on_click, self.size, self.on_menu, self.on_drop = on_click, size, on_menu, on_drop
        # (overlay: None, or (key(item), draw(item, PIL image) -> PIL image): what is drawn over an image's thumbnail (its annotations),
        # before it is turned as the view shows it; key: None for nothing, else a value that changes whenever the drawing would)
        self.overlay = overlay
        # (orient(item): (mirrored left-right, mirrored top-bottom, badge text) for an image's thumbnail, as the view shows it: see
        # XlefViewer._thumb_orient; the thumbnails themselves are made, and saved, as the image is)
        self.orient = orient
        self.drawn_orient = {}    # item -> the orient() its picture was last drawn with
        self.name_tip, self.tip = name_tip, None     # (name_tip(item): the note on an image's tile or a heading (its list item), or None)
        self.mark_text = mark_text    # (mark_text(item): the red mark after its name or heading, "*", "!" or "", as in the list: see place_unsaved_marks)
        self.press = None         # (a thumbnail pressed: (item, x, y, dragging yet); dropped on another: on_drop(item, target, after))
        self.canvas = tk.Canvas(self, highlightthickness=0, background=PAL["grid"], takefocus=True)
        sb = ttk.Scrollbar(self, orient=tk.VERTICAL, command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=sb.set)
        self.canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        sb.pack(side=tk.RIGHT, fill=tk.Y)
        self.rows = []            # ("project", name, its list item), ("folder", name, its list item), ("image", item, name, tag), or
                                  # ("loading", text, its project's list item): a tile with `text`, under a project still being read
        self.thumbs = {}          # item -> (PhotoImage or None, state, PIL image or None, the _look() the PhotoImage was made with)
        self.dimmed = set()       # items whose names are dimmed (nothing of the image in memory yet: see set_dimmed)
        self.selected = None
        self.marked = set()       # several selected together (see set_marked)
        self.alone = None         # (one of them pressed: selected alone when let go, if it isn't dragged)
        self.cols = 1
        self.tile_y = {}          # item -> y of its tile
        self.canvas.bind("<Configure>", lambda e: self.layout())
        self.canvas.bind("<ButtonPress-1>", self._click)
        self.canvas.bind("<B1-Motion>", self._drag)
        self.canvas.bind("<ButtonRelease-1>", self._release)
        for ev in RIGHT_CLICKS:
            self.canvas.bind(ev, self._menu)
        self.canvas.bind("<Motion>", self._motion)
        self.canvas.bind("<Leave>", lambda e: self._hide_tip())
        self.canvas.bind("<MouseWheel>", lambda e: self.canvas.yview_scroll(-round(wheel_notches(e.delta)), "units"))
        for key, d in (("Left", -1), ("Right", 1), ("Up", "-row"), ("Down", "row")):
            self.canvas.bind(f"<{key}>", lambda e, d=d: self._step(d))

    def _name_color(self, item, tag):
        dim = item in self.dimmed
        return (PAL["bad"] if tag == "bad" else PAL["link_dim" if dim else "link"] if tag == "cloud"
                else PAL["dim"] if dim else PAL["tile_text"])

    def set_dimmed(self, item, dim):
        """Dim an image's name (as in the list, while nothing of it is in memory), or not."""
        if (item in self.dimmed) == dim:
            return
        (self.dimmed.add if dim else self.dimmed.discard)(item)
        tag = next((r[3] for r in self.rows if r[0] == "image" and r[1] == item), None)
        if tag is not None:
            self.canvas.itemconfigure(f"name:{item}", fill=self._name_color(item, tag))

    def _motion(self, event):
        """The pointer on an image's tile, or on a project's or folder's heading: its note (see name_tip) beside the pointer."""
        c = self.canvas
        x, y = c.canvasx(event.x), c.canvasy(event.y)
        text = None
        if self.name_tip is not None and self.press is None:
            for obj in c.find_overlapping(x - 1, y - 1, x + 1, y + 1):
                item = next((t.split(":", 1)[1] for t in c.gettags(obj) if t.startswith(("i:", "proj:", "fold:"))), None)
                if item is not None:
                    text = self.name_tip(item)
                    break
        if text is None:
            self._hide_tip()
            return
        if self.tip is None:
            self.tip = PointerTip(c)
        self.tip.show(text, event.x_root, event.y_root)

    def _hide_tip(self):
        if self.tip is not None:
            self.tip.hide()
            self.tip = None

    def set_items(self, rows, message="", keep=False):
        """The rows to show; `message` is shown instead when there are none (e.g. "Loading..."). keep: the thumbnails (and selection)
        of images still among them stay."""
        items = {r[1] for r in rows if r[0] == "image"}
        thumbs = {i: t for i, t in self.thumbs.items() if i in items} if keep else {}
        selected = self.selected if keep and self.selected in items else None
        progress = {i: p for i, p in getattr(self, "progress", {}).items() if i in items} if keep else {}
        self.rows, self.thumbs, self.selected, self.message, self.progress = rows, thumbs, selected, message, progress
        if not keep:
            self.canvas.yview_moveto(0)
        self.layout()

    def set_progress(self, item, fraction, color="#3a8fff"):
        """A thin bar along the bottom of the item's tile, as under its name in the list: blue while its preview is read, white while
        its full resolution is downloaded (fraction None: no bar)."""
        new = None if fraction is None else (fraction, color)
        if self.progress.get(item) == new:
            return
        if new is None:
            self.progress.pop(item, None)
        else:
            self.progress[item] = new
        self._draw_progress(item)

    def _draw_progress(self, item):
        c = self.canvas
        c.delete(f"prog:{item}")
        frac, color = getattr(self, "progress", {}).get(item) or (None, None)
        box = c.coords(f"bg:{item}")
        if frac is None or not box:
            return
        x0, y0, x1, y1 = box
        c.create_rectangle(x0 + 4, y1 - 6, x1 - 4, y1 - 3, fill=PAL["placeholder"], outline="", tags=(f"prog:{item}",))
        c.create_rectangle(x0 + 4, y1 - 6, x0 + 4 + (x1 - x0 - 8) * frac, y1 - 3, fill=color, outline="", tags=(f"prog:{item}",))

    def set_thumb(self, item, image, state):
        look = self._look(item)
        self.thumbs[item] = (self._photo(item, image, look), state, image, look)
        self._draw_picture(item)

    def _orient(self, item):
        return self.orient(item) if self.orient is not None else (False, 0, "")

    def _look(self, item):
        """(its orient(), its overlay's key): what its PhotoImage depends on besides the picture itself."""
        return self._orient(item), (self.overlay[0](item) if self.overlay is not None else None)

    def _photo(self, item, image, look):
        """The thumbnail as the view shows the image: its overlay drawn on (if any), then, by o = look[0] = (mirrored left-right,
        quarter turns clockwise, badge), turned, then mirrored (see XlefViewer._orient_picture)."""
        if image is None:
            return None
        o, key = look
        if key is not None:
            image = self.overlay[1](item, image)
        image = turned(image, o[1])
        if o[0]:
            image = image.transpose(Image.FLIP_LEFT_RIGHT)
        return ImageTk.PhotoImage(image, master=self.canvas)

    def update_orientation(self, items=None):
        """The flip or rotation of these images (default: all), or what is drawn over them (their annotations), may have changed: their
        pictures and badges redrawn if so (from the thumbnails in memory: nothing is read)."""
        if items is None:
            items = [row[1] for row in self.rows if row[0] == "image"]
        for item in items:
            look = self._look(item)
            t = self.thumbs.get(item)
            remade = t is not None and t[3] != look
            if remade:
                self.thumbs[item] = (self._photo(item, t[2], look), t[1], t[2], look)
            if remade or self.drawn_orient.get(item) != look[0]:
                self._draw_picture(item)

    refresh_overlays = update_orientation

    def set_selected(self, item):
        if item == self.selected:
            return
        old, self.selected = self.selected, item
        for it in (old, item):
            if it is not None:
                self.canvas.itemconfigure(f"bg:{it}", fill=self._bg(it), outline=self._outline(it))
        self.see(item)

    def set_marked(self, items):
        """Several images are selected (to be dragged together); none: only `selected` is."""
        old, self.marked = self.marked, set(items)
        for it in (old ^ self.marked) | ({self.selected} - {None}):
            self.canvas.itemconfigure(f"bg:{it}", fill=self._bg(it), outline=self._outline(it))

    def see(self, item):
        y = self.tile_y.get(item)
        total = float(self.canvas.cget("scrollregion").split()[3]) if self.canvas.cget("scrollregion") else 0
        if y is None or total <= 0:
            return
        top, bottom = (f * total for f in self.canvas.yview())
        tile_h = self.size + self.NAME_H + self.GAP
        if y < top or y + tile_h > bottom:
            self.canvas.yview_moveto(max(0, y - self.GAP) / total)

    def _bg(self, item):
        return PAL["tile_sel"] if item == self.selected and not self.marked or item in self.marked else PAL["tile"]

    def _outline(self, item):
        return PAL["selected"] if item == self.selected and not self.marked or item in self.marked else PAL["tile_line"]

    def layout(self):
        c = self.canvas
        c.delete("all")
        c.configure(background=PAL["grid"])
        self.tile_y.clear()
        if not self.rows and getattr(self, "message", ""):
            c.create_text(max(c.winfo_width(), 1) / 2, 40, text=self.message, fill=PAL["placeholder_fg"], font=("Segoe UI", 11))
            c.configure(scrollregion=(0, 0, 1, 1))
            return
        width = max(c.winfo_width(), 1)
        tile_w = self.size + self.GAP
        self.cols = max(1, (width - self.GAP) // (tile_w + self.GAP))
        x0 = self.GAP + max(0, (width - self.GAP - self.cols * (tile_w + self.GAP)) // 2)
        y, col = self.GAP, 0
        tile_h = self.size + self.NAME_H
        for row in self.rows:
            if row[0] == "project":                 # (a project: a line across, then its name, larger)
                if col:
                    y, col = y + tile_h + self.GAP, 0
                if y > self.GAP:
                    y += 2 * self.GAP
                c.create_line(self.GAP, y, width - self.GAP, y, fill=PAL["selected"], width=3)
                t = c.create_text(self.GAP, y + 6, anchor=tk.NW, text=row[1], font=("Segoe UI", 12, "bold"), fill=PAL["tile_text"],
                                  width=max(width - 2 * self.GAP, 40), tags=(f"proj:{row[2]}",))
                y = c.bbox(t)[3] + 8
                continue
            if row[0] == "loading":                 # (a placeholder tile, with no picture: the project is still being read)
                x = x0 + col * (tile_w + self.GAP)
                self.tile_y[("loading", row[2])] = y              # (for see: scrolled to while it is read)
                c.create_rectangle(x, y, x + tile_w, y + tile_h, fill=PAL["placeholder"], outline=PAL["tile_line"], width=2,
                                   dash=(4, 3), tags=(f"loading:{row[2]}",))
                c.create_text(x + tile_w / 2, y + tile_h / 2, text=row[1], fill=PAL["placeholder_fg"], font=("Segoe UI", 10, "italic"),
                              tags=(f"loading:{row[2]}",))
                col += 1
                if col == self.cols:
                    y, col = y + tile_h + self.GAP, 0
                continue
            if row[0] == "folder":
                if col:
                    y, col = y + tile_h + self.GAP, 0
                t = c.create_text(self.GAP, y, anchor=tk.NW, text=row[1], font=("Segoe UI", 10, "bold"), fill=PAL["tile_text"],
                                  width=max(width - 2 * self.GAP, 40), tags=(f"fold:{row[2]}",))            # (a long path wraps)
                y = c.bbox(t)[3] + 6
                continue
            _, item, name, tag = row
            x = x0 + col * (tile_w + self.GAP)
            self.tile_y[item] = y
            tags = ("tile", f"i:{item}")
            c.create_rectangle(x, y, x + tile_w, y + tile_h, fill=self._bg(item), outline=self._outline(item), width=2,
                               tags=tags + (f"bg:{item}",))
            short = (name if len(name) <= 34 else name[:32] + "…") + ("  ☁" if tag == "cloud" else "")
            c.create_text(x + tile_w / 2, y + self.size + 4, anchor=tk.N, text=short, width=tile_w - 4, justify=tk.CENTER,
                          fill=self._name_color(item, tag), tags=tags + (f"name:{item}",))
            self._draw_picture(item, x, y)
            self._draw_progress(item)
            col += 1
            if col == self.cols:
                y, col = y + tile_h + self.GAP, 0
        if col:
            y += tile_h + self.GAP
        c.configure(scrollregion=(0, 0, width, y))
        self.place_unsaved_marks()

    def place_unsaved_marks(self):
        """A red * just after the name of each image, folder or project with unsaved changes (as in the list). A name may wrap (an
        image's is centred under its tile): the * follows its last line, found from the character Tk draws at that line's left end."""
        c = self.canvas
        c.delete("unsaved")
        if self.mark_text is None:
            return
        for row in self.rows:
            if row[0] == "loading":
                continue
            item = row[1] if row[0] == "image" else row[2]
            tag = f"name:{item}" if row[0] == "image" else f"proj:{item}" if row[0] == "project" else f"fold:{item}"
            t = c.find_withtag(tag)
            mark = self.mark_text(item) if t else ""
            if not mark:
                continue
            t = t[0]
            box = c.bbox(t)
            if not box:
                continue
            text = c.itemcget(t, "text")
            font = tkfont.Font(font=c.itemcget(t, "font"))
            line_h = font.metrics("linespace")
            start = int(c.index(t, f"@{box[0] + 1},{box[3] - line_h // 2}"))       # (the last line's first character)
            last = font.measure(text[start:].strip())
            if row[0] == "image":
                right = c.coords(t)[0] + last / 2
            else:
                right = box[0] + 1 + last
            c.create_text(right + 1, box[3] - line_h // 2, anchor=tk.W, text=mark, fill=PAL["warn"],
                                 font=("Segoe UI", 12, "bold"), tags=("unsaved",) + tuple(g for g in c.gettags(t) if g != tag))

    def _draw_picture(self, item, x=None, y=None):
        c = self.canvas
        if x is None:
            box = c.coords(f"bg:{item}")
            if not box:
                return
            x, y = box[0], box[1]
        c.delete(f"pic:{item}")
        tags = ("tile", f"i:{item}", f"pic:{item}")
        cx, cy = x + (self.size + self.GAP) / 2, y + 4 + self.size / 2
        photo, state = self.thumbs.get(item, (None, None))[:2]
        if photo is not None:
            c.create_image(cx, cy, image=photo, tags=tags)
        else:
            text = {"cloud": "☁\nonline-only", "none": "no preview"}.get(state, "…")
            c.create_rectangle(cx - self.size / 2 + 4, cy - self.size / 2 + 4, cx + self.size / 2 - 4, cy + self.size / 2 - 4,
                               fill=PAL["placeholder"], outline="", tags=tags)
            c.create_text(cx, cy, text=text, justify=tk.CENTER, fill=PAL["link"] if state == "cloud" else PAL["placeholder_fg"], tags=tags)
        o = self._orient(item)
        self.drawn_orient[item] = o
        if o[2]:                    # (flipped or rotated: a badge in the picture's bottom-left corner, so every tile keeps its size)
            t = c.create_text(cx - self.size / 2 + 8, cy + self.size / 2 - 8, anchor=tk.SW, text=o[2], fill="#ffe080",
                              font=("Segoe UI", 8, "bold"), tags=tags)
            x0, y0, x1, y1 = c.bbox(t)
            c.tag_lower(c.create_rectangle(x0 - 3, y0 - 1, x1 + 3, y1 + 1, fill="#202020", outline="#ffe080", tags=tags), t)

    def _item_at(self, event):
        for obj in self.canvas.find_overlapping(self.canvas.canvasx(event.x), self.canvas.canvasy(event.y),
                                                self.canvas.canvasx(event.x), self.canvas.canvasy(event.y)):
            for t in self.canvas.gettags(obj):
                if t.startswith("i:"):
                    return t[2:]
        return None

    def _click(self, event):
        self._hide_tip()
        self.canvas.focus_set()
        item = self._item_at(event)
        self.press = (item, event.x, event.y, False) if item is not None else None
        self.alone = None
        if item is not None:
            how = ("range" if event.state & 0x0001 else "toggle" if event.state & (0x0004 | (0x0008 if sys.platform == "darwin" else 0)) else None)
            if how:
                self.on_click(item, how)
            elif item in self.marked:           # (they stay selected while the button is down, to be dragged)
                self.alone = item
            else:
                self.on_click(item)

    def _drop_at(self, event, dragged):
        """The thumbnail under the pointer while dragging, and whether the pointer is on its right half: (target, after, its box)."""
        target = self._item_at(event)
        box = self.canvas.coords(f"bg:{target}") if target is not None and target != dragged and not {target, dragged} <= self.marked else None
        if not box:
            return None
        return target, self.canvas.canvasx(event.x) > (box[0] + box[2]) / 2, box

    def _drag(self, event):
        """Dragging a thumbnail (after a few pixels): a bar before or after the thumbnail it would be dropped next to."""
        if self.press is None or self.on_drop is None:
            return
        item, x0, y0, started = self.press
        if not started and abs(event.x - x0) + abs(event.y - y0) < 8:
            return
        self.press = (item, x0, y0, True)
        self.canvas.configure(cursor="fleur")
        self.canvas.delete("dropline")
        if event.y < 16:
            self.canvas.yview_scroll(-1, "units")
        elif event.y > self.canvas.winfo_height() - 16:
            self.canvas.yview_scroll(1, "units")
        hit = self._drop_at(event, item)
        if hit:
            target, after, box = hit
            x = box[2] + self.GAP / 2 if after else box[0] - self.GAP / 2
            self.canvas.create_line(x, box[1], x, box[3], fill=PAL["selected"], width=3, tags="dropline")

    def _release(self, event):
        press, self.press = self.press, None
        alone, self.alone = self.alone, None
        if press is None or not press[3]:
            if alone is not None:
                self.on_click(alone)
            return
        self.canvas.delete("dropline")
        self.canvas.configure(cursor="")
        hit = self._drop_at(event, press[0])
        if hit:
            self.on_drop(press[0], hit[0], hit[1])

    def _menu(self, event):
        """Right-click on a thumbnail, or on a project's name: on_menu(item, x_root, y_root) (the viewer's menu for that section or
        project, as in the list)."""
        self._hide_tip()
        x, y = self.canvas.canvasx(event.x), self.canvas.canvasy(event.y)
        for obj in self.canvas.find_overlapping(x - 1, y - 1, x + 1, y + 1):
            pid = next((t[5:] for t in self.canvas.gettags(obj) if t.startswith("proj:")), None)
            if pid is not None and self.on_menu is not None:
                self.on_menu(pid, event.x_root, event.y_root)
                return
        item = self._item_at(event)
        if item is not None and self.on_menu is not None:
            box = self.canvas.coords(f"bg:{item}")            # (the menu's top at the middle of the thumbnail's picture)
            y = event.y_root
            if box:
                picture_mid = box[1] + 4 + self.size / 2
                y = int(self.canvas.winfo_rooty() + picture_mid - self.canvas.canvasy(0))
            self.on_menu(item, event.x_root, y)

    def _step(self, d):
        items = [r[1] for r in self.rows if r[0] == "image"]
        if not items:
            return
        d = -self.cols if d == "-row" else self.cols if d == "row" else d
        i = items.index(self.selected) + d if self.selected in items else 0
        self.on_click(items[min(max(i, 0), len(items) - 1)])


def merge_settings(ours, base, disk, opened=(), removed=()):
    """Merges into `ours` (a viewer's settings, changed in place) what another viewer wrote to the settings file meanwhile: `disk` is
    the file as it is now, `base` the settings as this viewer last read or wrote them. A setting this viewer changed since `base` keeps
    its value here; any other takes the file's (another viewer's change, or the same). Dicts are merged key by key, the same way. The
    recent list is merged instead: the projects opened here since (`opened`, latest last) first, then the file's list, less those
    taken off here (`removed`, normcase)."""
    def merge(o, b, d):
        for k in list(d.keys() | o.keys()):
            if k in o and k in b and o[k] == b[k] or k not in o and k not in b:     # (unchanged here: the file's)
                if k in d:
                    o[k] = d[k]
                else:
                    o.pop(k, None)
            elif isinstance(o.get(k), dict) and isinstance(b.get(k), dict) and isinstance(d.get(k), dict):
                merge(o[k], b[k], d[k])
            # (else changed here: kept)
    if not isinstance(disk, dict):
        return ours
    recent = disk.get("recent_files") if isinstance(disk.get("recent_files"), list) else None
    merge(ours, base, disk)
    if recent is not None:
        out, seen = [], set()
        for p in list(reversed(opened)) + recent:
            n = os.path.normcase(p)
            if isinstance(p, str) and n not in seen and n not in removed:
                seen.add(n)
                out.append(p)
        ours["recent_files"] = out[:MAX_RECENT]
    return ours


class XlefViewer:
    def __init__(self, path=None):
        try:      # with tkinterdnd2, .xlef files can be dragged onto the window and into the Open dialog
            from tkinterdnd2 import DND_FILES, TkinterDnD
            self.root = TkinterDnD.Tk()
            self.dnd_files = DND_FILES
        except Exception:
            self.root = tk.Tk()
            self.dnd_files = None
        self.root.title("XLEF viewer")
        watch_pointer(self.root)                            # (tips placed by the pointer between mouse events: see tooltip.pointer_xy)
        self.settings = self._load_settings()
        self.settings_base = copy.deepcopy(self.settings)   # (the settings as last read or written: what this viewer changed since)
        self.recent_opened = []      # projects opened (or picked again) in this viewer since its settings were last written, latest last
        self.recent_removed = set()  # (normcase) taken off the recent list in this viewer since then
        for depth, rec in (self.settings.get("pyramid_gamma") or {}).items():    # (LAS X's pyramid gamma measured here, where it
            try:                                                                 # differs from the assumed one: see _check_pyramid_gamma)
                if rec.get("used"):
                    xlef_pyramids.MEASURED[int(depth)] = float(rec["gamma"])
            except (TypeError, ValueError, KeyError, AttributeError):
                pass
        self.gamma_checking = False  # (a check of the pyramid gamma is running: see _check_pyramid_gamma)
        self.warned_folders = set()  # (normcase) folders whose images' warning was shown in a box this session (see _warn_about)
        self.gamma_tries = {}        # bit depth (its max value) -> how many images this session couldn't tell it from
        self.settings.pop("drive_choices", None)          # (kept by an earlier version: the answers are for one session now)
        self.drive_choices = {}      # this session's answers about slow drives: location -> "optimize" or "normal" (see _ask_about_slow_drives)
        if "recent_files" not in self.settings:       # (settings written before there was a recent list)
            self.settings["recent_files"] = [self.settings["last_file"]] if self.settings.get("last_file") else []
        self.settings.pop("last_file", None)
        if not self.settings.get("preview_memory_checked") and self.settings.get("preview_memory_percent") == 10:
            # (10% was the default, and opening Settings used to store it: taken as the default, now KEPT_IMAGES_PERCENT, once)
            self.settings.pop("preview_memory_percent")
        self.settings["preview_memory_checked"] = True
        self.native_theme = ttk.Style(self.root).theme_use()        # (Windows' own: the light theme's)
        self.theme = self.settings.get("theme", "dark")
        if self.theme not in THEMES:
            self.theme = "dark"
        style_theme(self.root, self.theme, self.native_theme)
        self.root.configure(background=PAL["bg"])
        self.root.geometry(on_screen_geometry(self.root, self.settings.get("geometry", "1400x900")))
        self.normal_geometry = None  # (the window's size and position when last neither maximized nor minimized: what is saved)
        self.root.bind("<Configure>", self._window_moved, add="+")
        self.entries = {}            # tree item -> ImageEntry
        self.img = None              # OpenImage
        self.z = 0
        self.ch_settings = []        # per channel: {"on", "lo", "hi"}
        self.scale = 1.0             # screen pixels per image pixel
        self.cx = self.cy = 0.0      # image point at the canvas centre
        self.fit_scale = 1.0
        self.photo = None
        self.drag = None
        self.redraw_job = None
        self.generation = 0
        self.results = queue.Queue()
        self.loading = False
        self.last_view_rgb = None
        self.shrunk = {}             # (view..., channel) -> that channel's overview shrunk to the screen, for the view on screen
        self.projects = {}           # tree item of each open experiment (a top-level branch of the list) -> {"path", "name"}
        self.slide_project = None    # (the project whose slide overview shows)
        self.download_gen = 0        # (bumped when a project is closed: its downloads stop)
        self.kept_images = collections.OrderedDict()     # ImageEntry -> OpenImage, for images seen recently (see _keep_image)
        self.regions = []            # full-resolution views read before, oldest first (see _stash_region): in the memory for previews
        self.kept_bytes = 0          # (their size, kept up to date here, for the background loader's thread to read)
        self.full_res_ok = None      # (see show_entry)
        self.equalized = set()       # (normcase paths of the projects whose sections' levels follow the shown one's: see toggle_equalize)
        self.contrast_step, self.contrast_job = None, None     # (the slider drag being made: one Undo step; see _set_lo_hi)
        self.redone = []             # changes undone, for Redo, the last one undone at the end: as in history, but ("ann", (entry, its
                                     # annotations before Undo)). Any new change empties it (see _did)
        self.redone_before = []
        self.history = []            # changes that Undo goes back through: ("ann", entry), ("lut", [(entry, channel, old map)]),
                                     # ("chname", [(entry, channel, old name)]),
                                     # ("range", [(entry, channel, old black, old white)]),
                                     # ("move", (item, old parent, old index)) or ("delete", (item, entry, old parent, old index))
        self.step_group = self.structure_held = None     # (while several changes of the list are made as one: see _one_step)
        self.drag_answer = None      # "copy" or "move": what dragging a section into another project does, once answered for the rest of the session
        self.home = {}               # list item -> the project it was read from (an image dragged to another moves there on Save)
        self.deleted = {}            # list item -> ImageEntry, for images deleted and not saved yet (out of the list; Save recycles them)
        self.drag_items, self.select_only = [], None     # (what is being dragged: see _dragged_with; the item a click selects alone: _tree_press)
        self.drag_item = None        # (a name pressed in the list: (item, y, dragging yet); see _tree_drag)
        self.drop_line = None
        self.enlarge_method = self.settings.get("enlarge_method", "mitchell")     # (zoomed-in pixels: see ENLARGE_METHODS)
        if self.enlarge_method not in ENLARGE_METHODS:
            self.enlarge_method = "mitchell"
        self.roi_manager = None              # the ROI Manager window, while it is open (see RoiManager)
        self.roi_over = self.roi_tip = None  # the outline under the mouse (on the image, or in the manager's list), and its name's note
        self.pending_rois = {}               # normcase(image's path) -> ROI files dropped with it, loaded once it is open (see on_drop)
        self.asking_download = False         # (the download question is open: see _full_res_allowed)
        self.on_demand = False               # "Download on demand" picked: zooming in on any section downloads what it needs, unasked,
        self.on_demand_step = None           # at this resolution (None: full; else a pyramid copy's 1/step), until the viewer closes
        self.no_download_ask = set()         # (sections whose download question was answered "Don't ask again this session")
        self.moving_until, self.rest_job = 0.0, None     # (see _moving)
        self.glide, self.glide_job = None, None          # (the zoom gliding to where the wheel asked: see on_wheel, _glide_frame)
        self.base_view = None                            # (the last picture drawn properly, and the view it is of: see _put)
        self.backdrop, self.backdrop_busy = None, False  # (the whole section, mixed, at about the fit view's size: see _backdrop_for)
        self.glide_photos = []                           # (one canvas-sized PhotoImage per canvas, reused for the glide's pictures)
        self.fast_now = self.fast_shown = False          # (bilinear stood in for the chosen method: in the picture being made, on show)
        self.drawing_bands = False                       # (a sharp view's bands being drawn as they come in: the fast way)
        self.folders = {}            # list item -> FolderEntry (the list's folders; images are in self.entries)
        self.item_cloud = set()      # list items of images with online-only files (a cloud after the name)
        self.item_missing = set()    # list items of images whose full-resolution files aren't there (a red ! after the name)
        self.rename_job = self.rename_box = None
        self.preload_progress = {}   # list item -> percent, while the background loader reads it
        self.open_progress = None    # (list item, percent) while the preview of the image opened is read
        self.preload_full = []       # images the background loader left out because the memory for previews was full
        self.thumbs_busy = False     # (the thumbnail thread is running)
        self.preloading = None       # (the background loader's thumb_gen while it runs: see _start_preload)
        self.unkept_previews = {}    # entry -> its preview's arrays, loaded in the background but not kept (no room), for its thumbnail
        self.thumbs_shown = False    # (the thumbnail grid is showing, not the list: the thumbnail thread pauses otherwise)
        self.detail_cache = None     # the sharp view's pixels for the view on screen: {"key", "arrays"} (see redraw)
        self.sharp_level = None      # the pyramid level the last sharp view was read from (None: from the full-resolution files)
        self.interim_status = ""     # the status line while a pyramid level is shown in place of a view still being decoded (see redraw)
        self.interim_level = None    # that pyramid level
        self.prefetch = None         # the reading of the same view in the other layers of a z-stack: {"sig", "token", "state"} (see _start_prefetch)
        self.prefetch_token = 0
        self.overview_prefetch = None    # id of the image whose other layers' previews are being (or were) read ahead (see _start_overview_prefetch)
        self.overview_token = 0
        self.prefetch_full = None    # the view whose layers did not all fit in the memory for kept views (not tried again until it changes)
        self.download_queue = []     # list items whose full resolution is to be downloaded from OneDrive (see download_full_res)
        self.download_what = {}      # list item -> the files to download for it, and the pyramid step (None: full resolution)
        self.download_eta = {}       # list item -> seconds left of its download (from the rate so far), or None
        self.speed_testing = False   # (the internet speed test is running: see _maybe_test_speed)
        self.download_progress = {}  # list item -> "waiting" or percent, while it is queued or downloading
        self.loading_rows = {}       # project -> its "Loading..." row in the list, while its experiment is read (see open_xlef)
        self.download_thread = self.download_stop = None
        self.pyramid_job = self.pyramid_thread = None       # the pyramids being made, if any (see make_pyramids)
        self.subtract_pair = None    # the names of the (base, adjustment) channels last picked in Subtract channels, this session
        self.subtract_amount = 0.0   # and the amount
        self.subtract_job = self.subtract_thread = None     # a channel being made, if any (see subtract_channels)
        self.jpx_job = self.jpx_thread = None               # a .jpx being written with a new channel, if any (see _make_jpx)
        self.check_job = None           # (pyramid_check.Check running, or True while damaged files are being repaired: see check_pyramids)
        self.looked_at = set()          # (normcase .xlif paths of the images whose pyramid was looked at when they opened: _look_for_damage)
        self.compare_next = self.compare_thread = None      # (what was just read, compared with the preview in the background: _compare_read)
        self.compared = set()           # ((normcase .xlif path, z, channel, 256 rows) looked into already, and found well)
        self.images_damaged = set()     # ((normcase .xlif path, z, channel) of the full-resolution files found damaged this session)
        self.damage_asked = set()       # (projects whose damaged pyramids were asked about this session)
        self.save_job = None            # (project_copy.Job of a save that is copying files in the background: see _copy_behind; xlef_job too)
        self.after_read = {}            # path -> what a project read again by a save gets back once read (see _put_later)
        self.xlef_job = self.xlef_thread = None             # a .lif being saved as an .xlef, if any (see save_as_xlef)
        self.canvas_message = ""
        self.thumbs_go = threading.Event()      # cleared while a chosen image loads: the thumbnail thread waits, so the image comes first
        self.thumbs_go.set()
        self._build()
        self.root.protocol("WM_DELETE_WINDOW", self.quit)
        self.root.after(50, self._poll_results)
        if path:
            self.root.after(10, lambda: self.open_xlef(path))
        elif self.settings["recent_files"]:
            self.root.after(200, self.ask_open)

    # --- the Analysis panel (analysis_panel.py), and what its tabs use of this module, which they can't import (it runs as __main__)

    style_toggle, is_online_only = staticmethod(style_toggle), staticmethod(is_online_only)
    messagebox = property(lambda self: messagebox)          # (looked up when used: counted, see _CountedMessagebox)

    @staticmethod
    def read_plane_whole(entry, z, c):
        return read_plane_whole(entry, z, c)

    @staticmethod
    def file_stem(name):
        return file_stem(name)

    def toggle_analysis(self, show=None):
        """The Analysis button (and View > Analysis panel): the panel beside the channels shown, or put away (show: which; None: the
        other). What it marked on the image shows only with the panel."""
        show = not self.analysis.shown if show is None else show
        self.analysis.call("tool_off", all=True)
        if show:
            self.analysis.pack(side=tk.RIGHT, fill=tk.Y, padx=(4, 0), pady=4, before=self.side)
            self.analysis.call("image_shown", all=True)
        else:
            self.analysis.pack_forget()
        self._each_canvas(lambda: self.canvas.delete("cells", "cellsdraw"))
        self.settings["analysis_panel"] = show
        style_toggle(self.analysis_button, show)
        self._draw_annotations()
        self.schedule_redraw(0)                 # (some of what it marks is part of the picture: see cells_tab.paint)

    # --- layout

    def _build(self):
        menu = tk.Menu(self.root)
        fm = tk.Menu(menu, tearoff=0)
        self.file_menu = fm
        # (what is for one project or section is in the list's right-click menu instead, where it is plain which one is meant: see _item_menu)
        fm.add_command(label="Open (recent or browse)...", accelerator="Ctrl+O", command=self.ask_open)
        fm.add_command(label="Export image (PNG, JPEG, TIFF, SVG)...", command=self.export_image)
        fm.add_command(label="Save view as PNG (as on screen)...", command=self.save_view)
        fm.add_command(label="Subtract channels (new channel)...", command=self.subtract_channels)
        fm.add_command(label="Test drive speed...", command=self.test_drive_speed)
        fm.add_separator()
        fm.add_command(label="Quit", command=self.quit)
        menu.add_cascade(label="File", menu=fm)
        vm = tk.Menu(menu, tearoff=0)
        vm.add_command(label="Fit to window", accelerator="Home", command=self.fit)
        vm.add_command(label="Actual pixels (1:1)", command=lambda: self.zoom_to(1.0))
        vm.add_separator()
        vm.add_command(label="ROI Manager", command=self.open_roi_manager)
        vm.add_command(label="Analysis panel (find cells)", command=self.toggle_analysis)
        menu.add_cascade(label="View", menu=vm)
        # (a menu of its own, to be found easily; a command straight on the menu bar would not show on macOS, whose menu bar has only menus)
        um = tk.Menu(menu, tearoff=0)
        um.add_command(label="Check GitHub now...", command=self.update_app)
        menu.add_cascade(label="Check for updates", menu=um)
        self.update_menu, self.update_menu_index = um, menu.index("end")
        self.root.config(menu=menu)
        self.menubar = menu
        if not getattr(sys, "frozen", False):                 # (the packaged .exe is not a folder from GitHub: nothing to update)
            app_update.watch_for_update(self.root, self.updates_found)      # (in the background: nothing waits for it, and it is silent unless there is news)
        if AUTO_OPEN_WITH and sys.platform == "win32" and not getattr(sys, "frozen", False):
            self.root.after(3000, self._keep_open_with)     # (once the window is up: see _keep_open_with)

        panes = ttk.PanedWindow(self.root, orient=tk.HORIZONTAL)
        panes.pack(fill=tk.BOTH, expand=True)
        left = ttk.Frame(panes, width=320)
        panes.add(left, weight=0)
        right = ttk.Frame(panes)
        panes.add(right, weight=1)

        # Left, top to bottom: the file's name, the slide overview (when the experiment has one), a bar (Open / Save on the left,
        # List / Thumbnails on the right), the list.
        self.file_label = ttk.Label(left, text="No file open", wraplength=300, style="Muted.TLabel")
        self.file_label.pack(fill=tk.X, padx=4, pady=(4, 0))
        self.slide = SlideOverview(left, on_click=self.select_item,       # (packed when the experiment has a slide overview)
                                   name_of=lambda item: self.entries[item].name if item in self.entries else "")
        self.slide_gen = 0
        self.slide_entry = None         # (the overview on show)
        self.slide_pictures = weakref.WeakKeyDictionary()       # (overview -> its picture as last made)
        self.list_bar = ttk.Frame(left)
        self.list_bar.pack(fill=tk.X, padx=4, pady=(4, 0))
        ttk.Button(self.list_bar, text="Open...", command=self.ask_open).pack(side=tk.LEFT)
        self.save_button = ttk.Button(self.list_bar, text="Save all", command=lambda: self.save_annotations(behind=True), state=tk.DISABLED)
        self.save_button.pack(side=tk.LEFT, padx=(4, 0))
        Tooltip(self.save_button, "Write all unsaved changes in every open project ("
                                  "marked with a red * in the list) into LAS X's files, "
                                  "keeping a backup of the original version. Nothing is saved until you click this. "
                                  "To save just one project, right-click it in the list.")
        # The List / Thumbnails toggle: real buttons, the one showing filled in (as the Open dialog's toggle), since ttk's flat Toolbutton
        # style looks like a label on Windows.
        self.view_mode = tk.StringVar(value=self.settings.get("view_mode", "list"))
        self.view_buttons = {}
        for value, text, tip in (("thumbs", "Thumbnails", "Show the images as a grid of thumbnails"),
                                 ("list", "List", "Show the images as a list of names")):      # (packed from the right)
            b = ColorButton(self.list_bar, text=text, bd=2, padx=10, pady=1, cursor="hand2",
                          command=lambda v=value: (self.view_mode.set(v), self.show_view_mode()))
            b.pack(side=tk.RIGHT, padx=(3, 0))
            Tooltip(b, tip)
            self.view_buttons[value] = b

        tree_frame = ttk.Frame(left)
        tree_frame.pack(fill=tk.BOTH, expand=True, padx=4, pady=4)
        self.list_frame = ttk.Frame(tree_frame)
        self.tree = ttk.Treeview(self.list_frame, show="tree", selectmode="extended", columns=("size",))
        self.tree.column("#0", stretch=True)
        self.tree.column("size", width=72, minwidth=60, stretch=False, anchor=tk.E)   # (full resolution's size: see _show_sizes)
        sb = ttk.Scrollbar(self.list_frame, orient=tk.VERTICAL, command=self.tree.yview)
        self.tree.configure(yscrollcommand=lambda *a: (sb.set(*a), self._place_list_bars()))
        self.tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        self.list_bars = {}          # list item -> the thin progress bar laid over the bottom of its row (see _place_list_bar)
        self.unsaved_marks = {}      # list item -> the red * laid over its row after its name (see _place_unsaved_mark)
        self.tree.bind("<Configure>", lambda e: self._place_list_bars(), add="+")
        for ev in ("<<TreeviewOpen>>", "<<TreeviewClose>>"):
            self.tree.bind(ev, lambda e: self.root.after_idle(self._place_list_bars), add="+")
        sb.pack(side=tk.RIGHT, fill=tk.Y)
        self.tree.bind("<<TreeviewSelect>>", self.on_select)
        self.tree.bind("<<TreeviewSelect>>", lambda e: self.root.after_idle(self._place_list_bars), add="+")   # (marks' colors)
        self.tree.bind("<ButtonPress-1>", self._tree_press, add="+")
        self.tree.bind("<B1-Motion>", self._tree_drag)
        self.tree.bind("<ButtonRelease-1>", self._tree_drop, add="+")
        self.tree.bind("<Motion>", self._tree_motion, add="+")
        self.tree.bind("<Leave>", lambda e: self._hide_tree_tip(), add="+")
        for ev in RIGHT_CLICKS:
            self.tree.bind(ev, self._tree_menu, add="+")
        self.tree_tip = None
        self.tree.bind("<Double-Button-1>", lambda e: self._cancel_rename_job(), add="+")
        self.thumb_grid = ThumbGrid(tree_frame, on_click=self.select_item, on_menu=lambda item, x, y: self._item_menu(item, x, y),
                                    on_drop=self._grid_drop,
                                    name_tip=self._grid_tip_text, mark_text=self._mark_text, orient=self._thumb_orient,
                                    overlay=(self._thumb_ann_key, self._thumb_annotations))
        self.grid_marks_job = None   # (the grid's red *s redrawn once, after a change to what is unsaved: see _place_unsaved_mark)
        self.thumb_gen = 0           # bumped for each experiment opened: thumbnails made for an earlier one are dropped
        self.channels_on = {}        # channel names -> on/off: the switches last set for images of those channels (see show_entry)
        self.thumb_mask = {}         # (the same, for those with a channel off: see _thumb_shown)
        self.key_level = {}          # sharp views read from a pyramid level: their pixels' size (see _origin)
        self.thumbs_started = False
        self._tree_tag_colors()
        ttk.Label(left, text="☁ = online-only in OneDrive (asks before downloading files over 50 MB)", style="Link.TLabel").pack(anchor=tk.W, padx=4)
        self.show_view_mode()

        # Above the image: the annotation tools (as LAS X's). Nothing is written to LAS X's files until Save is clicked.
        bar = ttk.Frame(right)
        bar.pack(fill=tk.X, padx=4, pady=(4, 0))
        self.show_annotations = tk.BooleanVar(value=self.settings.get("show_annotations", True))
        self.annotations_check = ttk.Checkbutton(bar, text="Show annotations", variable=self.show_annotations,
                                                 command=self.on_annotations_toggle)
        self.annotations_check.pack(side=tk.LEFT, padx=(0, 8))
        Tooltip(self.annotations_check, "Show the lines, shapes and text drawn on this image in LAS X (and here). The tools after it "
                                        "draw new ones.")
        self.tool_buttons = {}
        again = " Click it again to go back to moving the view (no tool chosen)."
        for tool, text, tip in (("select", "Select", "Select annotations: click one to select it, then drag it to move it, its corners to "
                                 "resize it, or the round handle to rotate it. Drag a box around several to select them all; Shift+click "
                                 "adds or removes one. Several selected move together (drag any of them), take a new color together "
                                 "(the color button) and are deleted together. Double-click a text to change its words or color." + again),
                                ("rectangle", "Rectangle", "Draw a rectangle: drag from one corner to the other." + again),
                                ("ellipse", "Ellipse", "Draw an ellipse or circle: drag across it." + again),
                                ("measure", "Measure", "Draw a measuring line (its length is shown): drag from one end to the other." + again),
                                ("line", "Line", "Draw a line: drag from one end to the other." + again),
                                ("arrow", "Arrow", "Draw an arrow: drag from its tail to its head." + again),
                                ("text", "Text", "Add text: click where its top-left corner goes." + again)):
            b = ColorButton(bar, text=text, bd=2, padx=8, pady=1, cursor="hand2",
                            command=lambda t=tool: self.set_tool(None if self.tool == t else t))
            b.pack(side=tk.LEFT, padx=(0, 2))
            Tooltip(b, tip)
            self.tool_buttons[tool] = b
        ttk.Separator(bar, orient=tk.VERTICAL).pack(side=tk.LEFT, fill=tk.Y, padx=6)
        # New annotations' colors, for this run only (red and white again when the viewer starts): shapes and lines, and text.
        self.ann_color, self.text_color = "#ff0000", "#ffffff"
        self.settings.pop("annotation_color", None)        # (remembered by earlier versions)
        self.color_button = ColorButton(bar, text="   ", bg=self.ann_color, activebackground=self.ann_color, bd=2, cursor="hand2",
                                      command=self.choose_color)
        self.color_button.keep_colors = True
        self.color_button.pack(side=tk.LEFT, padx=(0, 2))
        Tooltip(self.color_button, "Color of new shapes and lines (red at first), and of the selected one. With Text chosen, or a text "
                                   "selected: the color of new text (white at first), and of the selected text. With several "
                                   "selected: the color of them all.")
        for text, cmd, tip in (("Delete", self.delete_annotation, "Delete the selected annotation, or all of those selected (or press Delete)"),
                               ("Undo", self.undo_annotation, "Undo the last change: annotations, cells, contrast, color maps, channel names, or sections moved or "
                                                             "deleted, on any image (Ctrl+Z)"),
                               ("Redo", self.redo_annotation, "Do again what was last undone (Ctrl+Y, or Ctrl+Shift+Z). Gone once something "
                                                              "else is changed")):
            b = ttk.Button(bar, text=text, command=cmd)
            b.pack(side=tk.LEFT, padx=(4, 0))
            Tooltip(b, tip)
        self.unsaved_label = ttk.Label(bar, text="", style="Warn.TLabel")          # ("unsaved changes": Save is left of the list)
        # (on macOS "Settings...": Tk there measures the gear narrower than it draws it, and cut off the end of "Settings")
        settings_button = ttk.Button(bar, text=SETTINGS_NAME, command=self.open_settings)
        settings_button.pack(side=tk.RIGHT)
        Tooltip(settings_button, "Settings: color theme, zoomed-in pixels, renaming")
        export_button = ttk.Button(bar, text="Export...", command=self.export_image)
        export_button.pack(side=tk.RIGHT, padx=(0, 6))
        Tooltip(export_button, "Save a picture of this image, with the channels switched on in their colors and contrast, as PNG, "
                               "JPEG, TIFF or SVG: the whole image or the view on screen, at the resolution you choose, with or "
                               "without a scale bar")
        self.analysis_button = ColorButton(bar, text="Analysis", bd=2, padx=8, pady=1, cursor="hand2", command=self.toggle_analysis)
        self.analysis_button.pack(side=tk.RIGHT, padx=(0, 6))
        Tooltip(self.analysis_button, "The Analysis panel: find cells in this image, correct them by hand, count and measure them. Click again "
                                      "to put it away, with the outlines it draws.")
        self.flip_x = tk.BooleanVar(value=self.settings.get("flip_left_right", False))
        flip_check = ttk.Checkbutton(bar, text="Flip all sections", variable=self.flip_x, command=self.on_flip_toggle)
        flip_check.pack(side=tk.RIGHT, padx=(0, 8))
        Tooltip(flip_check, "Show every section mirrored, left for right (with its annotations); a section with \"Flip this section\" "
                            "ticked is flipped back. Only the view is flipped: the files, and annotations drawn while flipped, keep the "
                            "image's own left and right.")
        self.unsaved_label.pack(side=tk.RIGHT, padx=6)
        self.tool, self.selected, self.ann_drag, self.save_warned = None, None, None, False

        # Right of the image: the channels side by side (checkbox, name, vertical black/white slider, Auto), then the buttons for all.
        view_row = ttk.Frame(right)
        view_row.pack(fill=tk.BOTH, expand=True)
        side = self.side = ttk.Frame(view_row)
        side.pack(side=tk.RIGHT, fill=tk.Y, padx=4, pady=4)        # (packed before the image, so a narrow window shrinks the image)
        self.split_button = ttk.Button(side, text="Merge channels" if self.settings.get("separate_channels", True) else "Separate channels",
                                       command=self.toggle_split)
        self.split_button.pack(fill=tk.X, pady=(0, 4))
        Tooltip(self.split_button, "Show each channel switched on in a panel of its own, side by side. Zooming or panning one moves "
                                   "them all.")
        self.flip_one = tk.BooleanVar(value=False)
        self.flip_one_check = ttk.Checkbutton(side, text="Flip this section", variable=self.flip_one, command=self.on_flip_one_toggle,
                                              state=tk.DISABLED)
        self.flip_one_check.pack(anchor=tk.W, pady=(0, 4))
        Tooltip(self.flip_one_check, "Show this section mirrored, left for right, e.g. one mounted the other way up from the rest "
                                     "(Save writes it into the section's .xlif, so it goes with the files; or, see Settings, it is kept on this "
                                     "computer). With \"Flip all "
                                     "sections\" ticked too, it is shown unflipped. Only the view is flipped, not the image.")
        self.rotate_one = tk.IntVar(value=0)        # the section's turn: quarter turns clockwise (0-3)
        rot_row = ttk.Frame(side)
        rot_row.pack(anchor=tk.W, pady=(0, 4))
        self.rotate_button = ttk.Button(rot_row, text="Rotate +90°", command=self.rotate_section, state=tk.DISABLED)
        self.rotate_button.pack(side=tk.LEFT)
        self.rotate_label = ttk.Label(rot_row, text="", style="Muted.TLabel")
        self.rotate_label.pack(side=tk.LEFT, padx=(6, 0))
        self.rotate_one.trace_add("write", lambda *a: self.rotate_label.configure(
            text=f"turned {self.rotate_one.get() % 4 * 90}°" if self.rotate_one.get() % 4 else ""))
        Tooltip(self.rotate_button, "Turn this section a quarter turn clockwise (with its annotations): click again for 180°, 270°, and "
                                    "back to as it was. E.g. for one placed on the slide another way round. Saved like \"Flip this "
                                    "section\" (see Settings). Only the view is turned, not the image.")
        mid = ttk.Frame(side)
        mid.pack(fill=tk.BOTH, expand=True)
        # A z-stack's plane slider, left of the channels' sliders: vertical, plane 1 at the top, with a button at each end to move by one
        # plane. (Planes are numbered from 1 everywhere they are shown; self.z, and the files' keys, count from 0.)
        self.z_frame = ttk.Frame(mid)
        ttk.Label(self.z_frame, text="Z plane").pack(side=tk.TOP)
        # What the z-stack shows besides its single planes, one at a time: its max projection, its extended focus computed from the
        # planes, or (a .vsi region) the extended focus cellSens saved. Carried to the next image (see _z_for_mode).
        self.z_mode = "plane"
        self.z_max_plane = 0                        # the plane the slider was left at when one of them was switched on
        nz_text = lambda: self.img.entry.nz if self.img else "the"
        again = ("Click again, or move the plane slider, to go back to a single plane. It stays on for the next z-stack you open.\n")
        self.z_mode_buttons = {}
        for mode, text, tip in (
                ("max", "Max", lambda: "Maximum intensity projection: shows each pixel's brightest value across all "
                                       f"{nz_text()} planes of the z-stack, in every channel.\n" + again +
                                       "Reading it reads every plane, so sharp views take longer to come in."),
                ("efi", "EFI", lambda: "Extended focus, computed here: each pixel is taken from the plane where it is sharpest (the one "
                                       f"with the most fine detail around it) of all {nz_text()} planes, channel by channel, for a "
                                       "picture in focus throughout.\n" + again +
                                       "Reading it reads every plane and compares them, so sharp views take longer to come in."),
                ("saved", "Saved EFI", lambda: "The extended-focus image that cellSens saved in the .vsi with this scanned region. It "
                                               "can be blurry or blocky where the scan didn't save it fully: EFI computes one from the "
                                               "planes instead.\nClick again, or move the plane slider, to go back to a single plane. "
                                               "It stays on for the next image that has one; one without shows EFI.")):
            # (a real button, filled in while on, as the List / Thumbnails toggle: ttk's Toolbutton looks like a label on Windows)
            b = ColorButton(self.z_frame, text=text, bd=2, padx=6, pady=1, cursor="hand2", command=lambda m=mode: self.toggle_z_mode(m))
            b.pack(side=tk.TOP, fill=tk.X, pady=(0, 2))
            style_toggle(b, False)
            Tooltip(b, tip)
            self.z_mode_buttons[mode] = b
        self.z_up = ttk.Button(self.z_frame, text="▲", width=3, command=lambda: self.step_z(-1))
        self.z_up.pack(side=tk.TOP)
        Tooltip(self.z_up, "Previous plane (one closer to plane 1)")
        self.z_var = tk.IntVar(value=1)
        self.z_scale = tk.Scale(self.z_frame, from_=1, to=1, orient=tk.VERTICAL, variable=self.z_var, command=self.on_z)
        self.z_scale.pack(side=tk.TOP, fill=tk.Y, expand=True)
        self.z_down = ttk.Button(self.z_frame, text="▼", width=3, command=lambda: self.step_z(1))
        self.z_down.pack(side=tk.TOP)
        Tooltip(self.z_down, "Next plane")
        self.stack_button = ttk.Button(self.z_frame, text="3D...", width=5, command=lambda: self.open_stack_view(self.img.entry if self.img else None))
        self.stack_button.pack(side=tk.TOP, pady=(4, 0))
        Tooltip(self.stack_button, "Open this z-stack in a window of its own: the plane with side views through a chosen point, or the "
                                   "whole stack in 3D, see-through, turned with the mouse")
        self.ch_frame = ttk.LabelFrame(mid, text="Channels")
        self.ch_frame.pack(side=tk.RIGHT, fill=tk.BOTH, expand=True)
        btns = ttk.Frame(side)
        btns.pack(fill=tk.X, pady=(4, 0))
        ttk.Button(btns, text="Auto contrast", command=self.auto_all).pack(side=tk.LEFT, expand=True, fill=tk.X)
        ttk.Button(btns, text="LAS X contrast", command=self.lasx_all).pack(side=tk.LEFT, expand=True, fill=tk.X, padx=(4, 0))
        self.contrast_buttons = btns
        self.contrast_all_button = ttk.Button(side, text="Use these levels in all sections", command=self.contrast_to_all)
        self.contrast_all_button.pack(fill=tk.X, pady=(4, 0))
        Tooltip(self.contrast_all_button, "Give every other section of this project with the same channels this section's black and white "
                                          "levels, channel by channel (e.g. after white-balancing one section). Undoable (Ctrl+Z, all "
                                          "at once), and written by Save.")
        self.equalize_on = tk.BooleanVar(value=False)
        self.equalize_check = ttk.Checkbutton(side, text="Equalize net exposure across all sections", variable=self.equalize_on,
                                              command=self.toggle_equalize)
        self.equalize_check.pack(fill=tk.X, pady=(4, 0))
        Tooltip(self.equalize_check, "Show every section of this project as bright as this one, whatever it was exposed with: their black and white "
                                     "levels become this section's, scaled by their light x exposure time x gain (from LAS X's metadata). While it "
                                     "is ticked, moving a slider of any section moves the others' along. Channels are matched by name; one whose "
                                     "exposure isn't known, or taken with another light or objective, is left as it is. Undoable (Ctrl+Z), and "
                                     "written by Save. Unticking it leaves the levels as they are.")
        self.ceiling_note = tk.Label(side, text="", justify=tk.LEFT, anchor=tk.W, wraplength=300, background="#ffd9a0", foreground="#5a2d00",
                                     padx=6, pady=4)             # (shown when equalizing would need a white level over the maximum: _show_ceiling)
        self.ceiling_note.keep_colors = True
        self.ceiling_note.bind("<Configure>", lambda e: self.ceiling_note.configure(wraplength=max(e.width - 14, 120)))
        self.hist = HistogramView(side, command=self._hist_dragged, popout=self.toggle_hist_window, help=HIST_TIP)
        self.hist.pack(fill=tk.X, pady=(4, 0))
        self.hist_key, self.hist_cache, self.hist_window, self.hist_float = None, collections.OrderedDict(), None, None
        if self.settings.get("histogram_window"):
            self.root.after_idle(self.toggle_hist_window)

        self.canvas = self.main_canvas = tk.Canvas(view_row, background="black", highlightthickness=0, cursor="fleur")
        self.canvas.keep_colors = True        # (black in both themes)
        self.canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        # Channels separated (see _layout_panels): the image's canvases are a grid of panels in panel_frame, one per channel shown,
        # all with the one view (scale, cx, cy: in a panel's own coordinates); self.canvas is the first, and the one being drawn
        # while _each_canvas draws on each in turn.
        self.split = self.settings.get("separate_channels", True)      # (on by default; remembered)
        self.canvases, self.panel_channels, self.panel_cols, self.drawing_panel = [self.canvas], [None], 1, None
        self.panel_frame = tk.Frame(view_row, background="#3a3a3a")
        self.panel_frame.keep_colors = True
        self.panel_frame.bind("<Configure>", lambda e: self._layout_panels())
        self.pixel_grid = False      # (at the largest zoom, after trying to zoom in further: a line along every pixel's edge)
        self.status = ttk.Label(right, text="Open an .xlef file (File > Open, or drag it onto this window or onto run-xlef-viewer.bat).",
                                anchor=tk.W)
        self.status.pack(fill=tk.X)
        self.cursor_row = ttk.Frame(right)          # (under the pointer: its position, then each channel's value, in its color)
        self.cursor_row.pack(fill=tk.X)
        self.cursor_label = ttk.Label(self.cursor_row, text="", anchor=tk.W, style="Muted.TLabel")
        self.cursor_label.pack(side=tk.LEFT)
        self.cursor_values = []                      # ([tk.Label per channel], the channels' colors they were made for)

        self.tool_press = False                      # (the mouse was pressed on the image for the Analysis panel's tool)
        self.analysis = AnalysisPanel(view_row, self)
        self._bind_view_canvas(self.canvas)
        self.root.bind("<Delete>", lambda e: None if isinstance(e.widget, (tk.Entry, tk.Text)) or self.analysis.call("delete_key")
                       else self.delete_annotation())
        self.root.bind(f"<{SHORTCUT}-z>", lambda e: None if isinstance(e.widget, tk.Text) else self.undo_annotation())
        for key in ("y", "Shift-Z"):
            self.root.bind(f"<{SHORTCUT}-{key}>", lambda e: None if isinstance(e.widget, tk.Text) else self.redo_annotation())
        self.root.bind("<Escape>", lambda e: (setattr(self, "selected", None), self.analysis.call("escape"), self.set_tool(None),
                                              self._draw_annotations()))
        self.set_tool(None)
        self.toggle_analysis(bool(self.settings.get("analysis_panel", False)))
        self.root.bind(f"<{SHORTCUT}-o>", lambda e: self.ask_open())
        self.root.bind("<Home>", lambda e: None if isinstance(e.widget, tk.Entry) else self.fit())
        for k in range(1, 10):
            self.root.bind(str(k), lambda e, k=k: self.toggle_channel(k - 1))
        if self.dnd_files:
            self.tree.drop_target_register(self.dnd_files)
            self.tree.dnd_bind("<<Drop>>", self.on_drop)

    def _bind_view_canvas(self, c):
        """The mouse on an image canvas (the one, or each panel when the channels are separated: the same view in each)."""
        c.bind("<Configure>", lambda e: self.on_resize())
        c.bind("<ButtonPress-1>", self.on_press)
        c.bind("<B1-Motion>", self.on_drag)
        c.bind("<ButtonRelease-1>", self.on_release)
        c.bind("<MouseWheel>", self.on_wheel)
        c.bind("<Button-4>", lambda e: self.on_wheel(e, 120))
        c.bind("<Button-5>", lambda e: self.on_wheel(e, -120))
        c.bind("<Motion>", self.on_motion)
        c.bind("<Leave>", lambda e: (self._hover_handles(None, None), self.analysis.call("hover", None)))
        c.bind("<Double-Button-1>", self.ann_double)
        for b in (2, 3):          # the middle and right buttons always move the view, whatever the tool
            c.bind(f"<ButtonPress-{b}>", self.pan_start)
            c.bind(f"<B{b}-Motion>", self.pan_move)
            c.bind(f"<ButtonRelease-{b}>", self.pan_end)
        if self.dnd_files:
            c.drop_target_register(self.dnd_files)
            c.dnd_bind("<<Drop>>", self.on_drop)

    # --- separate channels

    def toggle_split(self):
        """The "Separate channels" button: each channel switched on in a panel of its own (or, again, all mixed in one)."""
        self.split = self.settings["separate_channels"] = not self.split
        self._save_settings()
        self.split_button.config(text="Merge channels" if self.split else "Separate channels")
        self._layout_panels(force=True)

    def _layout_panels(self, force=False):
        """The image's canvases: the one, or (channels separated) a grid of panels, one per channel switched on, in as many columns as
        make the image largest in them. Rebuilt only when that changes (the channels shown, or the best number of columns)."""
        if self.split and self.img is None:
            return                          # (between two images: kept as they are)
        want = [c for c, st in enumerate(self.ch_settings) if st["on"]] if self.split else []
        was_fit = self.img is not None and abs(self.scale - self.fit_scale) < 1e-9
        if not want:
            if self.canvases != [self.main_canvas]:
                for c in self.canvases:
                    c.destroy()
                self.panel_frame.pack_forget()
                self.main_canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
                self.canvases, self.canvas, self.panel_channels, self.panel_cols = [self.main_canvas], self.main_canvas, [None], 1
                self.photo = None
                self.root.after_idle(self._relaid_out, was_fit)
            return
        area = self.panel_frame if self.panel_frame.winfo_ismapped() else self.main_canvas
        w, h = max(area.winfo_width(), 1), max(area.winfo_height(), 1)
        e, n = self.img.entry, len(want)
        cols = max(range(1, n + 1), key=lambda k: min(w / k / e.width, h / -(-n // k) / e.height))
        if not force and want == self.panel_channels and cols == self.panel_cols:
            return
        rows = -(-n // cols)
        for c in self.canvases:
            if c is not self.main_canvas:
                c.destroy()
        for k in range(max(n, 9)):
            self.panel_frame.grid_columnconfigure(k, weight=1 if k < cols else 0, uniform="panel" if k < cols else "")
            self.panel_frame.grid_rowconfigure(k, weight=1 if k < rows else 0, uniform="panel" if k < rows else "")
        panels = []
        for k in range(n):
            c = tk.Canvas(self.panel_frame, background="black", highlightthickness=0, cursor=self.main_canvas.cget("cursor"))
            c.keep_colors = True
            c.grid(row=k // cols, column=k % cols, sticky="nsew", padx=(0 if k % cols == 0 else 2, 0), pady=(0 if k < cols else 2, 0))
            self._bind_view_canvas(c)
            panels.append(c)
        if self.main_canvas.winfo_ismapped() or not self.panel_frame.winfo_ismapped():
            self.main_canvas.pack_forget()
            self.panel_frame.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        self.canvases, self.canvas, self.panel_channels, self.panel_cols = panels, panels[0], want, cols
        self.photo = None
        self.root.after_idle(self._relaid_out, was_fit)

    def _relaid_out(self, was_fit):
        """After the canvases changed (separated, merged, a panel more or less): a view that filled the old canvas fills the new one;
        a zoomed-in view keeps its zoom. (The one canvas, shown again, keeps its old size: no <Configure> comes to do this.)"""
        self.root.update_idletasks()                    # (the canvases' new sizes)
        if self.img is None:
            return
        if was_fit:
            self.fit()
        else:
            self.clamp_view()
            self.schedule_redraw(0)

    def _each_canvas(self, draw):
        """draw() once per canvas of the image, with self.canvas set to each in turn (self.drawing_panel: its index)."""
        if self.drawing_panel is not None:
            draw()
            return
        keep = self.canvas
        try:
            for k, c in enumerate(self.canvases):
                self.canvas, self.drawing_panel = c, k
                draw()
        finally:
            self.canvas, self.drawing_panel = keep, None

    def _mix(self, arrays, luts):
        """The channels' arrays mixed into one RGB picture per canvas: all of them together, or (separated) each on its own."""
        return mix_panels(arrays, luts, self.panel_channels)

    def _draw_panel_label(self):
        """Separated: the channel's number and name at the top left of its panel, in its color."""
        c = self.panel_channels[self.drawing_panel or 0]
        if c is None or self.img is None or c >= len(self.img.entry.channels):
            return
        ch = self.img.entry.channels[c]
        t = self.canvas.create_text(8, 6, anchor=tk.NW, text=f"{c + 1}  {ch.name}", fill=self._swatch_color(c),
                                    font=("Segoe UI", 10, "bold"))
        x0, y0, x1, y1 = self.canvas.bbox(t)
        self.canvas.tag_lower(self.canvas.create_rectangle(x0 - 4, y0 - 2, x1 + 4, y1 + 2, fill="#101010", outline=""), t)

    def _draw_pixel_grid(self):
        """At the largest zoom, once the wheel has tried to zoom in further: a line along the edges of every pixel (over the image only)."""
        if not self.pixel_grid or self.img is None or self.scale < MAX_ZOOM - 1e-9:
            return
        e = self.img.entry
        cw, ch = self.canvas_size()
        ix0, iy0, ix1, iy1 = self._view_corners()
        sx = lambda x: round((x - self.cx) * self.scale + cw / 2)          # (in the view's frame: turned and mirrored when drawn)
        sy = lambda y: round((y - self.cy) * self.scale + ch / 2)
        top, bottom = max(0, min(sy(0), sy(e.height))), min(ch, max(sy(0), sy(e.height)))
        left, right = max(0, min(sx(0), sx(e.width))), min(cw, max(sx(0), sx(e.width)))
        line = lambda a, b: self.canvas.create_line(*self._to_screen(*a), *self._to_screen(*b), fill=PIXEL_GRID_COLOR, tags="pixelgrid")
        for x in range(max(0, int(np.ceil(ix0))), min(e.width, int(ix1)) + 1):
            line((sx(x), top), (sx(x), bottom))
        for y in range(max(0, int(np.ceil(iy0))), min(e.height, int(iy1)) + 1):
            line((left, sy(y)), (right, sy(y)))

    # --- settings window, color theme

    def open_settings(self):
        """The Settings window, in tabs (see SETTINGS_TABS; the one last looked at comes up): Display (the color theme, applied at
        once, zoomed-in pixels, zooming), Files (whether renaming also renames files on disk, whether "Flip this section" is saved
        into LAS X's files, Explorer's Open with) and Speed and memory (when sharper pictures are read, the memory for previews,
        saved thumbnails). Remembered."""
        if getattr(self, "settings_window", None) is not None and self.settings_window.winfo_exists():
            self.settings_window.lift()
            return
        dlg = self.settings_window = tk.Toplevel(self.root)
        dlg.title("Settings")
        dlg.transient(self.root)
        dlg.resizable(False, False)
        dlg.geometry(f"+{self.root.winfo_rootx() + 200}+{self.root.winfo_rooty() + 120}")
        outer = ttk.Frame(dlg, padding=12)
        outer.pack(fill=tk.BOTH, expand=True)
        tabs = ttk.Notebook(outer)
        tabs.pack(fill=tk.BOTH, expand=True)
        pages = {}
        for name in SETTINGS_TABS:
            pages[name] = ttk.Frame(tabs, padding=(10, 0, 10, 10))
            tabs.add(pages[name], text=name)
        body = pages["Display"]
        box = ttk.LabelFrame(body, text="Color theme", padding=(10, 6))
        box.pack(fill=tk.X, pady=(10, 0))
        choice = tk.StringVar(dlg, self.theme)
        for value, text in (("dark", "Dark"), ("light", "Light")):
            ttk.Radiobutton(box, text=text, value=value, variable=choice, command=lambda: self.apply_theme(choice.get())).pack(anchor=tk.W)
        box = ttk.LabelFrame(body, text="Pixel appearance past 100% zoom", padding=(10, 6))
        box.pack(fill=tk.X, pady=(10, 0))
        method = tk.StringVar(dlg, self.enlarge_method)

        def set_method():
            self.enlarge_method = self.settings["enlarge_method"] = method.get()
            self._save_settings()
            self.redraw()                   # (drawn again at once: from the pixels already here)
        for value, text in ENLARGE_METHODS.items():
            ttk.Radiobutton(box, text=text, value=value, variable=method, command=set_method).pack(anchor=tk.W)
        box = ttk.LabelFrame(body, text="Zooming", padding=(10, 6))
        box.pack(fill=tk.X, pady=(10, 0))
        smooth = tk.BooleanVar(dlg, self._smooth_zoom())

        def set_smooth():
            self.settings["smooth_zoom"] = smooth.get()
            self._stop_glide()
            self._save_settings()
        ttk.Checkbutton(box, text="Prioritize zoom smoothness over pure speed", variable=smooth, command=set_smooth).pack(anchor=tk.W)
        ttk.Label(box, text=SMOOTH_ZOOM_NOTE, style="Muted.TLabel", justify=tk.LEFT).pack(anchor=tk.W, pady=(2, 0))
        body = pages["Files"]
        box = ttk.LabelFrame(body, text="Renaming", padding=(10, 6))
        box.pack(fill=tk.X, pady=(10, 0))
        on_disk = tk.BooleanVar(dlg, self.settings.get("rename_files", False))

        def set_on_disk():
            self.settings["rename_files"] = on_disk.get()
            self._save_settings()
        ttk.Checkbutton(box, text="Also rename the files and folders on disk", variable=on_disk, command=set_on_disk).pack(anchor=tk.W)
        ttk.Label(box, text=RENAME_NOTE, style="Muted.TLabel", justify=tk.LEFT).pack(anchor=tk.W, pady=(2, 0))
        box = ttk.LabelFrame(body, text="Section flip and rotation status", padding=(10, 6))
        box.pack(fill=tk.X, pady=(10, 0))
        in_files = tk.BooleanVar(dlg, self._flip_in_files())
        ttk.Checkbutton(box, text="Saved in a custom field of LAS X's files", variable=in_files,
                        command=lambda: self.set_flip_in_files(in_files.get())).pack(anchor=tk.W)
        ttk.Label(box, text=FLIP_NOTE, style="Muted.TLabel", justify=tk.LEFT).pack(anchor=tk.W, pady=(2, 0))
        body = pages["Speed and memory"]
        box = ttk.LabelFrame(body, text="Reading sharper pictures", padding=(10, 6))
        box.pack(fill=tk.X, pady=(10, 0))
        reading = tk.StringVar(dlg, self.settings.get("reading", "auto"))

        def set_reading():
            self.settings["reading"] = reading.get()
            self._save_settings()
            self.redraw()
        for value, text in READING_MODES.items():
            ttk.Radiobutton(box, text=text, value=value, variable=reading, command=set_reading).pack(anchor=tk.W)
        ttk.Label(box, text=READING_NOTE, style="Muted.TLabel", justify=tk.LEFT).pack(anchor=tk.W, pady=(2, 0))
        measured = SPEED.describe()
        ttk.Label(box, text="Measured: " + ("; ".join(measured) if measured else "nothing yet (it is measured as a project opens)"),
                  style="Muted.TLabel", justify=tk.LEFT).pack(anchor=tk.W, pady=(2, 0))
        choices = self.drive_choices
        if choices:
            row = ttk.Frame(box)
            row.pack(anchor=tk.W, pady=(4, 0))
            said = ttk.Label(row, style="Muted.TLabel", text="Slow drives: " + "; ".join(
                f"{where.upper() or '(this computer)'} {'optimized' if c == 'optimize' else 'read normally'}"
                for where, c in sorted(choices.items())) + " (until the viewer is closed)")
            said.pack(side=tk.LEFT)

            def forget():
                self._forget_drive_choices()
                said.config(text="Slow drives: asked about again when next measured")
                ask.config(state=tk.DISABLED)
            ask = ttk.Button(row, text="Ask again about slow drives", command=forget)
            ask.pack(side=tk.LEFT, padx=(8, 0))
        box = ttk.LabelFrame(body, text="Memory for previews", padding=(10, 6))
        box.pack(fill=tk.X, pady=(10, 0))
        row = ttk.Frame(box)
        row.pack(anchor=tk.W)
        percent = tk.IntVar(dlg, self.settings.get("preview_memory_percent", KEPT_IMAGES_PERCENT))
        amount = ttk.Label(row)

        def set_percent(*_):
            try:
                value = min(KEPT_IMAGES_MAX, max(1, int(percent.get())))
            except (tk.TclError, ValueError):
                return                      # (while typing)
            old = self.settings.get("preview_memory_percent", KEPT_IMAGES_PERCENT)
            if value != old:                # (opening Settings stores nothing: the default stays the default)
                self.settings["preview_memory_percent"] = value
                self._save_settings()
            total = total_memory()
            amount.config(text=f"% of this computer's RAM ({ram_text(total)}) = {ram_text(self.kept_limit())}" if total else
                          f"% of this computer's RAM (not known: {ram_text(self.kept_limit())} used)")
            if value > old and self.preload_full:
                self._projects_changed()    # (the background loader goes on with the sections it left out)
            elif value < old:
                self._keep_within_limit()

        def allowed(text):
            """What may be typed: a whole number from 1 to KEPT_IMAGES_MAX (or nothing, while typing)."""
            return text == "" or (text.isdigit() and 1 <= int(text) <= KEPT_IMAGES_MAX)
        ttk.Spinbox(row, from_=1, to=KEPT_IMAGES_MAX, increment=5, width=4, textvariable=percent, validate="key",
                    validatecommand=(dlg.register(allowed), "%P")).pack(side=tk.LEFT)
        amount.pack(side=tk.LEFT, padx=(4, 0))
        percent.trace_add("write", set_percent)
        set_percent()
        ttk.Label(box, text=PREVIEW_MEMORY_NOTE, style="Muted.TLabel", justify=tk.LEFT).pack(anchor=tk.W, pady=(2, 0))
        box = ttk.LabelFrame(body, text="Saved thumbnails", padding=(10, 6))
        box.pack(fill=tk.X, pady=(10, 0))
        row = ttk.Frame(box)
        row.pack(anchor=tk.W, fill=tk.X)
        saved = ttk.Label(row)

        def show_saved():
            count, size = thumb_cache_size()
            saved.config(text=f"{count} thumbnail{'s' if count != 1 else ''}, "
                             + size_text(size))
            clear.config(state=tk.NORMAL if count else tk.DISABLED)

        def clear_saved():
            clear_thumb_cache()
            show_saved()
        clear = ttk.Button(row, text="Clear saved thumbnails", command=clear_saved)
        clear.pack(side=tk.LEFT)
        saved.pack(side=tk.LEFT, padx=(8, 0))
        show_saved()
        ttk.Label(box, text=THUMB_CACHE_NOTE.format(folder=THUMB_CACHE), style="Muted.TLabel", justify=tk.LEFT).pack(anchor=tk.W,
                                                                                                                    pady=(2, 0))
        if sys.platform == "win32" and not getattr(sys, "frozen", False):
            self._open_with_box(pages["Files"])
        if not getattr(sys, "frozen", False):           # (the packaged .exe is not a folder from GitHub: nothing to update)
            box = ttk.LabelFrame(pages["Files"], text="Updates", padding=(10, 6))
            box.pack(fill=tk.X, pady=(10, 0))
            auto = tk.BooleanVar(dlg, app_update.auto_update_enabled())
            ttk.Checkbutton(box, text="Download updates automatically at start-up, then offer to restart", variable=auto,
                            command=lambda: app_update.set_auto_update(auto.get())).pack(anchor=tk.W)
            ttk.Label(box, text=AUTO_UPDATE_NOTE, style="Muted.TLabel", justify=tk.LEFT).pack(anchor=tk.W, pady=(2, 0))
        ttk.Button(outer, text="Close", command=dlg.destroy).pack(anchor=tk.E, pady=(10, 0))
        dlg.bind("<Escape>", lambda e: dlg.destroy())
        tabs.select(pages.get(self.settings.get("settings_tab"), pages["Display"]))

        def tab_changed(event=None):
            name = tabs.tab(tabs.select(), "text")
            if self.settings.get("settings_tab") != name:
                self.settings["settings_tab"] = name
                self._save_settings()
        tabs.bind("<<NotebookTabChanged>>", tab_changed)
        self._keep_on_screen(dlg)

    def _keep_on_screen(self, win):
        """`win` (a new dialog) moved up or left as far as needed to be all on its monitor's work area (the taskbar left clear), its
        title bar too; put at the top if it is taller than that."""
        win.update_idletasks()
        x, y = win.winfo_rootx(), win.winfo_rooty()
        try:
            x, y = (int(v) for v in win.geometry().split("+")[1:3])
        except (ValueError, IndexError, AttributeError):
            pass
        left, top, right, bottom = monitor_area(win, x + 10, y + 10)
        w, h = win.winfo_reqwidth(), win.winfo_reqheight()
        title = 40                                          # (the title bar and frame, which the requested size leaves out)
        nx = max(left, min(x, right - w - 16))
        ny = max(top, min(y, bottom - h - title))
        if (nx, ny) != (x, y):
            win.geometry(f"+{nx}+{ny}")

    def _keep_open_with(self):
        """At startup: this viewer listed under Explorer's Open with for Leica files, silently (added if it isn't, repaired if it
        points to a viewer in another folder or was taken off a file type), unless it was removed in Settings (remembered:
        "open_with_auto"). Done in the background (PowerShell takes a second or two); only a failure is shown."""
        if not self.settings.get("open_with_auto", True) or open_with_status()[0] == "ok":
            return
        self.open_with_result = queue.Queue()
        result = self.open_with_result
        threading.Thread(target=lambda: result.put(set_open_with()), daemon=True).start()
        self.root.after(500, self._open_with_done)

    def _open_with_done(self):
        """_keep_open_with's answer, from the Tk loop (a method, not a closure scheduling itself: see app_update.UpdateWatch)."""
        try:
            ok, out = self.open_with_result.get_nowait()
        except queue.Empty:
            self.root.after(500, self._open_with_done)
            return
        if not ok:
            messagebox.showerror("Open with", "The viewer could not be added to Explorer's \"Open with\" for Leica files:\n\n"
                                 + (out or "(no message)") + "\n\nSettings > Files can try again, or turn this off.",
                                 parent=self._on_top())

    def _open_with_box(self, body):
        """Settings: "Opening Leica files from Explorer": whether this viewer is under Open with for them, with a button to list it
        there (or to point it here again, when it was listed from another folder) and one to take it away."""
        box = ttk.LabelFrame(body, text="Opening Leica files from Explorer", padding=(10, 6))
        box.pack(fill=tk.X, pady=(10, 0))
        row = ttk.Frame(box)
        row.pack(anchor=tk.W, fill=tk.X)
        add = ttk.Button(row)
        remove = ttk.Button(row, text='Remove from "Open with"')
        said = ttk.Label(row, style="Muted.TLabel")

        def show():
            status, missing = open_with_status()
            needed = True
            if status == "none":
                state, text = 'Not listed under "Open with"', 'Add to "Open with"'
            elif status == "elsewhere":
                state, text = 'Listed under "Open with", but for a viewer in another folder', "Repair"
            elif status == "partly":        # (taken off some of the file types since, e.g. by another program's installer)
                state, text = f'Listed under "Open with", but not for {", ".join(missing)} files', "Repair"
            else:                           # (nothing to do: the button greyed out)
                state, text, needed = 'Listed under "Open with"', 'Add to "Open with"', False
            said.config(text=state)
            add.config(text=text, state=tk.NORMAL if needed else tk.DISABLED)
            remove.config(state=tk.NORMAL if status != "none" else tk.DISABLED)

        def change(undo):
            # (remembered: removed, it is not added again at startup; added or repaired, it is kept up to date again)
            self.settings["open_with_auto"] = not undo
            self._save_settings()
            self.root.config(cursor="watch")
            box.update_idletasks()
            ok, out = set_open_with(remove=undo)
            self.root.config(cursor="")
            if not ok:
                messagebox.showerror("Open with", "Windows' file types could not be changed:\n\n" + (out or "(no message)"),
                                     parent=box.winfo_toplevel())
            show()
        add.config(command=lambda: change(False))
        remove.config(command=lambda: change(True))
        add.pack(side=tk.LEFT)
        remove.pack(side=tk.LEFT, padx=(6, 0))
        said.pack(side=tk.LEFT, padx=(8, 0))
        show()
        ttk.Label(box, text=OPEN_WITH_NOTE, style="Muted.TLabel", justify=tk.LEFT).pack(anchor=tk.W, pady=(2, 0))

    def _tree_tag_colors(self):
        self.tree.tag_configure("cloud", foreground=PAL["link"])
        self.tree.tag_configure("bad", foreground=PAL["bad"])
        self.tree.tag_configure("dim", foreground=PAL["dim"])             # (an image with nothing of it in memory yet)
        self.tree.tag_configure("cloud_dim", foreground=PAL["link_dim"])
        self.tree.tag_configure("project", font=("Segoe UI", 10, "bold"))
        self.tree.tag_configure("loading", foreground=PAL["placeholder_fg"], font=("Segoe UI", 9, "italic"))     # (a project still being read)
        for bar in getattr(self, "list_bars", {}).values():
            bar.configure(background=PAL["placeholder"])
        if getattr(self, "unsaved_marks", None) or getattr(self, "list_bars", None):
            self.root.after_idle(self._place_list_bars)     # (the marks and bars in the theme's colors)

    def apply_theme(self, name):
        """Switch the color theme, for everything already on screen too, and remember it."""
        if name == self.theme or name not in THEMES:
            return
        old = dict(PAL)
        style_theme(self.root, name, self.native_theme)
        self.theme = self.settings["theme"] = name
        self.root.configure(background=PAL["bg"])
        recolor(self.root, old, PAL)
        for w in self.root.winfo_children():               # (other windows, e.g. Settings)
            if isinstance(w, tk.Toplevel):
                w.configure(background=PAL["bg"])
        self._tree_tag_colors()
        if self.roi_manager is not None:
            self.roi_manager.colors()
        self.show_view_mode()
        self._style_z_buttons()
        self.set_tool(self.tool)
        self.analysis.call("colors", all=True)
        style_toggle(self.analysis_button, self.analysis.shown)
        if self.img:
            for i in range(len(self.ch_widgets)):
                self._show_channel_state(i)
        self.thumb_grid.layout()
        self._save_settings()

    def on_drop(self, event):
        names = self.root.tk.splitlist(event.data)
        if names:
            self.root.after(10, lambda: self.files_dropped(names))
        return event.action

    def files_dropped(self, names):
        """Files dragged onto the window: ImageJ ROI files (.roi, .zip) are laid over the image on show, or over the one image dropped with
        them once it is open; the others are opened (several TIFFs at once; else the first)."""
        rois = [f for f in names if f.lower().endswith(imagej_tiff.ROI_EXTENSIONS)]
        others = [f for f in names if f not in rois]
        tiffs = [f for f in others if imagej_tiff.is_tiff(f)]
        images = tiffs if tiffs and len(tiffs) == len(others) else others[:1]
        if rois and not images:
            self.load_rois(rois)
            return
        if rois and len(images) == 1:
            self.pending_rois[os.path.normcase(os.path.normpath(images[0]))] = rois
        for f in images:
            self.open_xlef(f)
        if rois and len(images) > 1:
            messagebox.showinfo("ImageJ ROIs", "Several images were dropped with the ROI files, so which one they belong to can't be told.\n\n"
                                               "Show the image, then drop its ROI files on the window.", parent=self.root)

    def _tiff_opened(self, pid):
        """A TIFF was just opened: ROI files dropped with it are loaded; else, if its folder has some, the status line says how."""
        if self._pending_rois(pid):
            return
        entry = next(iter(self._entries_of(pid).values()), None)
        note = getattr(entry, "tiff_note", None)
        if entry is not None and not entry.annotations:
            n = len(imagej_tiff.rois_beside(self.projects[pid]["path"]))
            if n:
                note = " ".join(filter(None, [note, f"Its folder has {n} ROI or .zip file{'s' * (n != 1)}: drag the ones you want onto the "
                                                    "image, or right-click it > Load ImageJ ROIs."]))
        if note:
            self._say_when_shown(entry, f"{self.projects[pid]['name']}: {note}")

    def _say_when_shown(self, entry, text, tries=240):
        """Put `text` in the status line once `entry`, if it is the image on show, has been read (until then the line tells how far the
        reading is, and would write over it); not at all if another image is shown first."""
        if self.img is not None and self.img.entry is not entry:
            return
        if self.img is not None and not self.img.complete(self.z) and tries:
            self.root.after(250, lambda: self._say_when_shown(entry, text, tries - 1))
            return
        self.root.after(100, lambda: self.status.config(text=text) if self.img is None or self.img.entry is entry else None)

    def _pending_rois(self, pid):
        """Load the ROI files that were dropped together with this project's image. True if there were any."""
        files = self.pending_rois.pop(os.path.normcase(os.path.normpath(self.projects[pid]["path"])), None)
        entry = next(iter(self._entries_of(pid).values()), None)
        if not files or entry is None:
            return False
        self.load_rois(files, entry)
        return True

    def ask_rois(self, entry=None):
        """An image's right-click menu > Load ImageJ ROIs (entry None: of the one on show): pick one or more ROI files; the dialog starts in the image's folder."""
        entry = entry or (self.img.entry if self.img is not None else None)
        if not self._rois_fit(entry):
            return
        files = filedialog.askopenfilenames(parent=self.root, title=f"ImageJ ROIs to lay over {entry.name}",
                                            initialdir=os.path.dirname(entry.side_source[0]),
                                            filetypes=[("ImageJ ROIs", "*.zip *.roi"), ("All files", "*.*")])
        if files:
            self.load_rois(list(files), entry)

    def save_rois(self, entry=None):
        """An image's right-click menu > Save annotations as ImageJ ROIs (entry None: of the one on show): its annotations as they are now, into a .zip that
        ImageJ's ROI Manager opens (and this viewer loads). Any image's, a LAS X one's too. It is a copy: Save all still keeps the
        annotations with the image."""
        entry = entry or (self.img.entry if self.img is not None else None)
        shown = [a for a in entry.annotations if a.visible] if entry is not None and entry.ann_um else []
        shapes = annotation_shapes(entry, shown) if shown else []
        if not shapes:
            messagebox.showinfo("ImageJ ROIs", "Open an image that has annotations first." if entry is None else
                                f"{entry.name} has no annotations to save.", parent=self.root)
            return
        files = entry.all_files()
        path = filedialog.asksaveasfilename(
            parent=self.root, title=f"Save {entry.name}'s annotations as ImageJ ROIs", defaultextension=".zip",
            initialdir=os.path.dirname(files[0]) if files else None, initialfile=f"{file_stem(entry.name)}_ROIs.zip",
            filetypes=[("ImageJ ROIs", "*.zip")])
        if not path:
            return
        try:
            names = imagej_tiff.write_rois(path, shapes)
        except (OSError, ValueError) as e:
            messagebox.showerror("ImageJ ROIs", f"Not saved: {e}", parent=self.root)
            return
        self.status.config(text=f"{entry.name}: {len(names)} annotation{'s' * (len(names) != 1)} saved as ImageJ ROIs in "
                                f"{os.path.basename(path)} (open it in ImageJ with the image: File > Open, or drag it in)")

    def _rois_fit(self, entry):
        """Whether ImageJ ROIs can be laid over `entry`; if not, says why."""
        if entry is None:
            messagebox.showinfo("ImageJ ROIs", "Open the image they belong to first, then drop the ROI files on it.", parent=self.root)
            return False
        if entry.side_source is None or not entry.ann_um or not entry.width:
            messagebox.showinfo("ImageJ ROIs", f"ImageJ ROIs can be laid over a TIFF, a Zeiss .czi, a .jpx or an Olympus .vsi image, but {entry.name} is "
                                + ("in a LAS X experiment, whose files have no place for them." if entry.side_source is None
                                   else "an image without a size or pixel size."), parent=self.root)
            return False
        return True

    def load_rois(self, files, entry=None):
        """Lay the outlines in these ImageJ ROI files over `entry` (default: the image on show), as annotations: added to the ones there
        (an outline that is there already is left out), undone by one Undo, and kept by Save in the image's sidecar.
        Each file is read in a thread of its own, however small: one that is online-only on a file server (its OneDrive has to download it
        first) can keep a read waiting for minutes, or for good, and the window must not wait with it. The files are added together once
        all are in; after ROI_WAIT seconds, those that are in, the user is told of the others, and each is added if it comes after all."""
        entry = entry or (self.img.entry if self.img is not None else None)
        if not self._rois_fit(entry):
            return
        waiting, started, told = {}, time.monotonic(), []

        def read(f, out):
            try:
                out["cloud"] = bool(getattr(os.stat(f), "st_file_attributes", 0) & _CLOUD_ONLY_ATTRS)
                out["got"] = imagej_tiff.read_rois(f)
            except Exception as e:                  # (a bad file: said, with the others' outlines still loaded)
                out["error"] = e
        for f in files:
            waiting[f] = {}
            threading.Thread(target=read, args=(f, waiting[f]), daemon=True).start()

        def poll():
            if self._item_of(entry) is None:        # (the image was closed meanwhile)
                return
            late = time.monotonic() - started > ROI_WAIT
            ready = [f for f, out in waiting.items() if "got" in out or "error" in out]
            if ready and (late or len(ready) == len(waiting)):
                self._add_rois(entry, [(f, waiting.pop(f)) for f in ready])
            if not waiting:
                return
            names = ", ".join(os.path.basename(f) for f in waiting)
            if late and not told:
                told.append(True)
                cloud = any(out.get("cloud") for out in waiting.values())
                self.status.config(text=f"Still waiting for {names}")
                messagebox.showwarning("ImageJ ROIs", f"Not read yet: {names}\n\n" + (
                    "It is online-only on the computer that shares it, whose OneDrive has to download it first and isn't answering. On that "
                    "computer, check that OneDrive is running and signed in, then right-click the file > Always keep on this device."
                    if cloud else "The drive it is on isn't answering.")
                    + "\n\nYou can go on working: it is loaded if it arrives while this image is open.", parent=self.root)
            elif not told and time.monotonic() - started > 0.5:
                self.status.config(text=f"Reading {names} ...")
            self.root.after(1000 if told else 50, poll)
        poll()

    def _add_rois(self, entry, read):
        """The outlines read from ROI files ([(file, {"got": read_rois' answer} or {"error": why not})]), added to `entry`: see load_rois."""
        shapes, skipped, failed = [], [], []
        for f, out in read:
            if "error" in out:
                failed.append(f"{os.path.basename(f)}: {out['error']}")
                continue
            shapes += out["got"][0]
            skipped += out["got"][1]
        w, h = entry.width, entry.height
        outside = [sh for sh in shapes if not any(0 <= x <= w and 0 <= y <= h for x, y in sh["points"])]
        if outside and not messagebox.askokcancel(
                "ImageJ ROIs", f"{len(outside)} of the {len(shapes)} outlines {'is' if len(outside) == 1 else 'are'} entirely outside "
                f"{entry.name} ({w} x {h} pixels), so they may have been drawn on another image, or on it at another size.\n\nLoad them anyway?",
                parent=self.root):
            return
        new = without_repeats(entry, roi_annotations(entry, shapes))
        if new:
            entry.undo = getattr(entry, "undo", [])[-49:] + [[Annotation(a.attrs, a.verts) for a in entry.annotations]]    # (see _remember)
            self._did("ann", entry)
            entry.annotations.extend(new)
            if not self.show_annotations.get():
                self.show_annotations.set(True)
                self.on_annotations_toggle()
            if self.img is not None and self.img.entry is entry:
                self._changed()
            else:
                entry.annotations_changed = True
                self._label_item(self._item_of(entry))
                self._update_annotations_check()
        if shapes:
            self.open_roi_manager()
        again = len(shapes) - len(new)
        names = [a.label for a in new if a.label]
        self._say_when_shown(entry, f"{entry.name}: {len(new)} ImageJ outline{'s' * (len(new) != 1)} loaded"
                           + (f" ({', '.join(names[:6])}{', ...' if len(names) > 6 else ''})" if names else "")
                           + (f", {again} there already" if again else "") + (". Save all keeps them with the image." if new else ""))
        if skipped or failed:
            kinds = sorted({why for _, why in skipped})
            messagebox.showwarning("ImageJ ROIs", "\n".join(
                failed + ([f"{len(skipped)} ROI{'s' * (len(skipped) != 1)} can't be shown here ({', '.join(kinds)}): "
                           + ", ".join(n for n, _ in skipped[:8]) + (", ..." if len(skipped) > 8 else "")] if skipped else [])),
                parent=self.root)

    # --- settings

    def _load_settings(self):
        try:
            with open(SETTINGS_PATH, encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def _save_settings(self):
        """Writes the settings. Another viewer may be open and have written them since this one read them: what is in the file now is
        read first and kept, except what this viewer changed (see merge_settings), so neither undoes the other's changes."""
        try:
            if self.root.state() == "normal":
                self.normal_geometry = self.root.geometry()
            if self.normal_geometry:
                self.settings["geometry"] = self.normal_geometry     # (not a maximized window's: see _window_moved)
            if getattr(self, "hist_window", None) is not None:
                self.settings["histogram_geometry"] = self.hist_window.geometry()
            merge_settings(self.settings, self.settings_base, self._load_settings(), self.recent_opened, self.recent_removed)
            with open(SETTINGS_PATH, "w", encoding="utf-8") as f:
                json.dump(self.settings, f, indent=1)
            self.settings_base = copy.deepcopy(self.settings)
            self.recent_opened, self.recent_removed = [], set()
        except (OSError, TypeError, ValueError):
            pass

    def _window_moved(self, event):
        """The window resized or moved: remembered when it is a normal window (maximized, Tk gives the full screen's size with the
        position from before: restored as a normal window that would hang off the screen)."""
        if event.widget is self.root and self.root.state() == "normal":
            self.normal_geometry = self.root.geometry()

    def updates_found(self, changes):
        """The check at launch found newer commits: the Check for updates menu becomes "Updates available (n)", its item "See the n new
        changes and update...". With "Download updates automatically" on (app_update's setting, shared by the apps), they are then
        downloaded with no question, and the viewer restarts if nothing is open (see _start_auto_update); with it off, the menu is all
        that says so (no dialog)."""
        self.update_count = len(changes)
        self._update_menu_label(len(changes))
        if app_update.auto_update_enabled():
            self._start_auto_update()

    def _start_auto_update(self):
        app_update.AutoUpdate(self.root, {"busy": lambda: getattr(self, "updating", False), "blocked": self._auto_blocked,
                                          "status": self._auto_status, "keep_open": self._auto_keep_open, "failed": self._auto_failed,
                                          "restart": self._auto_restart, "app": "viewer"}).start()

    def _auto_blocked(self):
        """True while a question or a window of the viewer's is up (the update waits for it): a message box, a dialog that has the input
        (but not the open dialog shown at launch: restarting under it loses nothing, and it comes back), the question about a slow
        drive, Test drive speed's window, or Settings."""
        if QUESTIONS["open"] or getattr(self, "asking_slow", False):
            return True
        for name in ("speed_window", "settings_window"):
            w = getattr(self, name, None)
            try:
                if w is not None and w.winfo_exists():
                    return True
            except tk.TclError:
                pass
        top = self._on_top()
        return top is not self.root and not getattr(self, "open_dialog_up", False)

    def _auto_keep_open(self):
        """Why not to restart now, or None: an open experiment (its view, and any unsaved renames or annotations, would be lost: they are
        never ended by an update), or pyramids being made. The update is then in place, and runs the next time the viewer starts."""
        if getattr(self, "pyramid_job", None) is not None:
            return "pyramids are being made"
        if getattr(self, "check_job", None) is not None:
            return "pyramids are being checked"
        if self.analysis.jobs():
            return f"it is busy {self.analysis.jobs()[0][0]}"
        if self.projects:
            return "an experiment is open"
        return None

    def _auto_status(self, text):
        """AutoUpdate's news, on the update menu: "Updating..." (the item disabled meanwhile, so that a second download can't start),
        "Updated: restart to use it" (the item then restarts the viewer), or None: back to "Updates available (n)"."""
        if text is None:
            menu_entry(self.update_menu, 0, True, self.update_app)
            self._update_menu_label(getattr(self, "update_count", 0))
            return
        self.menubar.entryconfigure(self.update_menu_index, label=text)
        if text == "Updating...":
            menu_entry(self.update_menu, 0, False, None, label="Downloading the update...")
        else:
            menu_entry(self.update_menu, 0, True, lambda: self._restart_over(self._on_top()), label="Restart the viewer now")

    def _auto_failed(self, text):
        """The automatic update could not be applied: the menu says so ("Update failed"), and its item tells why (and can try again)."""
        self.auto_update_error = text
        self.menubar.entryconfigure(self.update_menu_index, label="Update failed")
        self.update_menu.entryconfigure(0, label="Why the automatic update failed...", state=tk.NORMAL, command=self._show_auto_failure)

    def _show_auto_failure(self):
        """Update > Why the automatic update failed: the reason; Yes tries the update again now (as Update from GitHub does)."""
        text = getattr(self, "auto_update_error", None) or "The automatic update could not be applied."
        again = messagebox.askyesno("Update failed", text + "\n\nTry the update again now?", icon="warning", parent=self._on_top())
        self.auto_update_error = None
        self.update_menu.entryconfigure(0, state=tk.NORMAL, command=self.update_app)
        self._update_menu_label(getattr(self, "update_count", 0))
        if again:
            self.update_app()

    def _auto_restart(self):
        self._restart_over(self._on_top())

    def _restart_over(self, top):
        """Ends this run (as File > Quit does: unsaved changes are asked about first) and starts the viewer again. A dialog that has the
        input (the open dialog, at launch) is closed first, as if cancelled, and the rest left until it has returned."""
        if top is not self.root:
            top.destroy()
            self.root.after(100, self._restart)
        else:
            self._restart()

    def _restart(self):
        """Unsaved changes are asked about first (Cancel: the viewer stays as it is); then "Restarting the viewer..." shows for a second
        (RESTART_NOTICE_MS), so that the window going away and coming back is not a surprise, and the new version starts."""
        if not self.saved_or_discarded():
            return
        self._restart_notice()
        self.root.after(RESTART_NOTICE_MS, self._restart_now)

    def _restart_now(self):
        self.quit(asked=True)
        try:
            self.root.winfo_exists()                # (still there: closing failed)
        except tk.TclError:
            app_update.relaunch()

    def _restart_notice(self):
        """A small window over the viewer's (or in the middle of the screen, while it is minimized) saying that it restarts to use the
        update; it has the input meanwhile, and goes with the main window."""
        note = tk.Toplevel(self.root)
        note.wm_overrideredirect(True)
        box = tk.Frame(note, bg="#ffffff", relief="solid", borderwidth=1)
        box.pack()
        tk.Label(box, text="Updated: restarting the viewer...", bg="#ffffff", font=("Segoe UI", 12), padx=28, pady=18).pack()
        note.update_idletasks()
        w, h = note.winfo_reqwidth(), note.winfo_reqheight()
        if self.root.winfo_viewable():
            x = self.root.winfo_rootx() + (self.root.winfo_width() - w) // 2
            y = self.root.winfo_rooty() + (self.root.winfo_height() - h) // 2
        else:
            x, y = (self.root.winfo_screenwidth() - w) // 2, (self.root.winfo_screenheight() - h) // 2
        note.wm_geometry(f"+{x}+{y}")
        note.lift()
        try:
            hold_input(note)                         # (no clicks on the viewer in the second before it closes)
        except tk.TclError:
            pass
        self.restart_note = note

    def _on_top(self):
        """The window a question goes over: the dialog that has the input (e.g. the open dialog, shown at launch), else the main
        window; a question over the main window would be hidden behind that dialog, and its answer blocked."""
        try:
            top = input_holder(self.root)
            if top is not None and top.winfo_exists():
                return top
        except (tk.TclError, KeyError):
            pass
        return self.root

    def _update_menu_label(self, n):
        """The update menu's name and its item's: n new changes found on GitHub (0: none, or updated: "Check for updates" again)."""
        if n:
            self.menubar.entryconfigure(self.update_menu_index, label=f"Updates available ({n})")
            self.update_menu.entryconfigure(0, label=f"See the {n} new change{'s' if n != 1 else ''} and update...")
        else:
            self.menubar.entryconfigure(self.update_menu_index, label="Check for updates")
            self.update_menu.entryconfigure(0, label="Check GitHub now...")

    def update_app(self, changes=None):
        """Update > Update from GitHub: looks for newer commits, says what is new, and on a yes pulls them and offers to restart the viewer
        (app_update.UpdateCheck does it, for all the apps: what is the viewer's own is the hooks below). changes: those already found (by the
        check at launch): not looked for again."""
        if getattr(self, "update_check", None) is None:
            def busy(label, updating):
                self.status.config(text="" if label is None else "Updating ..." if updating else "Checking GitHub for updates ..." if label else "")

            self.update_check = app_update.UpdateCheck(self.root, "viewer", {
                "busy": busy, "found": lambda new_changes: self._update_menu_label(len(new_changes)), "parent": self._on_top,
                "restart": self._restart_over})
        self.update_check.start(changes)

    def quit(self, asked=False):
        """Closes the viewer, after asking about unsaved changes (asked: that was done already, as for an update's restart)."""
        if not asked and not self.saved_or_discarded():
            return
        self._save_settings()
        self.generation += 1
        if self.xlef_job is not None and not asked and not messagebox.askyesno(
                "Quit", "A file is being saved as .xlef. Stop that and quit? (What has been written is taken back.)", parent=self.root):
            return
        if self.jpx_job is not None and not asked and not messagebox.askyesno(
                "Quit", "A new .jpx is being written. Stop that and quit? (What has been written is taken back.)", parent=self.root):
            return
        jobs = [what for what, _, _ in self.analysis.jobs()]
        if jobs and not asked and not messagebox.askyesno("Quit", f"The viewer is busy {jobs[0]}. Stop that and quit?", parent=self.root):
            return
        self.analysis.call("close", all=True)
        if self.check_job is not None:                 # (a file being repaired is finished: it is moved in place once whole)
            if self.check_job is not True:
                self.check_job.cancel.set()
            self.check_thread.join(30)
        if self.pyramid_job is not None:               # (stopped, and what it had written taken back, before the window goes)
            self.pyramid_job.cancel.set()
            self.pyramid_thread.join(10)
        if self.subtract_job is not None:              # (likewise, for the section being made; those finished are kept)
            self.subtract_job.cancel.set()
            self.subtract_thread.join(10)
            if isinstance(self.subtract_job, channel_subtract.Job):     # (a ConvertJob's: left as they are)
                self._subtract_finished()
        if self.jpx_job is not None:                   # (likewise, once the section it is at is compressed)
            self.jpx_job.cancel.set()
            self.jpx_thread.join(40)
        if self.xlef_job is not None:                  # (likewise)
            self.xlef_job.cancel.set()
            self.xlef_thread.join(10)
        if self.img:
            self.img.close()
        self.root.destroy()

    # --- opening

    def add_recent(self, path):
        recent = [p for p in self.settings["recent_files"] if os.path.normcase(p) != os.path.normcase(path)]
        self.settings["recent_files"] = [path] + recent[:MAX_RECENT - 1]
        self.recent_opened.append(path)
        self.recent_removed.discard(os.path.normcase(path))
        self._save_settings()

    def remove_recent(self, path):
        self.settings["recent_files"] = [p for p in self.settings["recent_files"] if os.path.normcase(p) != os.path.normcase(path)]
        self.recent_opened = [p for p in self.recent_opened if os.path.normcase(p) != os.path.normcase(path)]
        self.recent_removed.add(os.path.normcase(path))
        self._save_settings()

    def ask_open(self):
        """Open an experiment: one (or several) from the list of recently opened ones, or an .xlef browsed for, typed or dragged in (open_file_dialog's
        dialog)."""
        gone = set()            # drives and shares that can't be reached (each asked once: a server that is off can take many seconds to say so)

        def details(path):
            if drive_root(path) in gone or not os.path.exists(path) and drive_missing(path):
                gone.add(drive_root(path))
                return {"images": "", "pyramid": "", "added": "", "when": "(drive not found)"}
            when = time.strftime("%Y-%m-%d %H:%M", time.localtime(os.path.getmtime(path)))
            if (czi_reader.is_czi(path) and not czi_reader.available()
                    or path.lower().endswith((".czi", ".jpx", ".lif", ".vsi")) and is_online_only(path)):    # (looking into it would download it)
                return {"images": "", "pyramid": "", "added": "", "when": when}
            n = count_images(path)
            return {"images": str(n), "pyramid": pyramid_note(path, n), "added": added_note(path, n), "when": when}
        self.open_dialog_up = True                  # (the automatic update may restart the viewer under this dialog: see _auto_blocked)
        try:
            result = self._ask_open_file(details)
        finally:
            self.open_dialog_up = False
        away, lost = {}, []                     # {drive: experiments on it}; those that aren't there any more
        for path, from_list in result or ():
            if from_list and (drive_root(path) in away or not os.path.isfile(path)):
                root = drive_root(path) if drive_root(path) in away else drive_missing(path)
                if root:                        # (the drive isn't there right now: the experiment may well be, so it stays on the list)
                    away.setdefault(drive_root(path), []).append(path)
                else:
                    lost.append(path)
                    self.remove_recent(path)
                continue
            self.open_xlef(path)
        for root, paths in away.items():
            one = len(paths) == 1
            messagebox.showerror("Can't open", f"Can't reach {root}, so {'this experiment' if one else 'these experiments'} can't be opened now:\n"
                                 + "\n".join(paths) + "\n\nThe drive may be unplugged, or the network or VPN down. "
                                 f"{'It stays' if one else 'They stay'} on the recent list: try again once the drive is back.", parent=self.root)
        if lost:
            one = len(lost) == 1
            messagebox.showerror("Can't open", f"{'This experiment no longer exists' if one else 'These experiments no longer exist'}:\n"
                                 + "\n".join(lost) + f"\n\n{'It has' if one else 'They have'} been taken off the recent list.", parent=self.root)

    def _ask_open_file(self, details):
        return ask_open_file(
            self.root, self.settings["recent_files"], title="Open a Leica experiment", noun="experiment",
            filetypes=[("Leica, Zeiss, Olympus, JPX or TIFF", "*.xlef *.xlif *.lif *.czi *.vsi *.jpx *.tif *.tiff"), ("Leica experiment", "*.xlef *.xlif *.lif"),
                       ("Zeiss ZEN", "*.czi"), ("Olympus cellSens", "*.vsi"), ("Section stack (NeuroInfo, Section Assembler)", "*.jpx"), ("ImageJ TIFF", "*.tif *.tiff"), ("All files", "*.*")],
            columns=[("name", "Experiment", 280, "w", True), ("images", "Images", 70, "e", False), ("pyramid", "Pyramid", 80, "w", False), ("added", "Added channels", 110, "w", False),
                     ("folder", "Folder", 420, "w", True), ("when", "Modified", 130, "w", False)],
            details=details, on_remove=self.remove_recent, drop=self.dnd_files is not None, multiple=True,
            heading_tips={"pyramid": "A pyramid is a set of lower-resolution copies of each image, made by LAS X. When zoomed out, the "
                                     "viewer shows these smaller copies instead of reading the full-resolution image, so it displays much "
                                     "faster at low magnification.\n\nYes: every image has one. No: none do. \"5 of 29\": only some.",
                          "added": "Channels added in this viewer with Subtract channels.\n\nYes: every image has one or more. No: none do. "
                                   "\"5 of 29\": only some. Empty: it can't be told."})

    def open_xlef(self, path, offer_pyramids=True, offer_copy=True):
        path = os.path.normpath(path)
        if not os.path.isfile(path):
            messagebox.showerror("XLEF viewer", f"File not found:\n{path}", parent=self.root)
            return
        for pid, project in self.projects.items():         # (open already: just go to it)
            if os.path.normcase(project["path"]) == os.path.normcase(path):
                self.tree.selection_set(pid)
                self.tree.see(pid)
                if project.get("root") is not None:        # (else once it is read: see _experiment_read)
                    self._pending_rois(pid)
                return
        kind = os.path.splitext(path)[1].lower()
        if offer_copy and kind in (".lif", ".czi", ".jpx"):       # (saved as an .xlef before, see save_as_xlef: that copy can be edited)
            copy_path = self._xlef_copy_of(path)
            if copy_path:
                pick = ask_choice(self.root, "Open the .xlef copy?",
                                  (f"This {kind} was saved as an .xlef, which can be edited and opens more quickly:\n\n{copy_path}" if kind == ".lif"
                                   else f"This .jpx was saved as an .xlef, which zooms in more quickly:\n\n{copy_path}" if kind == ".jpx"
                                   else f"This .czi was saved as an .xlef, LAS X's own format:\n\n{copy_path}"),
                                  [("Open the .xlef", "xlef"), (f"Open the {kind}" + (" (read only)" if kind == ".lif" else ""), "lif")])
                if pick is None:
                    self.pending_rois.pop(os.path.normcase(path), None)
                    return
                if pick == "xlef":
                    self.pending_rois.pop(os.path.normcase(path), None)
                    self.open_xlef(copy_path, offer_pyramids=offer_pyramids)
                    return
        if (imagej_tiff.is_tiff(path) or czi_reader.is_czi(path) or jpx_reader.is_jpx(path)) and needs_asking_all([path]) and not messagebox.askokcancel(
                "Download from OneDrive?", f"{os.path.basename(path)} is online-only: opening it downloads all of it "
                f"({size_text(os.path.getsize(path))}).", parent=self.root):
            self.pending_rois.pop(os.path.normcase(path), None)
            return
        # Several projects can be open: each is a branch of the list (and a group of thumbnails). The new one's metadata (the .xlef and
        # .xlif files, a few hundred KB each) is read in the background, so that the window stays alive on a slow drive;
        # _experiment_read() takes it from there.
        name = os.path.splitext(os.path.basename(path))[0]
        pid = self.tree.insert("", tk.END, text=f"{name}   (loading...)", open=True, tags=("project",))
        self.projects[pid] = {"path": path, "name": name, "offer_pyramids": offer_pyramids}
        # Until it is read (a large .lif on a hard disk can take a while: its contents are listed through the whole file), a "Loading..."
        # row under its name in the list, and a "Loading..." tile under its heading among the thumbnails (see _grid_rows_all).
        self.loading_rows[pid] = self.tree.insert(pid, tk.END, text="Loading...", tags=("loading",))
        self.tree.see(self.loading_rows[pid])
        if self.img is None:
            self.show_message("Loading...")
        self.thumb_grid.set_items(self._grid_rows_all(), keep=True)
        if self.thumbs_shown:
            self.root.after_idle(lambda: self.thumb_grid.see(("loading", pid)))
        self._update_title()
        self.status.config(text=f"Reading {os.path.basename(path)} ...")

        def work():
            try:
                self.results.put(("experiment", pid, (path, load_experiment(path), None)))
            except Exception as e:      # a bad file must not take the window down
                self.results.put(("experiment", pid, (path, None, e)))

        threading.Thread(target=work, daemon=True).start()

    def _experiment_read(self, pid, path, experiment, error):
        placeholder = self.loading_rows.pop(pid, None)
        if pid not in self.projects:            # (closed while it was read)
            return
        if placeholder is not None and self.tree.exists(placeholder):
            self.tree.delete(placeholder)
        if error is not None:
            self.pending_rois.pop(os.path.normcase(path), None)
            self.tree.delete(pid)
            self.projects.pop(pid)
            self.thumb_grid.set_items(self._grid_rows_all(), message="No images" if self.projects else "Open an experiment", keep=True)
            self._update_title()
            if self.img is None:
                self.show_message("")
            self.status.config(text=f"Can't read {os.path.basename(path)}")
            messagebox.showerror("XLEF viewer", read_error_text(path, error), parent=self.root)
            return
        self.add_recent(path)
        self.projects[pid]["root"] = experiment
        self.tree.item(pid, text=self._project_label(pid))
        experiment.path = None if experiment.read_only else path      # (no file of its own: nothing is dragged into or out of it)
        self._fill_tree(pid, experiment)
        self._measure_sizes(pid)
        mine = self._entries_of(pid)
        link_slides(list(mine.values()), self.projects[pid]["name"])
        n_cloud = sum(1 for i in mine if i in self.item_cloud)        # (as _fill_tree found them: not asked of each file again)
        if n_cloud:
            self._maybe_test_speed()
        self.status.config(text=f"{self.projects[pid]['name']}: {len(mine)} image{'s' * (len(mine) != 1)}"
                                + (f", {n_cloud} online-only" if n_cloud else "") + ". Click one to view it.")
        self._projects_changed()
        first, back = next(iter(mine), None), self.after_read.pop(os.path.normcase(path), None)
        if back is not None:                        # (read again by a save: what was changed while it ran, and what was on show, as they were)
            keys = {self._entry_key(e): i for i, e in mine.items()}
            for key, (now, was) in back.later.items():
                if key in keys and len(mine[keys[key]].channels) == len(now.channels):
                    self._set_edits(mine[keys[key]], now, since=was)
                    self._label_item(keys[key])
            self._update_annotations_check()
            first = keys.get(back.shown[0]) if back.shown and self.img is None else None
            if first:
                mine[first].view = back.shown[1]
        if first and not self._files_to_ask(mine[first]):
            self.tree.selection_set(first)          # (it opens, and the thumbnails wait for it: see thumbs_go)
            self.tree.see(first)
            self.on_select()
        elif self.img is None:
            self.show_message("Select an image" if mine else "No images in this experiment")
            self._start_slide(pid)
        if experiment.tiff:
            self._tiff_opened(pid)
        if self.projects[pid].get("offer_pyramids") and not experiment.read_only:
            self.root.after(800, lambda: self._offer_pyramids(pid))        # (after the first image has begun to load)

    # --- pyramids for an experiment LAS X made none for

    def _pyramid_candidates(self, pid):
        """For experiment `pid`: the images that can get a pyramid, and [(name, why not)] for the ones that cannot and have none."""
        can, cannot = [], []
        for e in self._entries_of(pid).values():
            reason = xlef_pyramids.why_not(e, is_online_only)
            if reason is None:
                can.append(e)
            elif e.pyramid is None:
                cannot.append((e.name, reason))
        return can, cannot

    def _offer_pyramids(self, pid):
        """An experiment was just opened: if some of its images have no pyramid, offer to make them (once; "Don't ask again" is
        remembered for the experiment)."""
        if pid not in self.projects or self.pyramid_job is not None:
            return
        try:
            asking = QUESTIONS["open"] or self.root.tk.call("grab", "current", self.root._w)
        except tk.TclError:
            asking = False
        if asking or self.save_job is not None:     # (another question is up, e.g. this one for an experiment opened together with it: after that)
            self.root.after(500, lambda: self._offer_pyramids(pid))
            return
        path = self.projects[pid]["path"]
        if os.path.splitext(path)[0].endswith(xlef_pyramids.SUFFIX) or os.path.normcase(path) in self.settings.get("pyramid_declined", []):
            return
        can, _ = self._pyramid_candidates(pid)
        if can:
            self.make_pyramids(pid, offered=True)

    def _pyramid_project(self):
        """The experiment meant when none is named: that of the selected row (an image, folder or the experiment itself), else the only
        experiment open; None if neither (several are open and nothing is selected)."""
        selected = self._main_selected()
        pid = self._project_of(selected) if selected else None
        if pid is None and len(self.projects) == 1:
            pid = next(iter(self.projects))
        return pid if pid is not None and "root" in self.projects[pid] else None

    def make_pyramids(self, pid, offered=False):
        """Ask, then make the pyramids of experiment `pid` in a new project beside it (see xlef_pyramids), in the background, with a
        window to show how far it has got. offered: the question comes from opening the experiment (it can be answered "Don't ask
        again"), not from the menu."""
        if self._save_running("Make pyramids"):
            return
        if self.pyramid_job is not None:
            messagebox.showinfo("Make pyramids", "Pyramids are being made already.", parent=self.root)
            return
        project = self.projects[pid]
        path, name = project["path"], project["name"]
        new_xlef, _ = xlef_pyramids.project_files(path)
        if os.path.isfile(new_xlef):
            pick = ask_choice(self.root, "Pyramids made already",
                              f"{os.path.basename(new_xlef)} is beside this experiment: it is a copy with pyramids made earlier.\n\n"
                              f"Opening it closes \"{name}\" first (asking to save any unsaved changes, which go into \"{name}\" "
                              "only), so that the two copies are not open side by side: they share the same full-resolution images, "
                              "but changes in one are not seen in the other.",
                              [("Close this and open it", "open"), ("Make them again", "again")]
                              + ([("Don't ask again", "never", PYRAMID_LATER_TIP)] if offered else []))
            if pick == "open":
                self._open_pyramid_project(pid, new_xlef)
                return
            if pick == "never":
                self.settings.setdefault("pyramid_declined", []).append(os.path.normcase(path))
                self._save_settings()
            if pick != "again":
                return
        can, cannot = self._pyramid_candidates(pid)
        planes, extra, seconds = xlef_pyramids.estimate(can)
        full = sum(e.full_bytes or 0 for e in can) or 1
        minutes = max(1, round(seconds / 60))
        time_text = "under a minute or two" if seconds < 90 else f"roughly {minutes} minutes"
        total = len(self._entries_of(pid))
        message = (
            f"{len(can)} of the {total} image{'s' * (total != 1)} in \"{name}\" can get a pyramid: reduced resolution copies of the image, "
            f"which greatly speed up display when zoomed out.{self._not_made_note(total - len(can) - len(cannot), cannot)}\n\n"
            f"Making them adds about {extra / 1e9:.1f} GB of files"
            + (f" (about {100 * extra / full:.0f}% more than the full images)" if full > 1 else "")
            + f" and is estimated to take {time_text} for all {planes} channels.\n\n"
            f"Making pyramids will write a new project, \"{os.path.basename(new_xlef)}\", and a new pyramid folder alongside the existing project, "
            f"and the original project will not be altered. Both projects will refer to the same full-resolution images, so they must stay where they are, and neither project should move or rename them. Annotations "
            f"and other changes made later in either project won't be visible in the other.")
        unsaved = bool(self._unsaved_names(pid) or self._linked_projects([pid]) - {pid})
        if unsaved:                     # (the new project is copied from the files: changes not saved yet wouldn't be in it)
            message += (f"\n\n\"{name}\" has unsaved changes. They are saved first, so that the new project has them too.")
        pick = ask_choice(self.root, "Make pyramids?", message,
                          [("Save, then make pyramids" if unsaved else "Make pyramids", "make"), ("Not now" if offered else "Cancel", None)]
                          + ([("Don't ask again for this experiment", "never", PYRAMID_LATER_TIP)] if offered else []))
        if pick == "never":
            self.settings.setdefault("pyramid_declined", []).append(os.path.normcase(path))
            self._save_settings()
            self.status.config(text="Pyramids can still be made later: right-click the project in the list > Make pyramids")
        if pick != "make":
            return
        if unsaved:
            self.save_annotations([pid])
            if pid not in self.projects or self._unsaved_names(pid) or self._linked_projects([pid]) - {pid}:
                self.status.config(text="Pyramids not made: the changes were not all saved")
                return              # (its confirmation cancelled, or a file could not be written)
            can = [e for e in self._pyramid_candidates(pid)[0]]     # (the project may have been read again: its entries anew)
            if not can:
                return
        self._run_pyramids(pid, can, new_xlef)

    def open_stack_view(self, entry):
        """A window of its own for z-stack `entry` (see stack_view): its plane with side views, or the stack in 3D. With the channels
        shown and levels as here when it is the section open, else its own."""
        if entry is None or entry.nz < 2:
            return
        files = entry.all_files()
        cloud = [f for f in files if is_online_only(f)]
        if cloud:
            messagebox.showinfo("Z-stack view", f"{len(cloud)} of the {len(files)} files of {entry.name} are online-only in OneDrive: "
                                "the z-stack view reads every plane. Download them first (right-click on the section: Download "
                                "higher resolution images).", parent=self.root)
            return
        import stack_view
        if self.img is not None and self.img.entry is entry and getattr(self, "ch_settings", None):
            settings = [dict(st) for st in self.ch_settings]
            z = self.z if self.z_mode == "plane" else self.z_max_plane
        else:
            settings = [{"on": True, "lo": c.black, "hi": c.white} for c in entry.channels]
            z = entry.nz // 2
        pid = self._project_of(self._item_of(entry))
        source = self.projects[pid]["path"] if pid else None      # (its .project3d file, beside it, keeps the window's settings)
        stack_view.StackWindow(self.root, entry, settings, min(z, entry.nz - 1), read_plane_whole, make_luts, composite, lut_ui_color,
                               self._keep_on_screen, source=source)

    def _section_pyramid_label(self, entry):
        """The list's right-click entry for making one section's pyramid: (label, usable), or None where it doesn't apply (a .lif's or
        .vsi's images)."""
        if entry.read_only or entry.lif_block is not None or getattr(entry, "vsi", None):
            return None
        reason = xlef_pyramids.why_not(entry, is_online_only)
        if reason is not None:
            return f"Make pyramid for this section ({reason})", False
        if self.pyramid_job is not None:
            return "Make pyramid for this section (pyramids are being made)", False
        return "Make pyramid for this section...", True

    def make_section_pyramid(self, item):
        """Make the pyramid of one section (right-click on it), in the background, as Make pyramids does for a whole project: in the
        project's copy with pyramids (<name>_pyramid.xlef beside it), never in the experiment itself. In that copy (open now), the
        section's pyramid is added to it and used at once. From the original: added to its copy if one was made earlier (to be opened
        to use it), else a new copy is made with this section's pyramid only."""
        entry, pid = self.entries.get(item), self._project_of(item)
        if entry is None or pid not in self.projects or self._save_running("Make pyramid"):
            return
        if self.pyramid_job is not None:
            messagebox.showinfo("Make pyramid", "Pyramids are being made already.", parent=self.root)
            return
        reason = xlef_pyramids.why_not(entry, is_online_only)
        if reason is not None:
            messagebox.showinfo("Make pyramid", f"No pyramid can be made for {entry.name}: {reason}.", parent=self.root)
            return
        path, name = self.projects[pid]["path"], self.projects[pid]["name"]
        in_copy = os.path.splitext(path)[0].lower().endswith(xlef_pyramids.SUFFIX.lower())
        copy_xlef = path if in_copy else xlef_pyramids.project_files(path)[0]
        target = entry.xlif_path if in_copy else None
        if not in_copy and os.path.isfile(copy_xlef):
            found = xlef_pyramids.copy_of_image(copy_xlef, entry)
            if found is None:
                messagebox.showinfo("Make pyramid", f"{os.path.basename(copy_xlef)}, the copy with pyramids made earlier beside "
                                    f"\"{name}\", has no copy of {entry.name} (it was made before this section was added?).\n\nTo make "
                                    f"its pyramid, make the pyramids of the whole project again (right-click on \"{name}\").",
                                    parent=self.root)
                return
            target, has = found
            if has:
                if ask_choice(self.root, "Make pyramid", f"{entry.name} has a pyramid already in {os.path.basename(copy_xlef)}, the copy "
                              f"with pyramids made earlier beside \"{name}\".\n\nOpening it closes \"{name}\" first (asking to save any "
                              "unsaved changes, which go into it only).", [("Close this and open it", "open"), ("Cancel", None)]) == "open":
                    self._open_pyramid_project(pid, copy_xlef)
                return
        _, extra, seconds = xlef_pyramids.estimate([entry])
        time_text = "a few seconds" if seconds < 10 else f"about {duration_text(seconds)}"
        if in_copy:
            where = "It goes into this project's pyramid folder, and the section uses it at once. Nothing else is changed."
        elif target is not None:
            where = (f"It goes into {os.path.basename(copy_xlef)}, the copy with pyramids made earlier beside \"{name}\" (\"{name}\" "
                     "itself is not changed): open that copy to use it.")
        else:
            where = (f"\"{name}\" itself is not changed: this writes a new project beside it, {os.path.basename(copy_xlef)}, and a "
                     "pyramid folder, as Make pyramids does for a whole project, with this section's pyramid only (the other sections' can "
                     "be added to it later). Both projects refer to the same full-resolution images. Open the copy to use the pyramid; "
                     "changes made later in either project aren't seen in the other.")
        unsaved = target is None and bool(self._unsaved_names(pid) or self._linked_projects([pid]) - {pid})
        message = (f"Make a pyramid for {entry.name}: reduced resolution copies of it, which greatly speed up its display when zoomed "
                   f"out. It adds about {size_text(extra)} of files and should take {time_text}.\n\n{where}"
                   + (f"\n\n\"{name}\" has unsaved changes. They are saved first, so that the new project has them too." if unsaved else ""))
        if ask_choice(self.root, "Make pyramid?", message,
                      [("Save, then make pyramid" if unsaved else "Make pyramid", "make"), ("Cancel", None)]) != "make":
            return
        if unsaved:
            key = os.path.normcase(entry.xlif_path)
            self.save_annotations([pid])
            if pid not in self.projects or self._unsaved_names(pid) or self._linked_projects([pid]) - {pid}:
                self.status.config(text="Pyramid not made: the changes were not all saved")
                return
            entry = next((e for e in self._entries_of(pid).values() if os.path.normcase(e.xlif_path) == key), None)
            if entry is None:                   # (the project was read again, without it?)
                return
        if target is None:
            self._run_pyramids(pid, [entry], copy_xlef)
            return
        job = xlef_pyramids.AddJob(copy_xlef, entry, target, read_plane_whole)

        def made(result, seconds):
            took = f"{seconds // 60}:{seconds % 60:02d}"
            if in_copy:
                entry.pyramid = job.first_level()
                self.status.config(text=f"Pyramid made for {entry.name} in {took}")
                shown = self._item_of(entry)
                if shown is not None:
                    self._refresh_thumbnails([shown])
                if self.img is not None and self.img.entry is entry:
                    self.show_entry(entry)      # (read again: zoomed out, from the pyramid now)
                return
            self.status.config(text=f"Pyramid made for {entry.name} in {took}, in {os.path.basename(copy_xlef)}")
            old = self.projects[pid]["name"] if pid in self.projects else None
            if ask_choice(self.root, "Pyramid made", f"Made the pyramid for {entry.name} in {took}, in {result}."
                          + (f"\n\nOpening it closes \"{old}\" first (asking to save any unsaved changes, which go into \"{old}\" "
                             "only), so that the two copies are not open side by side." if old else "") + "\n\nOpen it now?",
                          [("Close the original and open it" if old else "Open it", "open"), ("Not now", None)]) == "open":
                self._open_pyramid_project(pid, result)
        self._run_pyramids(pid, [entry], copy_xlef, job=job, made=made)

    @staticmethod
    def _not_made_note(have, cannot):
        """For the Make pyramids question: what the other images are, by why they get none, e.g. " The other 10: 1 has one already, 9
        are small already (1024 pixels or less)." (have: how many have a pyramid; cannot: [(name, why not)], see _pyramid_candidates)."""
        why = collections.Counter(reason for _, reason in cannot)
        if have:
            why["it has a pyramid already"] += have
        if not why:
            return ""
        short = {"it has a pyramid already": ("has one already", "have one already"),
                 "it is small already": (f"is small already ({xlef_pyramids.MIN_IMAGE} pixels or less)",
                                         f"are small already ({xlef_pyramids.MIN_IMAGE} pixels or less)"),
                 "its files are online-only (download them first)": ("is online-only (download it first)",
                                                                       "are online-only (download them first)"),
                 "its data is inside a .lif file": ("is inside a .lif file", "are inside a .lif file"),
                 "some of its files are missing": ("has files missing", "have files missing"),
                 "the viewer cannot read it": ("can't be read", "can't be read")}
        parts = [f"{n} {short[r][n != 1] if r in short else r.removeprefix('it ').removeprefix('its ')}" for r, n in why.most_common()]
        n = sum(why.values())
        return f" The other {n}: {', '.join(parts)}." if n > 1 else f" The other one {parts[0][2:]}."

    def _open_pyramid_project(self, pid, new_xlef):
        """Open the copy with pyramids in place of experiment `pid`: `pid` is closed first (asking to save anything not saved yet; Cancel
        there leaves both as they are), so that the two copies, which share the same full-resolution images, are not open side by side
        (changes in one are not seen in the other)."""
        if pid in self.projects:
            self.close_project(pid)
            if pid in self.projects:
                self.status.config(text=f"{os.path.basename(new_xlef)} not opened: {self.projects[pid]['name']} is still open")
                return
        self.open_xlef(new_xlef, offer_pyramids=False)

    def _run_pyramids(self, pid, entries, new_xlef, job=None, made=None):
        """Make the pyramids in a thread and show a window with the progress and a Cancel button; when done, offer to open the result.
        job: an xlef_pyramids.AddJob to run instead (its progress is set here); made(result, seconds): what to do when it is done, in
        place of the offer."""
        state = {"done": 0, "total": sum(e.nz * len(e.channels) for e in entries), "name": "", "finished": False, "result": None,
                 "error": None}
        progress = lambda d, t, n: state.update(done=d, total=t, name=n)       # noqa: E731
        if job is None:
            job = xlef_pyramids.Job(self.projects[pid]["path"], entries, read_plane_whole, progress=progress)
        else:
            job.progress = progress

        def work():
            try:
                state["result"] = job.run()
            except xlef_pyramids.Cancelled:
                state["result"] = None
            except Exception as e:
                state["error"] = e
            state["finished"] = True
        self.pyramid_job = job
        self.pyramid_thread = threading.Thread(target=work, daemon=True)
        started = time.monotonic()
        dlg = tk.Toplevel(self.root)
        dlg.title("Making pyramids")
        dlg.transient(self.root)
        dlg.resizable(False, False)
        body = ttk.Frame(dlg, padding=14)
        body.pack(fill=tk.BOTH, expand=True)
        label = ttk.Label(body, text="Starting ...", width=62)
        label.pack(anchor=tk.W)
        bar = ttk.Progressbar(body, length=440, maximum=max(1, state["total"]))
        bar.pack(fill=tk.X, pady=(8, 8))
        ttk.Label(body, text="The experiment itself is not changed. Stopping takes back what has been written.",
                  style="Muted.TLabel").pack(anchor=tk.W)
        button = ttk.Button(body, text="Cancel", command=job.cancel.set)
        button.pack(side=tk.RIGHT, pady=(10, 0))
        dlg.protocol("WM_DELETE_WINDOW", job.cancel.set)
        dlg.geometry(f"+{self.root.winfo_rootx() + 200}+{self.root.winfo_rooty() + 160}")
        self.pyramid_thread.start()

        def poll():
            done, total = state["done"], state["total"]
            bar["value"] = done
            seconds = int(time.monotonic() - started)
            label.config(text=("Stopping ..." if job.cancel.is_set() else f"{state['name']}: plane {done} of {total}")
                         + f"   ({seconds // 60}:{seconds % 60:02d})")
            self.status.config(text=f"Making pyramids: plane {done} of {total} ...")
            if not state["finished"]:
                self.root.after(300, poll)
                return
            dlg.destroy()
            self.pyramid_job = self.pyramid_thread = None
            if state["error"] is not None:
                self.status.config(text="Making pyramids failed")
                messagebox.showerror("Make pyramids", f"The pyramids could not be made (what was written is taken back):\n\n"
                                                      f"{state['error']}", parent=self.root)
            elif state["result"] is None:
                self.status.config(text="Making pyramids stopped; nothing was kept")
            elif made is not None:
                made(state["result"], seconds)
            else:
                self.status.config(text=f"Pyramids made in {seconds // 60}:{seconds % 60:02d}")
                old = self.projects[pid]["name"] if pid in self.projects else None
                close = (f"\n\nOpening it closes \"{old}\" first, so that the two copies are not open side by side (they share the same "
                         "full-resolution images, but changes in one are not seen in the other). "
                         + ("It has changes made since the pyramids were started: you are asked whether to save them, but saved now "
                            "they go into the original project only, not the new one."
                            if self._unsaved_names(pid) or self._linked_projects([pid]) - {pid} else "")
                         if old else "").rstrip()
                if ask_choice(self.root, "Pyramids made", f"Made pyramids for {len(entries)} image{'s' * (len(entries) != 1)} in "
                              f"{seconds // 60}:{seconds % 60:02d}.\n\nThe new project is {state['result']}{close}\n\nOpen it now "
                              "(use it from now on, in place of the original)?",
                              [("Close the original and open it" if old else "Open it", "open"), ("Not now", None)]) == "open":
                    self._open_pyramid_project(pid, state["result"])
        poll()

    # --- damaged pyramids: found, and repaired (see pyramid_check)

    def _checkable(self, pid):
        """{item: image} of a project's images whose pyramid can be checked, and repaired: those with one, whose files are the project's own (not of
        a section dragged in and not saved yet: they are the other project's)."""
        return {i: e for i, e in (self._entries_of(pid) if pid in self.projects else {}).items() if e.pyramid and not e.problem and not e.vsi
                and not e.read_only and e.lif_block is None and not e.copy_of and self.home.get(i) == pid}

    @staticmethod
    def _levels_to_check(entry):
        return [level for _, level in pyramid_levels(entry)]

    def check_pyramids(self, pid, items=None, pick=None):
        """Check every pixel of the pyramids of a project (or of these of its sections) in the background, say what is damaged, and offer to
        repair it. pick: "levels" or "images" (full resolution too), if that was asked already."""
        title = "Check pyramids"
        if pid not in self.projects or self.check_job is not None or self._save_running(title):
            return
        entries = [e for i, e in self._checkable(pid).items() if items is None or i in items]
        if not entries:
            messagebox.showinfo(title, "There are no pyramids here to check (sections dragged in can be checked once they are saved).", parent=self.root)
            return
        one = len(entries) == 1
        whose = entries[0].name if one else f"{len(entries)} images in \"{self.projects[pid]['name']}\""
        pick = pick or ask_choice(self.root, title + "?", f"Check the pyramid{'s' * (not one)} of {whose} for damaged files: the reduced copies that are shown when "
                          "zoomed out. Each is compared, pixel by pixel, with the next. Nothing is changed: if something is damaged, you are asked "
                          "whether to repair it.\n\nThe full-resolution image" + ("" if one else "s") + " can be looked at too, in a line for every half megabyte "
                          "(slower: some seconds a section). Damage there is only reported.\n\nThe viewer can be used meanwhile.",
                          [("Check pyramid" + "s" * (not one), "levels"), ("Full resolution too", "images"), ("Cancel", None)])
        if pick is None or self.check_job is not None or pid not in self.projects:
            return
        job = pyramid_check.Check(entries, self._levels_to_check, is_online_only, images=pick == "images")

        def finished(error):
            if isinstance(error, pyramid_check.Cancelled):
                self.status.config(text="Checking pyramids stopped")
            elif error is not None:
                messagebox.showerror(title, f"The pyramids could not be checked:\n\n{error}", parent=self.root)
            else:
                self._checked(pid, job)
        self._run_check(job, job.run, title, "Pyramids checked", lambda: (job.done, job.total, job.name), job.cancel.set, finished)

    def _run_check(self, job, work, title, what, progress, stop, finished):
        """Do work() in a thread, its progress in a small window (stop: what its Cancel does; None: it has none), then finished(error or None)."""
        state = {}

        def run():
            try:
                work()
            except BaseException as e:
                state["error"] = e
            state["finished"] = True
        self.check_job, self.check_thread = job, threading.Thread(target=run, daemon=True)
        dlg = tk.Toplevel(self.root)
        dlg.title(title)
        dlg.transient(self.root)
        dlg.resizable(False, False)
        body = ttk.Frame(dlg, padding=14)
        body.pack(fill=tk.BOTH, expand=True)
        label = ttk.Label(body, text="Starting ...", width=62)
        label.pack(anchor=tk.W)
        bar = ttk.Progressbar(body, length=440)
        bar.pack(fill=tk.X, pady=(8, 0))
        if stop is not None:
            ttk.Button(body, text="Cancel", command=stop).pack(side=tk.RIGHT, pady=(10, 0))
        dlg.protocol("WM_DELETE_WINDOW", stop or (lambda: None))
        dlg.geometry(f"+{self.root.winfo_rootx() + 200}+{self.root.winfo_rooty() + 160}")
        self.check_thread.start()

        def poll():
            done, total, name = progress()
            bar.config(maximum=max(1, total), value=done)
            label.config(text=f"{what}: {done} of {total}" + (f"   ({name})" if name else ""))
            if not state.get("finished"):
                self.root.after(200, poll)
                return
            dlg.destroy()
            self.check_job = self.check_thread = None
            finished(state.get("error"))
        poll()

    @staticmethod
    def _damage_lines(found):
        """What is damaged, a line for each file, for the report."""
        def part(x):
            return "can't be read" if x is None else "less than 1% damaged" if x < .01 else f"{100 * x:.0f}% damaged"
        lines = []
        for f in found:
            channel = f.entry.channels[f.key[1]].name + (f", plane {f.key[0] + 1}" if f.entry.nz > 1 else "")
            for k, x in sorted(f.bad.items()):
                lines.append(f"{f.entry.name}: {channel}, 1/{2 << k} size: {part(x)}" + ("" if k in f.can else " (can't be repaired)"))
            if f.image:
                lines.append(f"{f.entry.name}: {channel}, FULL RESOLUTION: {part(f.image)}")
        return lines

    def _checked(self, pid, job):
        """The check is done: say what was found, and offer to repair it."""
        title = "Pyramids checked"
        left = "".join(f"\n\nNot checked, {why}: {len(names)} image{'s' * (len(names) != 1)}." for why, names in job.skipped.items())
        well = f"{job.checked} image{'s' * (job.checked != 1)} checked"
        seen = {os.path.normcase(f.files[k]) for f in job.found for k in f.bad}
        for e in job.entries:                       # (what is known of these images' files now)
            for level in self._levels_to_check(e):
                DAMAGED_LEVELS.difference_update(os.path.normcase(f) for f in level.files.values() if f)
        DAMAGED_LEVELS.update(seen)
        if not job.found:
            self.status.config(text=f"{well}: no damage found")
            messagebox.showinfo(title, f"{well}: no damage found." + left, parent=self.root)
            return
        lines = self._damage_lines(job.found)
        can = [f for f in job.found if f.can]
        n = sum(len(f.can) for f in can)
        text = f"{well}. Damaged:\n\n" + "\n".join("• " + s for s in lines[:16]) + (f"\n• ... and {len(lines) - 16} more" if len(lines) > 16 else "") + left
        print("\n".join(["Damaged files:"] + lines), flush=True)
        if any(f.image for f in job.found):
            text += ("\n\nThis viewer can't repair full-resolution images: those are left as they are. If there is another copy of them (the original project, a backup, the "
                     "microscope's computer), compare it.")
        self._show_undamaged({f.entry for f in job.found if f.bad})
        if not can or pid not in self.projects:
            messagebox.showwarning(title, text, parent=self.root)
            return
        self.damage_asked.add(pid)
        files = f"{n} file{'s' * (n != 1)}"
        them = "it" if n == 1 else "them"
        text += (f"\n\n{files} of the pyramids can be repaired, from what is in {them} and the good copies beside {them}. Nothing is written "
                 "before you have seen the pictures, as they are and as they would be, and said yes. "
                 f"The damaged {'one is' if n == 1 else 'ones are'} kept beside the new ({'its name' if n == 1 else 'their names'} ending in "
                 f"{pyramid_check.KEPT}). Until then, good copies are shown instead.")
        if ask_choice(self.root, title, text, [("Show the pictures...", "show"), ("Not now", None)]) == "show":
            picked = ask_repairs(self.root, [f for f in job.found if f.bad], lambda f: pyramid_check.comparison(
                f, self._levels_to_check(f.entry), is_online_only), self._keep_on_screen)
            if picked:
                self.repair_pyramids(pid, picked)

    def repair_pyramids(self, pid, picked):
        """Write the repairs of these damaged planes: {pyramid_check.Found: the numbers of the levels to repair}."""
        title = "Repair pyramids"
        if self.check_job is not None or self._save_running(title):
            return
        jobs = self._busy_file_jobs()
        if jobs:                                    # (Windows can't replace a file that is being read)
            messagebox.showinfo(title, "Files can't be replaced while they are being read by:\n\n" + "\n".join(f"• {w[0].upper()}{w[1:]}" for w, _ in jobs)
                                + "\n\nCheck again when that is done.", parent=self.root)
            return
        mine = set(self._checkable(pid).values())
        found = [f for f in picked if f.entry in mine]
        if not found:
            return
        shown = self.img.entry if self.img is not None else None
        if shown is not None:                       # (its files are open)
            self._close_image()
        self.forget_kept_images()
        done, failed = [], []

        def work():
            for f in found:
                try:
                    wrote = pyramid_check.repair(f, self._levels_to_check(f.entry), is_online_only, picked[f])
                    if len(wrote) < len(picked[f]):
                        failed.append(f"{f.entry.name}: not all of it could be repaired")
                except Exception as e:
                    wrote = []
                    failed.append(f"{f.entry.name}: {e}")
                done.append((f, wrote))

        def finished(error):
            files = [w for _, wrote in done for w in wrote]
            DAMAGED_LEVELS.difference_update(os.path.normcase(path) for path, _ in files)
            self._show_undamaged({f.entry for f in found}, shown)
            for path, kept in files:
                print(f"Repaired {path} (the damaged file: {os.path.basename(kept)})", flush=True)
            self.status.config(text=f"{len(files)} damaged pyramid file{'s' * (len(files) != 1)} repaired")
            if error is not None or failed:
                messagebox.showerror(title, f"{len(files)} repaired. These were not (their files are as they were):\n\n"
                                     + "\n".join(failed[:12] + ([str(error)] if error else [])), parent=self.root)
        self._run_check(True, work, title, "Repaired", lambda: (len(done), len(found), ""), None, finished)

    def _show_undamaged(self, entries, shown=None):
        """After it became known which files of these images are damaged, or they were repaired: their thumbnails and the picture on show, anew.
        shown: the image to show, closed for the repair."""
        paths = {os.path.normcase(e.xlif_path) for e in entries}
        self.compared = {k for k in self.compared if k[0] not in paths}
        items = [i for i, e in self.entries.items() if e in entries]
        for i in items:
            for size in {THUMB_SIZE, getattr(self.thumb_grid, "size", THUMB_SIZE)}:
                try:
                    os.remove(_thumb_cache_path(self.entries[i], size))
                except OSError:
                    pass
        again = shown
        if again is None and self.img is not None and self.img.entry in entries:
            again = self.img.entry
            self._close_image()
        for e in entries:
            kept = self.kept_images.pop(e, None)
            if kept is not None:
                kept.close()
        self._kept_changed()
        if again is not None and self.img is None and again in self.entries.values():
            self.show_entry(again)
        self._refresh_thumbnails(items)

    def _look_for_damage(self):
        """The image just opened: a quick look at its pyramid in the background, once (see pyramid_check.quick_look), if all of it is on this
        computer or a network drive (nothing is downloaded for it)."""
        e = self.img.entry
        key = os.path.normcase(e.xlif_path)
        if key in self.looked_at or not e.pyramid or e.problem or e.vsi or e.lif_block is not None:
            return
        self.looked_at.add(key)

        def look():
            try:
                levels = self._levels_to_check(e)
                files = [f for level in levels for f in level.files.values() if f]
                if any(is_online_only(f) for f in files):
                    return
                bad = pyramid_check.quick_look(e, levels)
            except Exception as err:
                print(f"{e.name}: its pyramid could not be looked at: {err}", flush=True)
                return
            if bad:
                self.results.put(("pyramid_damaged", None, (e, bad)))
        threading.Thread(target=look, daemon=True).start()

    def _compare_read(self, z, i0, j0, step, arrays, previews, coarser):
        """Sharper pixels were just read (every step-th, from column i0, row j0, a list with one array per channel): do they show what the preview
        (every coarser-th pixel) shows? Compared in the background, the latest view only if several come; nothing is read for it, but some rows of the
        files where they differ (pyramid_check.confirm), to see which is damaged."""
        e = self.img.entry
        if not e.pyramid or e.problem or e.vsi or e.lif_block is not None or z >= e.nz or step >= coarser:
            return
        pairs = [(c, a, previews.get((z, c))) for c, a in enumerate(arrays) if a is not None and previews.get((z, c)) is not None]
        if not pairs:
            return
        self.compare_next = (e, z, i0, j0, step, pairs, coarser)
        if self.compare_thread is None or not self.compare_thread.is_alive():
            self.compare_thread = threading.Thread(target=self._compare_work, daemon=True)
            self.compare_thread.start()

    def _compare_work(self):
        """_compare_read's thread."""
        while self.compare_next is not None:
            (e, z, i0, j0, step, pairs, s), self.compare_next = self.compare_next, None
            path = os.path.normcase(e.xlif_path)
            for c, fine, coarse in pairs:
                try:
                    if fine.ndim != 2 or coarse.ndim != 2 or (path, z, c) in self.images_damaged:
                        continue
                    itemsize = 2 if e.channels[c].max_value > 255 else 1
                    rows = pyramid_check.suspicious_rows(fine, step, i0, j0, coarse, s, e.channels[c].max_value,
                                                         {pyramid_check.SECTOR // itemsize // s, pyramid_check.SECTOR * step // s, pyramid_check.SECTOR})
                    rows = [y * s + s // 2 for y in rows if (path, z, c, y * s >> 8) not in self.compared]
                    if not rows:
                        continue
                    files, image = pyramid_check.confirm(e, self._levels_to_check(e), (z, c), rows, is_online_only)
                    files = {f for f in files if os.path.normcase(f) not in DAMAGED_LEVELS}
                    if files:
                        self.results.put(("pyramid_damaged", None, (e, files)))
                    if image:
                        self.images_damaged.add((path, z, c))
                        self.results.put(("image_damaged", None, (e, z, c)))
                    if not files and not image:
                        self.compared.update((path, z, c, y >> 8) for y in rows)
                except Exception as err:
                    print(f"{e.name}: what was read could not be compared with the preview: {err}", flush=True)

    def _image_damage_seen(self, e, z, c):
        """Zooming in read a part of a full-resolution file that is damaged: said in the status bar, and in a box once a session for each project."""
        item = self._item_of(e)
        if item is None:
            return
        name = e.channels[c].name + (f", plane {z + 1}" if e.nz > 1 else "")
        print(f"{e.name}: damaged full-resolution file: {e.files.get((z, c))}", flush=True)
        self.status.config(text=f"{e.name}: part of its full-resolution image ({name}) is damaged (this viewer can't repair it)")
        pid = self._project_of(item)
        if (pid, "images") in self.damage_asked or self.check_job is not None or self.save_job is not None or self._hands_busy() \
                or item not in self._checkable(pid):
            return
        self.damage_asked.add((pid, "images"))
        if ask_choice(self.root, "Damaged image", f"Part of the full-resolution image of {e.name} ({name}) is damaged: rows of it are out of place, and don't "
                      "show what its reduced copies show. This viewer can't repair full-resolution images, and leaves the file as it is. If there is another copy of it (the original project, a backup, "
                      "the microscope's computer), compare it.\n\nOther sections may be damaged too. Check the whole project now, full resolution "
                      "included? (For other sections of this project, only the status bar tells from now on.)",
                      [("Check the project", "check"), ("Not now", None)]) == "check":
            self.check_pyramids(pid, pick="images")

    def _damage_seen(self, e, files):
        """The quick look found damaged pyramid files: good ones are shown instead from now on, and (once a session for each project) a check of the
        whole project is offered."""
        item = self._item_of(e)
        new = {os.path.normcase(f) for f in files} - DAMAGED_LEVELS
        if item is None or not new:
            return
        DAMAGED_LEVELS.update(new)
        print(f"{e.name}: damaged pyramid files: " + ", ".join(sorted(files)), flush=True)
        self._show_undamaged({e})
        self.status.config(text=f"{e.name}: part of its pyramid is damaged (a good copy is shown instead). Right-click it to check and repair it")
        pid = self._project_of(item)
        if pid in self.damage_asked or self.check_job is not None or self.save_job is not None or self._hands_busy() or item not in self._checkable(pid):
            return
        self.damage_asked.add(pid)
        if ask_choice(self.root, "Damaged pyramid", f"Part of the pyramid of {e.name} is damaged ({len(files)} file{'s' * (len(files) != 1)}): the reduced copies "
                      "that are shown when zoomed out. The viewer shows a good copy instead, so the picture may be a little less sharp, or slower, when "
                      "zoomed out.\n\nOther sections may be damaged too. Check the whole project now? Damaged pyramids can then be repaired.",
                      [("Check the project...", "check"), ("Not now", None)]) == "check":
            self.check_pyramids(pid)

    # --- a channel made by subtracting one from another (bleed-through taken out): see channel_subtract

    @staticmethod
    def _built_in(entry, ch):
        """The section's pyramid was made after `ch`, a channel made in this viewer, and lists it: it can't be changed or removed."""
        first = _pyramid_entry(entry.pyramid) if entry.pyramid else None
        return isinstance(first, ImageEntry) and len(first.channels) > entry.channels.index(ch)

    def _derived_files(self, entry, ch):
        """The files of `ch`, a channel made in this viewer, that may be deleted: this project's own (a copy with pyramids refers to
        files of the original experiment)."""
        path = self.projects[self._project_of(self._item_of(entry))]["path"]
        stem = os.path.splitext(path)[0]
        home = os.path.normcase(os.path.join(stem if stem.lower().endswith(xlef_pyramids.SUFFIX.lower()) else os.path.dirname(path), ""))
        return [f for f in [*ch.derived["frames"].values(), *(f for lv in ch.derived["levels"].values() for f in lv.values())]
                if os.path.normcase(f).startswith(home) and os.path.exists(f)]

    def _copy_beside(self, entry):
        """The copy with pyramids beside the section's experiment, which may use the same files, or None."""
        if entry.czi:
            return None
        path = self.projects[self._project_of(self._item_of(entry))]["path"]
        copied = xlef_pyramids.project_files(path)[0]
        in_copy = os.path.splitext(path)[0].lower().endswith(xlef_pyramids.SUFFIX.lower())
        return copied if not in_copy and os.path.isfile(copied) else None

    @staticmethod
    def _discard(files):
        """Files to the Recycle Bin, or deleted on a drive that has none."""
        if files and has_recycle_bin(files[0]):
            send_to_recycle_bin(files)
        else:
            for f in files:
                os.remove(f)

    def subtract_channels(self, entry=None, edit=None):
        """File > Subtract channels, or a section's right-click: pick two of its channels and how much of one to take from the other, with
        a preview, then make the new channel (in this section, or in all of its project with these two channels). None: the section shown.
        A .jpx's go, all of them, into a new .jpx (see _make_jpx).
        edit: a channel made so before, to be made anew in its place."""
        title = "Subtract channels"
        entry = entry or (self.img.entry if self.img is not None else None)
        if entry is None:
            messagebox.showinfo(title, "Open a section first.", parent=self.root)
            return
        if self._save_running(title):
            return
        for busy, what in ((self.subtract_job, "A channel is being added already."), (self.jpx_job, "A .jpx is being written already."), (self.pyramid_job, "Pyramids are being made: wait until "
                                                                                       "they are done.")):
            if busy is not None:
                messagebox.showinfo(title, what, parent=self.root)
                return
        reason = channel_subtract.why_not(entry)
        if reason is not None:
            messagebox.showinfo(title, f"This can't be done for {entry.name}: {reason}.", parent=self.root)
            return
        pid = self._project_of(self._item_of(entry))
        others = [e for e in (self._entries_of(pid).values() if pid else [entry]) if e is entry or channel_subtract.why_not(e) is None]
        i = None if edit is None else entry.channels.index(edit)
        if i is not None:                   # (the sections with such a channel, which can be made anew)
            at = [(e, channel_subtract.channel_at(entry, i, e)) for e in others]
            others = [e for e, k in at if k is not None and e.channels[k].derived is not None and not self._built_in(e, e.channels[k])]
        self.subtract_dialog = channel_subtract.SubtractDialog(self, entry, others, self._make_jpx if entry.jpx else self._make_subtracted, i)
        return self.subtract_dialog

    def _make_jpx(self, entries, base, adjust, amount, name, black, white, backgrounds, by_hand=False, edit=None, shifts=None, had=0, grows=None):
        """The channel picked in the dialog (as for _make_subtracted), for a .jpx's sections (`entries`: all of them): ask whether it is one
        more or takes the base channel's place, and where to; then write the new .jpx in the background, and offer to open it."""
        path, title = entries[0].vsi[0], "Save as a new .jpx"
        why = channel_subtract.files_why_not(entries[0], (), is_online_only)
        if why is not None:
            messagebox.showinfo(title, f"The new .jpx can't be made: {why}.", parent=self.root)
            return
        try:
            picked = JpxChannelDialog(self.root, path, entries[0].channels[base[0]].name, name).result
        except (OSError, ValueError) as e:
            messagebox.showerror(title, f"{os.path.basename(path)} can't be read:\n\n{e}", parent=self.root)
            return
        if picked is None:
            return
        replace, color = picked
        stack = jpx_reader.stack(path)
        why = jpx_add_channel.why_not(stack, replace)
        if why is not None:
            messagebox.showinfo(title, f"The new .jpx can't be made: {why}.", parent=self.root)
            return
        stem = re.sub(r'[<>:"/\\|?*]+', "_", f"{os.path.splitext(os.path.basename(path))[0]} - {name}").rstrip(" .")
        same = lambda a, b: os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))       # noqa: E731
        while True:
            out = filedialog.asksaveasfilename(parent=self.root, title=title, initialdir=os.path.dirname(os.path.abspath(path)), initialfile=stem,
                                               defaultextension=".jpx", filetypes=[("Section stack", "*.jpx")])
            if not out:
                return
            if not out.lower().endswith(".jpx"):
                out += ".jpx"
                if os.path.exists(out) and not messagebox.askyesno(title, f"{out} is there already. Replace it?", parent=self.root):
                    continue
            if not any(same(out, q) for q in [path, *(p["path"] for p in self.projects.values())]):
                break
            messagebox.showinfo(title, f"{os.path.basename(out)} is open here: give the new stack another name.", parent=self.root)
        need = jpx_add_channel.needed_bytes(stack, replace)
        try:
            free = shutil.disk_usage(os.path.dirname(os.path.abspath(out))).free
        except OSError:
            free = None
        if free is not None and free < need:
            messagebox.showerror(title, f"There may not be enough room on that drive: the new stack takes up to {size_text(need)}, and "
                                        f"{size_text(free)} is free.", parent=self.root)
            return
        job = jpx_add_channel.Job(path, out, base[0], adjust[0], amount, name, color, {e.vsi[1]: b for e, b in zip(entries, backgrounds)},
                                  shifts[0] if shifts else (0, 0), replace, entries[0].channels[base[0]].max_value)
        self._run_jpx_job(job)

    def _run_jpx_job(self, job):
        """Run a jpx_add_channel.Job in a thread, with a window that shows how far it has got."""
        title, state = "Save as a new .jpx", {"error": None, "stopped": False}

        def work():
            try:
                job.run()
            except (jpx_add_channel.Cancelled, channel_subtract.Cancelled):
                state["stopped"] = True
            except MemoryError:
                state["error"] = "there is not enough memory free (a section takes some 12 GB while it is compressed): close other programs"
            except Exception as e:
                state["error"] = e
        self.jpx_job, self.jpx_thread = job, threading.Thread(target=work, daemon=True)
        dlg = tk.Toplevel(self.root)
        dlg.title("Writing a new .jpx")
        dlg.transient(self.root)
        dlg.resizable(False, False)
        body = ttk.Frame(dlg, padding=14)
        body.pack(fill=tk.BOTH, expand=True)
        label = ttk.Label(body, text="Starting ...", width=74)
        label.pack(anchor=tk.W)
        bar = ttk.Progressbar(body, length=500, maximum=1000)
        bar.pack(fill=tk.X, pady=(8, 8))
        note = ttk.Label(body, text="The original .jpx is not changed. Stopping takes back what has been written.", style="Muted.TLabel")
        note.pack(anchor=tk.W)
        ttk.Button(body, text="Cancel", command=job.cancel.set).pack(side=tk.RIGHT, pady=(10, 0))
        dlg.protocol("WM_DELETE_WINDOW", job.cancel.set)
        dlg.geometry(f"+{self.root.winfo_rootx() + 200}+{self.root.winfo_rooty() + 160}")
        started = time.monotonic()
        self.jpx_thread.start()

        def clock(s):
            return f"{int(s) // 60}:{int(s) % 60:02d}"

        def poll():
            seconds = time.monotonic() - started
            if self.jpx_thread.is_alive():
                bar["value"] = 1000 * job.done / job.total
                left = f", about {clock(seconds * (job.total - job.done) / job.done)} left" if job.done >= 1 else ""
                label.config(text="Stopping, once this section is done ..." if job.cancel.is_set() else f"{job.where}   ({clock(seconds)}{left})")
                self.root.after(200, poll)
                return
            dlg.destroy()
            self.jpx_job = self.jpx_thread = None
            if state["stopped"]:
                self.status.config(text="Stopped; no new .jpx was made")
            elif state["error"] is not None:
                self.status.config(text="The new .jpx was not made")
                messagebox.showerror(title, f"The new .jpx could not be made (what was written is taken back):\n\n{state['error']}", parent=self.root)
            else:
                self.status.config(text=f"Wrote {os.path.basename(job.out_path)} in {clock(seconds)}")
                if ask_choice(self.root, "New .jpx saved", f"Saved in {clock(seconds)} ({size_text(os.path.getsize(job.out_path))}):\n\n{job.out_path}\n\n"
                              "Open it now?", [("Open it", "open"), ("Not now", None)]) == "open":
                    self.open_xlef(job.out_path)
        poll()

    def _make_subtracted(self, entries, base, adjust, amount, name, black, white, backgrounds, by_hand=False, edit=None, shifts=None,
                         had=0, grows=None):
        """Make the channel picked in the dialog, for each of `entries`, in the background, with a window showing how far it has got. black,
        white: its contrast (None: each section's own for the base channel). backgrounds: the adjustment channel's in each of the
        entries (None: estimated when its turn comes); by_hand: picked or typed. edit: the added channel it replaces (None in the list: it is
        added to that section).
        base, adjust, edit: the channels' numbers in each of the entries. had: how many sections were left out, as they have such a channel.
        shifts: the (x, y) pixels the adjustment channel is moved by in each of the entries (None: not moved). grows: how that changes within each tile
        (a .czi's only: see tile_match)."""
        grows = {id(e): g for e, g in zip(entries, grows or [])}
        shifts = {id(e): s for e, s in zip(entries, shifts or [])}
        backgrounds = {id(e): b for e, b in zip(entries, backgrounds)}
        title = "Subtract channels"
        numbers = {id(e): (b, a, None if edit is None else edit[k]) for k, (e, b, a) in enumerate(zip(entries, base, adjust))}
        skipped = [(e, channel_subtract.files_why_not(e, numbers[id(e)][:2], is_online_only)) for e in entries]
        ready = [e for e, why in skipped if why is None]
        skipped = [(e, why) for e, why in skipped if why is not None]
        if not ready:
            messagebox.showinfo(title, f"The channel can't be made: {skipped[0][1]}"
                                + (" (the same goes for the other sections)." if len(skipped) > 1 else "."), parent=self.root)
            return
        if skipped:
            lines = "\n".join(f"• {e.name}: {why}" for e, why in skipped[:10]) + ("\n..." if len(skipped) > 10 else "")
            if ask_choice(self.root, title, f"The channel can't be made in {len(skipped)} of the {len(entries)} sections:\n\n{lines}\n\n"
                          f"Add it to the other {len(ready)}?", [(f"Add it to {len(ready)}", "go"), ("Cancel", None)]) != "go":
                return
        if edit is not None and all(numbers[id(e)][2] is None for e in ready):
            edit = None
        written = lambda e: numbers[id(e)][2] is not None and bool(e.channels[numbers[id(e)][2]].derived["frames"])     # noqa: E731
        copied = self._copy_beside(ready[0]) if any(map(written, ready)) else None
        if copied and ask_choice(self.root, title, f"If {os.path.basename(copied)}, the copy with pyramids beside this experiment, was made "
                                 "after the channel, it uses the files that are about to be replaced, and can then no longer show the "
                                 "sections in full.\n\nReplace the channel?", [("Replace it", "go"), ("Cancel", None)]) != "go":
            return
        me = sys.modules[__name__]
        try:
            ready.sort(key=lambda e: self.img is None or self.img.entry is not e)       # (the section on show first: its new picture is waited for)
            tasks = [channel_subtract.Recipe(me, e, *numbers[id(e)][:2], amount, backgrounds[id(e)], by_hand, numbers[id(e)][2],
                                             shifts.get(id(e), (0, 0)), grows.get(id(e), (0, 0)) if e.czi else (0, 0)) for e in ready]
            lost = [t for t in tasks if None in t.sources]
            if lost:                        # (made from a channel written out by an earlier version)
                messagebox.showerror(title, "The channel can't be made from an added channel in these sections: it can't be told what that one "
                                     "is made of (was a channel renamed since?). Use the original channels.\n\n"
                                     + "\n".join(f"• {t.entry.name}" for t in lost[:12]), parent=self.root)
                return
            old_files = {} if edit is None else {id(t): self._derived_files(t.entry, t.entry.channels[t.replace]) for t in tasks if t.replace is not None}
        except OSError as err:
            messagebox.showerror(title, f"The channel could not be made: {err}", parent=self.root)
            return
        job = self.subtract_job = channel_subtract.Job(tasks)
        job.kept, job.look, job.old_files, job.left = [], (name, black, white), old_files, []
        started = time.monotonic()

        def finished():
            seconds = int(time.monotonic() - started)
            self.subtract_job = self.subtract_thread = None
            self._show_working("")
            n, new = len(job.kept), sum(t.replace is None for t in job.kept)
            did = " and ".join(f"{word} {k} section{'s' * (k != 1)}" for word, k in (("replaced in", n - new), ("added to", new)) if k)
            self.status.config(text=(f"\"{name}\" {did} in {seconds // 60}:{seconds % 60:02d}" if n else
                                     "No channel added" if edit is None else "The channel was not replaced") + (" (stopped)" if job.cancel.is_set() else "")
                                    + (f"; {had} skipped (already had a channel with this name)" if had else ""))
            if job.failed:
                messagebox.showerror(title, "The channel could not be added to these:\n\n"
                                     + "\n".join(f"• {t.entry.name}: {err}" for t, err in job.failed[:12]), parent=self.root)
            if job.left:
                messagebox.showwarning(title, "The channel is replaced, but these files of its old version could not be deleted:\n\n"
                                       + "\n".join(job.left[:12]), parent=self.root)
        if all(t.background is not None for t in tasks):       # (nothing to work out, so no window; but the files take a while on a network drive)
            self.subtract_thread = threading.Thread(target=job.run, daemon=True)
            self.subtract_thread.start()
            self.subtract_thread.join()

            def next_section():
                """One section's files at a time, so that the window answers in between (a .czi's are written all at once)."""
                if self.subtract_job is not job:            # (the app is closing: it has done the rest)
                    return
                left = job.finished.qsize()
                self._show_working("Working..." + (f" (section {len(tasks) - left + 1} of {len(tasks)})" if len(tasks) > 1 and not ready[0].czi else ""))
                self._subtract_finished(one=True)
                if job.finished.empty():
                    finished()
                else:
                    self.root.after(10, next_section)
            next_section()
            return
        self.subtract_thread = threading.Thread(target=job.run, daemon=True)
        dlg = tk.Toplevel(self.root)
        dlg.title("Adding a channel" if edit is None else "Replacing a channel")
        dlg.transient(self.root)
        dlg.resizable(False, False)
        body = ttk.Frame(dlg, padding=14)
        body.pack(fill=tk.BOTH, expand=True)
        label = ttk.Label(body, text="Starting ...", width=62)
        label.pack(anchor=tk.W)
        bar = ttk.Progressbar(body, length=440, maximum=max(1, job.total))
        bar.pack(fill=tk.X, pady=(8, 8))
        ttk.Label(body, text="The original channels are not changed." + (" Stopping keeps the sections finished so far." if len(tasks) > 1
                                                                          else ""), style="Muted.TLabel").pack(anchor=tk.W)
        ttk.Button(body, text="Cancel", command=job.cancel.set).pack(side=tk.RIGHT, pady=(10, 0))
        dlg.protocol("WM_DELETE_WINDOW", job.cancel.set)
        dlg.geometry(f"+{self.root.winfo_rootx() + 200}+{self.root.winfo_rooty() + 160}")
        self.subtract_thread.start()

        def poll():
            alive = self.subtract_thread.is_alive()         # (asked first: what it finished before that is then in the queue)
            bar["value"] = job.done
            if not job.finished.empty():                   # (showing the section takes a moment too: not with a bar that looks stuck)
                label.config(text="Showing the new channel ...")
                dlg.update_idletasks()
            self._subtract_finished()
            seconds = int(time.monotonic() - started)
            label.config(text=("Stopping ..." if job.cancel.is_set() else job.where()) + f"   ({seconds // 60}:{seconds % 60:02d})")
            if alive:
                self.root.after(60, poll)
                return
            dlg.destroy()
            finished()
        poll()

    def _shown_as(self, entry):
        """Every ImageEntry of the same image as `entry` (more than one: its project was closed and opened again meanwhile)."""
        key = os.path.normcase(entry.xlif_path)
        return list({id(e): e for e in [*self.entries.values(), entry] if os.path.normcase(e.xlif_path or "") == key
                     and (e.vsi or (None, None))[1] == (entry.vsi or (None, None))[1]}.values())

    @staticmethod
    def _same_made(a, b):
        """Two Channel objects are the same channel made in this viewer."""
        return (a.derived is not None and b.derived is not None and a.derived.get("id") == b.derived.get("id")
                and a.derived["frames"] == b.derived["frames"])

    def _show_working(self, text):
        """`text` over the image, on the screen at once, before something that the window can't answer during; "": taken away."""
        def draw():
            self.canvas.delete("working")
            if text:
                self._draw_words(text, "working")
        self._each_canvas(draw)
        self.root.update_idletasks()

    def _subtract_finished(self, one=False):
        """one: only the next section of them (a .czi's: all). The sections whose new channel is made: listed in each one's .xlif, and shown. (Here, not in the job's thread: Save writes the same
        files. Written at once, unlike edits.)"""
        job = self.subtract_job
        name, black, white = job.look
        ready = []
        while not job.finished.empty():
            t = job.finished.get_nowait()
            base = t.entry.channels[t.base if t.replace is None else t.replace]         # (whose color and contrast it takes)
            ch = Channel(name, base.lut, t.max_value, base.black if black is None else black, base.white if white is None else white)
            ch.derived = t.info()
            ready.append((t, ch))
            if one and not t.entry.czi:
                break
        in_czi = [(t, ch) for t, ch in ready if t.entry.czi]
        if in_czi:                          # (all in one file: written once)
            try:
                write_made_channels([(t.entry, t.entry.channels + [ch] if t.replace is None else
                                      t.entry.channels[:t.replace] + [ch] + t.entry.channels[t.replace + 1:]) for t, ch in in_czi])
            except Exception as err:
                job.failed += [(t, err) for t, _ in in_czi]
                ready = [r for r in ready if r not in in_czi]
        for t, ch in ready:
            if t.replace is not None:
                self._replace_finished(job, t, ch)
                continue
            try:
                if not t.entry.czi:
                    add_derived_channel(t.entry.xlif_path, ch)
            except Exception as err:
                job.failed.append((t, err))
                continue
            job.kept.append(t)
            for e in self._shown_as(t.entry):
                if any(self._same_made(c, ch) for c in e.channels):
                    continue
                old = tuple(c.name for c in e.channels)
                on = list(self.channels_on.get(old, ())) or [True] * len(old)
                on[t.base] = False              # (the new channel is shown in its place: both would add up)
                self.channels_on.setdefault(old + (name,), tuple(on + [True]))
                mine = copy.copy(ch)
                self._channels_replaced(e, lambda: attach_channel(e, mine))

    def _replace_finished(self, job, t, ch):
        """A section's added channel is made anew (see _subtract_finished): the new one takes its place, and the old one's files go."""
        name = job.look[0]
        i, was = t.replace, t.entry.channels[t.replace]
        try:
            if not t.entry.czi:
                own = len(t.entry.own_channels)
                replace_derived_channel(t.entry.xlif_path, i - own, ch, len(t.entry.channels) - own)
        except Exception as err:
            job.failed.append((t, err))
            return
        job.kept.append(t)
        for e in self._shown_as(t.entry):
            if i >= len(e.channels) or not self._same_made(e.channels[i], was):
                continue
            old = tuple(c.name for c in e.channels)
            mine = copy.copy(ch)

            def change():
                e.channels[i] = mine
                _place_channel(e, i, mine)
            if old in self.channels_on:
                self.channels_on[old[:i] + (name,) + old[i + 1:]] = self.channels_on[old]
            self._channels_replaced(e, change)
        try:
            self._discard(job.old_files[id(t)])
        except OSError:
            job.left += [f for f in job.old_files[id(t)] if os.path.exists(f)]

    def _channels_replaced(self, e, change):
        """change() adds a channel to section `e`, or takes one away: what was kept of its pixels is dropped, and it is shown anew."""
        shown = self.img is not None and self.img.entry is e
        if shown:
            self._close_image()
        kept = self.kept_images.pop(e, None)
        if kept is not None:
            kept.close()
        self.regions = [r for r in self.regions if r["entry"] is not e]
        self.unkept_previews.pop(e, None)
        if not e.czi:                       # (files may have gone with it)
            e.full_bytes = None
        change()
        if e.czi:
            _made_known(e)
        self.thumb_mask = {k: v for k, v in self.channels_on.items() if not all(v)}
        self._kept_changed()
        if shown:
            self.show_entry(e)
        item = self._item_of(e)
        if item is not None:
            self._label_item(item)
            self._refresh_thumbnails([item])

    def remove_channel(self, entry, ch):
        """Take a channel made in this viewer away again: off the section's .xlif, its files to the Recycle Bin."""
        title = "Remove channel"
        if ch not in entry.channels or self._save_running(title):
            return
        i = entry.channels.index(ch)
        try:
            marked = entry.cells if entry.cells is not None else cells.read(cells.cells_path(entry))
        except ValueError as err:
            messagebox.showerror(title, f"The cells marked on this section can't be read, so it can't be told whether they are in this "
                                        f"channel:\n\n{err}", parent=self.root)
            return
        n = sum(c.ch >= i for c in marked)
        if n:
            messagebox.showinfo(title, f"{n} cell{'s' * (n != 1)} {'is' if n == 1 else 'are'} marked in this channel"
                                       f"{' or one after it' if i + 1 < len(entry.channels) else ''}. Delete them in the Analysis panel first, "
                                       "then Save.", parent=self.root)
            return
        if self._built_in(entry, ch):
            messagebox.showinfo(title, f"\"{ch.name}\" can't be removed here: this section's pyramid was made after the channel, and has it "
                                       "built in. Switch it off instead.", parent=self.root)
            return
        files = self._derived_files(entry, ch)
        copied = self._copy_beside(entry) if files else None
        shared = (f"\n\nIf {os.path.basename(copied)}, the copy with pyramids beside this experiment, was made after the channel, it uses "
                  "the same files, and this section can then no longer be shown in full there." if copied else "")
        bin_there = has_recycle_bin(entry.xlif_path)
        where = "go to the Recycle Bin" if bin_there else "are deleted for good (this drive has no Recycle Bin; the channel can be made again)"
        if ask_choice(self.root, title, f"Remove \"{ch.name}\" ({ch.derived['base']} minus {100 * ch.derived['amount']:g}% of "
                      f"{ch.derived['adjust']}) from {entry.name}?\n\n{f'Its files {where}. ' if files else ''}The original channels stay as they are.{shared}",
                      [("Remove channel", "go"), ("Cancel", None)]) != "go":
            return
        self._show_working("Working...")
        try:
            if entry.czi:
                write_made_channels([(entry, [c for c in entry.channels if c is not ch])])
            else:
                made = [c for c in entry.channels if c.derived is not None]
                remove_derived_channel(entry.xlif_path, made.index(ch), len(made))
        except Exception as err:
            self._show_working("")
            messagebox.showerror(title, f"It could not be removed: {err}", parent=self.root)
            return

        def change():
            left = entry.channels[i + 1:]
            for z in range(entry.nz):
                for c in range(i, len(entry.channels)):
                    entry.files.pop((z, c), None)
                    entry.pages.pop((z, c), None)
            del entry.channels[i:]
            for c in left:
                attach_channel(entry, c)
        old = tuple(c.name for c in entry.channels)
        on = list(self.channels_on.get(old, ())) or [True] * len(old)
        now = old[:i] + old[i + 1:]
        # (Undo's steps name channels by their number: this section's are dropped)
        def kept(steps):
            steps = [(kind, [d for d in data if d[0] is not entry] if kind in ("range", "lut", "chname") else data)
                     for kind, data in steps if not (kind == "analysis" and data[0] is entry)]
            return [s for s in steps if s[1]]
        self.history, self.redone = kept(self.history), kept(self.redone)
        self.channels_on[now] = tuple(on[:i] + on[i + 1:]) if any(on[:i] + on[i + 1:]) else (True,) * len(now)
        self._channels_replaced(entry, change)
        try:
            self._discard(files)
            self.status.config(text=f"Removed the channel \"{ch.name}\" from {entry.name}")
        except OSError as err:
            messagebox.showwarning(title, f"The channel is removed, but its files could not be deleted:\n\n{err}", parent=self.root)

    def _written_channels(self, pid):
        """[(section, channel's number)] of a project's added channels that are written out as files, as they were before 2027."""
        entries = {os.path.normcase(e.xlif_path or ""): e for e in (self._entries_of(pid).values() if pid in self.projects else ())}.values()
        return [(e, i) for e in entries if channel_subtract.why_not(e) is None
                for i, c in enumerate(e.channels) if c.derived is not None and c.derived["frames"]]

    def convert_channels(self, pid=None):
        """A project's right-click menu > Free disk space from added channels: those of project `pid` (None: the selected one's) that were written out as files (by versions before 2027)
        are from now on worked out from the original channels, as new ones are. Each is first checked to come out the same, every pixel;
        then its files are deleted."""
        title, pid = "Free disk space", pid or self._pyramid_project()
        todo = self._written_channels(pid)
        if not todo or self._save_running(title):
            return
        for busy, what in ((self.subtract_job, "A channel is being added."), (self.pyramid_job, "Pyramids are being made."), (self.xlef_job, "An experiment is being copied."),
                           (self.check_job, "Pyramids are being checked.")):
            if busy is not None:
                messagebox.showinfo(title, what + " Wait until that is done.", parent=self.root)
                return
        name, copied = self.projects[pid]["name"], self._copy_beside(todo[0][0])
        if copied:
            messagebox.showinfo(title, f"This can't be done while {os.path.basename(copied)}, the copy with pyramids beside this experiment, is there: "
                                "it uses the same files.", parent=self.root)
            return
        files = {(id(e), i): self._derived_files(e, e.channels[i]) for e, i in todo}
        kept = len(todo)
        todo = [(e, i) for e, i in todo if files[(id(e), i)]]
        if not todo:
            messagebox.showinfo(title, f"The {kept} added channels of \"{name}\" use files of another experiment, so nothing can be freed here.", parent=self.root)
            return
        away = [e for e, i in todo if channel_subtract.files_why_not(e, range(i + 1), is_online_only)]
        if away:
            messagebox.showinfo(title, "Every pixel is compared before anything is deleted, but some full-resolution files are missing or online-only "
                                f"(download them first), e.g. those of {away[0].name}.", parent=self.root)
            return
        size = {k: sum(map(_size_or_0, fs)) for k, fs in files.items()}
        n, sections = len(todo), len({id(e) for e, _ in todo})
        bin_there = has_recycle_bin(todo[0][0].xlif_path)
        if ask_choice(self.root, title, f"{n} added channel{'s' * (n != 1)} in {sections} section{'s' * (sections != 1)} of \"{name}\" "
                      f"{'are' if n != 1 else 'is'} stored as separate image files, {size_text(sum(size.values()))} in all. The viewer can work "
                      "them out from the original channels instead, as it does for new ones.\n\nEach is compared with its files first, every pixel. "
                      "Only if they match are its files deleted" + (" (to the Recycle Bin)." if bin_there else ": for good, as this drive has no "
                      "Recycle Bin.") + " The original channels are not changed.\n\nVersions of this viewer older than this one will no longer show "
                      "these channels.", [("Check and free space", "go"), ("Cancel", None)]) != "go":
            return
        job = self.subtract_job = channel_subtract.ConvertJob(sys.modules[__name__], todo)
        good, freed, left = [], 0, []
        self.subtract_thread = threading.Thread(target=job.run, daemon=True)
        dlg = tk.Toplevel(self.root)
        dlg.title(title)
        dlg.transient(self.root)
        dlg.resizable(False, False)
        body = ttk.Frame(dlg, padding=14)
        body.pack(fill=tk.BOTH, expand=True)
        label = ttk.Label(body, text="Starting ...", width=70)
        label.pack(anchor=tk.W)
        bar = ttk.Progressbar(body, length=480, maximum=max(1, job.total))
        bar.pack(fill=tk.X, pady=(8, 8))
        ttk.Label(body, text="Canceling keeps what is done so far.", style="Muted.TLabel").pack(anchor=tk.W)
        ttk.Button(body, text="Cancel", command=job.cancel.set).pack(side=tk.RIGHT, pady=(10, 0))
        dlg.protocol("WM_DELETE_WINDOW", job.cancel.set)
        dlg.geometry(f"+{self.root.winfo_rootx() + 200}+{self.root.winfo_rooty() + 160}")
        started = time.monotonic()
        self.subtract_thread.start()

        def convert(e, i, recipe):
            nonlocal freed
            try:
                self._convert_channel(e, i, recipe)
            except Exception as err:
                job.failed.append((e, i, err))
                return
            good.append((e, i))
            gone = files[(id(e), i)]
            try:
                self._discard(gone)
            except OSError:
                left.extend(f for f in gone if os.path.exists(f))
            freed += size[(id(e), i)] - sum(map(_size_or_0, gone))

        def poll():
            alive = self.subtract_thread.is_alive()         # (asked first: what it finished before that is then in the queue)
            bar["value"] = job.done
            seconds = int(time.monotonic() - started)
            label.config(text=("Stopping ..." if job.cancel.is_set() else job.where()) + f"   ({seconds // 60}:{seconds % 60:02d})")
            while not job.finished.empty():
                convert(*job.finished.get_nowait())
            if alive:
                self.root.after(60, poll)
                return
            dlg.destroy()
            self.subtract_job = self.subtract_thread = None
            self.status.config(text=f"{len(good)} of {n} added channel{'s' * (n != 1)} converted, {size_text(freed)} freed"
                                    + (" (stopped)" if job.cancel.is_set() else ""))
            if job.failed:
                messagebox.showwarning(title, "These channels were left as they are, with their files:\n\n"
                                       + "\n".join(f"• {e.name}, {e.channels[i].name}: {err}" for e, i, err in job.failed[:12])
                                       + ("\n..." if len(job.failed) > 12 else ""), parent=self.root)
            if left:
                messagebox.showwarning(title, "These files are no longer used, but could not be deleted:\n\n" + "\n".join(left[:12]), parent=self.root)
        poll()

    def _convert_channel(self, entry, i, recipe):
        """Section `entry`'s channel number i, written out as files, is from now on worked out by `recipe`. Its name, color and contrast stay,
        also those changed and not saved yet (which stay so)."""
        was = entry.channels[i]
        new = {**{k: v for k, v in was.derived.items() if k != "found_recipe"}, "frames": {}, "levels": {}, "recipe": recipe, "id": uuid.uuid4().hex}
        saved = Channel(was.saved_name, was.saved_lut, was.max_value, was.saved_black, was.saved_white)
        saved.derived = new
        own = len(entry.own_channels)
        replace_derived_channel(entry.xlif_path, i - own, saved, len(entry.channels) - own)
        for e in self._shown_as(entry):
            if i >= len(e.channels) or e is not entry and not self._same_made(e.channels[i], was):
                continue
            mine = copy.copy(e.channels[i])
            mine.derived = dict(new)

            def change():
                e.channels[i] = mine
                _place_channel(e, i, mine)
            self._channels_replaced(e, change)

    # --- a .lif saved as an .xlef (this viewer only reads a .lif: the copy can be edited)

    def _is_lif_project(self, pid):
        root = self.projects.get(pid, {}).get("root")
        return root is not None and root.read_only and not root.vsi and not root.tiff

    def _xlef_source(self, pid):
        """What project `pid` is, if it can be saved as an .xlef: ".lif", ".czi" or ".jpx"; else None."""
        if self._is_lif_project(pid):
            return ".lif"
        project = self.projects.get(pid, {})
        if project.get("root") is None:
            return None
        return ".czi" if czi_reader.is_czi(project["path"]) else ".jpx" if jpx_reader.is_jpx(project["path"]) else None

    def _viewing_edits(self, pid):
        """The images of .lif project `pid` changed while it was viewed (annotations, color maps, contrast, flips: kept only for
        viewing, as nothing is written into a .lif), by item."""
        return {i: e for i, e in self._entries_of(pid).items()
                if e.annotations_changed or e.luts_changed or e.contrast_changed or e.flip_changed or e.channel_names_changed
                or e.cells or (e.cells is None and os.path.exists(cells.cells_path(e)))}

    def _xlef_copy_of(self, lif_path):
        """The .xlef this .lif was saved as (where Save as .xlef put it, remembered in the settings; or the default place beside it,
        lif_to_xlef.target_paths), if it is still there; or None."""
        saved = self.settings.get("xlef_copies", {}).get(os.path.normcase(os.path.abspath(lif_path)))
        if saved and os.path.isfile(saved):
            return saved
        return lif_to_xlef.existing_copy(lif_path)

    def _remember_xlef_copy(self, lif_path, xlef_path):
        copies = self.settings.setdefault("xlef_copies", {})
        copies[os.path.normcase(os.path.abspath(lif_path))] = xlef_path
        for k in [k for k, v in copies.items() if not os.path.isfile(v)]:     # (copies deleted since)
            del copies[k]
        self._save_settings()

    def _ask_xlef_target(self, lif_path, title="Save as .xlef", here=None, name=None):
        """A Save dialog for the copy's place and name (proposed: the .lif's folder and name). The copy is a new folder of that name
        holding <name>.xlef, the folder and the experiment named alike, as LAS X lays one out (see lif_to_xlef.named_paths). A name
        Windows doesn't allow, or a folder of that name with files in it, is refused, saying why, and asked again. (the new .xlef,
        its folder), or None if cancelled. here, name: other ones to propose."""
        here = here or os.path.dirname(os.path.abspath(lif_path))
        name = name or os.path.splitext(os.path.basename(lif_path))[0]
        while True:
            chosen = filedialog.asksaveasfilename(
                parent=self.root, title=f"{title}: the name for the copy's folder and its .xlef", initialdir=here,
                initialfile=name, defaultextension=".xlef", filetypes=[("LAS X experiment", "*.xlef")], confirmoverwrite=False)
            if not chosen:
                return None
            here, name = os.path.dirname(os.path.abspath(chosen)), os.path.basename(chosen)
            if name.lower().endswith(".xlef"):
                name = name[:-5]
            try:
                return lif_to_xlef.named_paths(here, name)
            except ValueError as e:
                messagebox.showerror(title, str(e), parent=self.root)

    # --- an .xlef saved as another (Save as), and copying files for it or for sections dragged into another project

    def _is_xlef_project(self, pid):
        root = self.projects.get(pid, {}).get("root")
        return root is not None and not root.read_only and self.projects[pid]["path"].lower().endswith(".xlef")

    def save_project_as(self, pid):
        """Save as, for an .xlef: the whole experiment copied into a new folder, under a new name (see project_copy.Plan), then open in place of
        the old one. What isn't saved yet goes into the copy only: the project open here is pointed at the copied files, then saved."""
        title = "Save as"
        if self.xlef_job is not None or self.pyramid_job is not None or self.subtract_job is not None:
            messagebox.showinfo(title, "Files are being written already (a copy, pyramids or an added channel). Try again when that is done.",
                                parent=self.root)
            return
        name, path = self.projects[pid]["name"], self.projects[pid]["path"]
        away = [e.name for i, e in self.entries.items() if self.home.get(i) == pid != self._project_of(i)]
        if away:
            messagebox.showinfo(title, f"Sections of \"{name}\" were dragged into another project ({', '.join(away[:5])}"
                                       f"{' and more' if len(away) > 5 else ''}). Save or undo that first.", parent=self.root)
            return
        folder = os.path.dirname(os.path.abspath(path))
        alone = os.path.basename(folder).lower() == name.lower()        # (its folder is its own: the new one goes beside it)
        target = self._ask_xlef_target(path, title, os.path.dirname(folder) if alone else folder, name + " copy")
        if target is None:
            return
        xlef, folder = target
        gone = [i for i in self.deleted if self.home.get(i) == pid]
        self.root.config(cursor="watch")
        self.status.config(text=f"Looking at the files of {name} ...")
        self.root.update_idletasks()
        try:
            plan = project_copy.Plan(path, xlef, [self.deleted[i].xlif_path for i in gone])
            free = self._free_space(folder)
        except (OSError, ValueError) as e:
            messagebox.showerror(title, f"\"{name}\" can't be copied:\n\n{e}", parent=self.root)
            return
        finally:
            self.root.config(cursor="")
            self.status.config(text="")
        if free < plan.bytes + (1 << 30):
            messagebox.showerror(title, f"Not enough room on that drive: the copy needs about {size_text(plan.bytes)}, and {size_text(free)} is "
                                        "free.", parent=self.root)
            return
        dragged_in = [i for i in self._project_items(pid) if i in self.entries and self.home.get(i) != pid]
        message = (f"This copies all of \"{name}\" ({len(plan.copies):,} files, {size_text(plan.bytes)}) into a new folder:\n\n{folder}\n\n"
                   "The copy is then open here in place of the original."
                   + (" Changes not saved yet go into the copy only; the original stays as it was last saved."
                      if self._any_unsaved(pid) else " The original is not changed."))
        if dragged_in:
            message += (f"\n\n{len(dragged_in)} section{'s' * (len(dragged_in) != 1)} moved into it from another project: you are asked next "
                        "whether to go ahead with that.")
        if plan.online:
            message += f"\n\n{size_text(plan.online)} of it is online-only, and is downloaded from OneDrive first."
        if plan.missing:
            message += (f"\n\n{len(plan.missing)} file{'s' * (len(plan.missing) != 1)} the experiment refers to can't be found, and will be missing in "
                        "the copy too: " + ", ".join(os.path.basename(p) for p in plan.missing[:4]) + (", ..." if len(plan.missing) > 4 else ""))
        if ask_choice(self.root, title, message, [("Save as", "save"), ("Cancel", None)]) != "save":
            return
        if not self._run_copy(plan.copies, title, f"Copying \"{name}\"") or pid not in self.projects:
            return
        # The open project now stands for the copy: Save then writes what wasn't saved into it.
        for i in gone:                                      # (left out of the copy; its lists of contents, written by Save, leave them out too)
            if self.tree.exists(i):
                self.tree.delete(i)
            for d in (self.deleted, self.home, self.entries):
                d.pop(i, None)
        root = self.projects[pid]["root"]
        todo = [root]
        while todo:                                         # (what its files list, whether or not shown now)
            f = todo.pop()
            f.path, f.parent_file = plan.new_path(f.path), plan.new_path(f.parent_file)
            for c in f.children:
                if isinstance(c, FolderEntry):
                    todo.append(c)
                else:
                    point_at(c, plan.new_path)
                    c.parent_file = plan.new_path(c.parent_file)
        self.projects[pid].update(path=xlef, name=os.path.splitext(os.path.basename(xlef))[0])
        root.name = root.saved_name = load_name(xlef) or root.name
        self._structure_changed()
        if self._any_unsaved(pid):
            self.save_annotations([pid], confirmed=True)
        for _, new, _ in plan.copies:                       # (backups of files just made: nothing to go back to)
            if new.lower().endswith(project_copy.XML):
                try:
                    os.remove(new + BACKUP_SUFFIX)
                except OSError:
                    pass
        if pid in self.projects:                            # (else read again by Save already)
            if self._any_unsaved(pid):                      # (stopped at a question, or not all could be written: it said so)
                self.add_recent(xlef)
                self._projects_changed()
                self.status.config(text=f"Saved as {xlef}, but for the changes marked *")
                return
            self.close_project(pid, ask=False)
            self.open_xlef(xlef, offer_pyramids=False)
        self.status.config(text=f"Saved as {xlef}")

    @staticmethod
    def _free_space(folder):
        while not os.path.isdir(folder) and os.path.dirname(folder) != folder:     # (the nearest folder there is: a new one isn't yet)
            folder = os.path.dirname(folder)
        return shutil.disk_usage(folder).free

    def _run_copy(self, copies, title, what):
        """Copy files (see project_copy.Job) in a thread, behind a window with the progress and a Cancel button, and wait for it. True when
        done; False if it was stopped or failed (said so), with nothing of it left."""
        state = {}
        try:
            job = project_copy.Job(copies)
        except OSError as e:
            messagebox.showerror(title, f"Nothing was copied:\n\n{e}", parent=self.root)
            return False

        def work():
            try:
                job.run()
            except Exception as e:
                state["error"] = e
            state["finished"] = True
        dlg = tk.Toplevel(self.root)
        dlg.title(title)
        dlg.transient(self.root)
        dlg.resizable(False, False)
        body = ttk.Frame(dlg, padding=14)
        body.pack(fill=tk.BOTH, expand=True)
        ttk.Label(body, text=what).pack(anchor=tk.W)
        label = ttk.Label(body, text="Starting ...", width=66)
        label.pack(anchor=tk.W, pady=(4, 0))
        bar = ttk.Progressbar(body, length=460, maximum=1000)
        bar.pack(fill=tk.X, pady=(8, 0))
        ttk.Button(body, text="Cancel", command=job.cancel.set).pack(side=tk.RIGHT, pady=(10, 0))
        dlg.protocol("WM_DELETE_WINDOW", job.cancel.set)
        dlg.bind("<Escape>", lambda e: job.cancel.set())
        dlg.geometry(f"+{self.root.winfo_rootx() + 200}+{self.root.winfo_rooty() + 160}")
        hold_input(dlg)                  # (nothing is changed in the viewer meanwhile)
        self.xlef_job, self.xlef_thread = job, threading.Thread(target=work, daemon=True)
        started = time.monotonic()
        self.xlef_thread.start()

        def poll():
            if state.get("finished"):
                dlg.destroy()
                return
            seconds = time.monotonic() - started
            bar["value"] = 1000 * job.done / job.total if job.total else 0
            left = f", about {duration_text(seconds * (job.total - job.done) / job.done)} left" if job.done and seconds > 5 else ""
            label.config(text="Stopping ..." if job.cancel.is_set() else f"{size_text(job.done)} of {size_text(job.total)}{left}")
            dlg.after(150, poll)
        poll()
        if not state.get("finished"):
            self.root.wait_window(dlg)
        self.xlef_job = self.xlef_thread = None
        error = state.get("error")
        if error is None and state.get("finished"):
            return True
        if job.cancel.is_set() or not state.get("finished"):        # (stopped, or the viewer was closed)
            try:
                self.status.config(text="Stopped; nothing of the copy was kept")
            except tk.TclError:
                pass
            return False
        messagebox.showerror(title, f"This could not be copied (what was written is taken back):\n\n{error}", parent=self.root)
        return False

    def _free_name(self, entry, parent, item=None, taken=()):
        """(its own name, its name there) for image `entry`, dragged under `parent` from another project: its own, or if one there has that
        (or it is in `taken`: lower case), with a number: "Section 1-2". (A number given so before is not added to: see _name_dragged.)"""
        name, given = getattr(entry, "dragged_name", None) or (entry.name, entry.name)
        name = name if entry.name == given else entry.name
        others = {(self.entries.get(k) or self.folders.get(k)).name.lower() for k in self.tree.get_children(parent) if k != item} | set(taken)
        new, n = name, 1
        while new.lower() in others:
            n += 1
            new = f"{name}-{n}"
        return name, new

    @staticmethod
    def _name_dragged(entry, names):
        """Give a dragged image its name there (names: its own, and the one it gets: see _free_name)."""
        entry.dragged_name, entry.name = names, names[1]

    def _taken_uuid(self, item):
        """(its id, a new one) if the project image `item` was dragged into lists one with the same id already (as when one project was made
        from the other); else None."""
        entry, pid = self.entries[item], self._project_of(item)
        own = (getattr(entry, "ref_uuid", "") or "").lower()
        if own and any((getattr(e, "ref_uuid", "") or "").lower() == own for i, e in self._entries_of(pid).items() if i != item):
            return entry.ref_uuid, str(uuid.uuid4())
        return None

    def _put_back(self, item):
        """An image that could not go to the project it was dragged into: back in the list where it was read from."""
        entry, home = self.entries[item], self.home[item]
        folder = next((k for k, o in [(home, self._container(home))] + list(self.folders.items())
                       if o is not None and entry in o.children), home)
        self._place(item, folder, self._container(folder).children.index(entry) if entry in self._container(folder).children else 0)

    def _plan_copies(self, to_copy, moving, failed):
        """Save, for the images copied from another project (`to_copy`: see _insert_copy), and those moved to one on another drive (`moving`: a
        move there is a copy, then the originals deleted): (jobs, the files to copy), for _run_copy or _copy_behind, then _use_copies; None if
        there is no room, or the download they need was declined (nothing is changed). A copy that can't be planned (said in `failed`) is taken
        out of the list; an image to move is left to _save_structure, which says why."""
        jobs, copies, taken = [], [], set()
        for item in to_copy + moving:
            entry, pid, move = self.entries[item], self._project_of(item), item in moving
            ids = self._taken_uuid(item)
            source = self.projects[self.home[item]]["path"] if move else entry.copy_of[0]
            try:
                plan, moved = plan_move_image(entry, os.path.dirname(source), self._container(
                    self.tree.parent(item)).path, os.path.dirname(self.projects[pid]["path"]), taken, ids)
                texts = {os.path.normcase(a): (text, _read_text(a)[1]) for kind, a, text in plan if kind == "text"}
            except (OSError, ValueError) as err:
                if not move:
                    failed.append(f"copying {entry.name}: {err} (it was taken out of the list again)")
                    self._remove_copy(item)
                continue
            mine = [(a, b, texts.get(os.path.normcase(a))) for kind, a, b in plan if kind == "move" and (move or not a.lower().endswith(".bak"))]
            taken |= {os.path.normcase(b) for _, b, _ in mine}
            jobs.append(types.SimpleNamespace(item=item, entry=entry, moved=moved, ids=ids, move=move, files=[a for a, _, _ in mine]))
            copies += mine
        if not copies:
            return jobs, copies
        need, online = sum(os.path.getsize(a) for a, _, _ in copies), sum(os.path.getsize(a) for a, _, _ in copies if is_online_only(a))
        room = {}
        for _, b, _ in copies:
            room.setdefault(os.path.splitdrive(b)[0].lower(), b)
        free = min(self._free_space(os.path.dirname(b)) for b in room.values())
        if free < need + (1 << 30):
            messagebox.showerror("Save changes", f"Nothing was saved: copying these sections needs about {size_text(need)}, and {size_text(free)} "
                                                 "is free on that drive.", parent=self.root)
            return None
        if online > AUTO_DOWNLOAD_MAX and ask_choice(
                self.root, "Download from OneDrive?", f"{size_text(online)} of the sections to copy is online-only: copying them downloads it "
                "from OneDrive first.", [("Download and copy", "go"), ("Cancel (save nothing)", None)]) != "go":
            return None
        return jobs, copies

    def _use_copies(self, jobs):
        """The files of these images are copied (see _plan_copies): the images are pointed at the copies, so that what else Save writes of them
        goes there. Returns (the images copied, {item: (the project it left, its .xlif there, its files there)} of those moved)."""
        apart = {}
        for j in jobs:
            entry = j.entry
            if j.move:
                apart[j.item] = (self.home[j.item], entry.xlif_path, j.files)
            point_at(entry, lambda p: j.moved.get(os.path.normcase(p), j.moved.get(os.path.normcase(_real_case(p)), p)))      # noqa: B023
            if j.ids:
                entry.ref_uuid = j.ids[1]
            if not j.move:
                entry.copy_of = None
        done = [j.entry for j in jobs if not j.move]        # (they are there now: Undo can't take that back)

        def kept(steps):
            steps = [(k, kept(d)) if k == "several" else (k, d) for k, d in steps if k != "copied" or d[1] not in done]
            return [s for s in steps if s[0] != "several" or s[1]]
        self.history, self.redone = kept(self.history), kept(self.redone)
        return done, apart

    # ---- copying while the viewer is used

    STRUCTURAL = ("move", "several", "copied", "delete")        # (steps of Undo that can't be taken while a save is copying files)

    def _save_running(self, title=None):
        """True while a save is copying files in the background: said so (title: in a box; else in the status line). The list must stay as it
        was when the save began, and no other files of the projects may be written."""
        if self.save_job is None:
            return False
        text = "Sections are still being copied (a save is running). This can be done when that is finished, or stopped."
        if title:
            messagebox.showinfo(title, text, parent=self.root)
        else:
            self.status.config(text=text)
        return True

    @staticmethod
    def _edits(e, apart=False):
        """What can be changed of an image while a save runs, as it is now (apart: a copy of its own of what is edited in place)."""
        return types.SimpleNamespace(channels=[(c.name, c.lut, c.black, c.white) for c in e.channels], flip=(e.flipped, e.rotated),
                                     annotations=copy.deepcopy(e.annotations) if apart else e.annotations, annotated=e.annotations_changed,
                                     cells=e.cells, marked=e.cells_changed)

    @staticmethod
    def _set_edits(e, s, since=None):
        """Put them (back). since: those that were saved meanwhile: only what is different from them is unsaved."""
        for c, (name, lut, black, white) in zip(e.channels, s.channels):
            c.name, c.lut, c.black, c.white = name, lut, black, white
        e.flipped, e.rotated = s.flip
        if since is None or not XlefViewer._same_annotations(s, since):
            e.annotations, e.annotations_changed = s.annotations, s.annotated if since is None else True
        if since is None or s.cells is not since.cells:
            e.cells, e.cells_changed = s.cells, s.marked if since is None else True

    @staticmethod
    def _same_annotations(a, b):
        return [vars(x) for x in a.annotations] == [vars(x) for x in b.annotations]

    @staticmethod
    def _same_edits(a, b):
        return a.channels == b.channels and a.flip == b.flip and a.cells is b.cells and XlefViewer._same_annotations(a, b)

    def _copy_behind(self, copies, todo, n):
        """Copy the files a save needs in a thread, with the progress under the picture, while the viewer goes on being used; then the rest of
        the save (_finish_save), which writes the projects as they were when it began: what is changed meanwhile stays unsaved."""
        try:
            job = project_copy.Job(copies)
        except OSError as e:
            messagebox.showerror("Save changes", f"Nothing was saved:\n\n{e}", parent=self.root)
            return
        state = {}

        def work():
            try:
                job.run()
            except BaseException as e:
                state["error"] = e
            state["finished"] = True
        job.state = state
        job.only = {p for p in todo.only if self._unsaved_names(p) or self._linked_projects([p]) - {p}}       # (what is saved: not to be closed meanwhile)
        job.before = {e: self._edits(e, apart=True) for i, e in self.entries.items() if self._project_of(i) in todo.only}
        row = self.save_row = ttk.Frame(self.status.master)
        label = ttk.Label(row, text="")
        ttk.Button(row, text="Stop saving", command=job.cancel.set).pack(side=tk.RIGHT, padx=(6, 0))
        bar = ttk.Progressbar(row, length=220, maximum=1000)
        bar.pack(side=tk.RIGHT, padx=(6, 0))
        label.pack(side=tk.LEFT, fill=tk.X, expand=True)
        row.pack(fill=tk.X, pady=(2, 2), after=self.status)
        self.save_job = self.xlef_job = job
        self.xlef_thread = threading.Thread(target=work, daemon=True)
        started = time.monotonic()
        self.xlef_thread.start()
        self._update_annotations_check()
        what = f"Saving: copying {n} section{'s' * (n != 1)}"

        def poll():
            if self.save_job is not job:
                return                              # (stopped already, by closing the viewer)
            if state.get("finished"):
                if "error" not in state and not job.cancel.is_set() and self._hands_busy():
                    label.config(text="Saving: copied; the rest follows once this is finished")
                    self.root.after(300, poll)
                    return
                self._copied_behind(todo)
                return
            seconds = time.monotonic() - started
            bar["value"] = 1000 * job.done / job.total if job.total else 0
            left = f", about {duration_text(seconds * (job.total - job.done) / job.done)} left" if job.done and seconds > 5 else ""
            label.config(text="Stopping ..." if job.cancel.is_set() else f"{what}: {size_text(job.done)} of {size_text(job.total)}{left}")
            self.root.after(200, poll)
        poll()

    def _hands_busy(self):
        """In the middle of something that the end of a save would cut short: a question or dialog, a drag, a name being typed."""
        if QUESTIONS["open"] or self.drag_item is not None or self.thumb_grid.press is not None or self.rename_box is not None or self.ann_drag is not None:
            return True
        try:
            return bool(self.root.tk.call("grab", "current", self.root._w))
        except tk.TclError:
            return False

    def _save_copying_over(self):
        """The background copying is over: its progress goes, and the list can be changed again."""
        job, self.save_job = self.save_job, None
        self.xlef_job = self.xlef_thread = None
        self.save_row.destroy()
        self._update_annotations_check()
        return job

    def _stop_saving(self):
        """Stop the copying, and wait until what it wrote is taken back. Nothing has been saved then; everything is as unsaved as before."""
        job, thread = self.save_job, self.xlef_thread
        job.cancel.set()
        thread.join(30)
        if "error" not in job.state:                # (it was just done)
            job.take_back()
        self._save_copying_over()

    def _copied_behind(self, todo):
        job = self._save_copying_over()
        error = job.state.get("error")
        if error is None and (job.cancel.is_set() or not self._files_free_for_moving()):
            job.take_back()
            error = project_copy.Cancelled()
        if error is not None:
            if isinstance(error, project_copy.Cancelled):
                self.status.config(text="Stopped: nothing was saved, and nothing of the copy was kept")
            else:
                messagebox.showerror("Save changes", f"Nothing was saved, as this could not be copied (what was written is taken back):\n\n{error}",
                                     parent=self.root)
            if todo.failed:
                messagebox.showerror("Some changes not saved", "\n".join(todo.failed), parent=self.root)
            return
        later = {}                  # image -> (its changes made meanwhile, what is saved now)
        for e, was in job.before.items():
            now = self._edits(e)
            if e in self.entries.values() and not self._same_edits(now, was):
                later[e] = (now, was)
                self._set_edits(e, was)
        self.root.config(cursor="watch")
        self.status.config(text="Saving ...")
        self.root.update_idletasks()
        try:
            self._finish_save(todo, later)
        finally:
            self.root.config(cursor="")

    def _insert_copy(self, item, parent, index, names):
        """A section of one project copied into another: a second image in the list, as `item` is now (its changes not saved yet too), whose files
        Save copies (see _copy_dragged). Until then it shows the other project's files, and nothing writes to them."""
        entry, pid = copy.deepcopy(self.entries[item]), self._project_of(item)
        entry.copy_of = self.projects[pid]["path"], self.projects[pid]["name"]
        entry.undo, entry.parent_file = [], None
        self._name_dragged(entry, names)
        new = self.tree.insert(parent, tk.END, text=entry.name)
        for marked in (self.item_cloud, self.item_missing):
            if item in marked:
                marked.add(new)
        self._put_copy(new, entry, parent, index)
        self._did("copied", (new, entry, parent, index))
        return new

    def _put_copy(self, item, entry, parent, index):
        self.entries[item], self.home[item] = entry, self._project_of(parent)
        self._place(item, parent, index)
        self._structure_changed(members=True)
        self._label_item(item)

    def _remove_copy(self, item):
        """A copy not saved yet out of the list again: it has no files of its own. Returns what puts it back (see _go_back)."""
        data = self._take_out(item)
        del self.deleted[item]
        self.home.pop(item, None)
        self._structure_changed(members=True)
        return data

    def _bring_3d_settings(self, entry, name, source, target):
        """The z-stack view's settings of an image brought from experiment `source` into `target`'s file, under its name there."""
        import stack_view
        settings = stack_view.read_project3d(stack_view.project3d_path(source)).get("stacks", {}).get(name)
        there = stack_view.project3d_path(target)
        if settings is not None and entry.name not in stack_view.read_project3d(there).get("stacks", {}):
            stack_view.write_project3d(there, entry.name, settings)

    def save_as_xlef(self, pid):
        """Ask where (the folder to put the copy's own new folder in, see _ask_xlef_target), then save .lif project `pid` as an .xlef
        there (see lif_to_xlef), in the background, with a window to show how far it has got; then write into the copy what was
        changed while viewing the .lif, and offer to open it. A .czi likewise (see czi_to_xlef), and a .jpx, whose sections to copy are asked first."""
        if self.xlef_job is not None:
            messagebox.showinfo("Save as .xlef", "A file is being saved as .xlef already.", parent=self.root)
            return
        path, name = self.projects[pid]["path"], self.projects[pid]["name"]
        kind = self._xlef_source(pid)
        entries = list(self._entries_of(pid).values())
        copy_path = self._xlef_copy_of(path)
        if copy_path:
            pick = ask_choice(self.root, "Saved as .xlef already", f"This {kind} was saved as an .xlef before:\n\n{copy_path}",
                              [("Open it", "open"), ("Save another copy", "again"), ("Cancel", None)])
            if pick == "open":
                self._open_copy_instead(pid, copy_path)
            if pick != "again":
                return
        trim, need = False, None
        if kind == ".jpx":
            picked = JpxCopyDialog(self.root, path, entries, self._selected_entries(pid)).result
            if picked is None:
                return
            entries, trim, need = picked
        target = self._ask_xlef_target(path)
        if target is None:
            return
        xlef, folder = target
        try:
            if need is None:
                need = lif_to_xlef.needed_bytes(path) if kind == ".lif" else czi_to_xlef.needed_bytes([czi_to_xlef.picture(e) for e in entries])
            where = folder
            while not os.path.isdir(where) and os.path.dirname(where) != where:     # (the nearest folder there is: the new one isn't yet)
                where = os.path.dirname(where)
            free = shutil.disk_usage(where).free
        except OSError as e:
            messagebox.showerror("Save as .xlef", f"Can't find out how much room there is in {folder}:\n\n{e}", parent=self.root)
            return
        if free < need + (1 << 30):
            messagebox.showerror("Save as .xlef", f"Not enough room on that drive: the copy needs about {size_text(need)}, "
                                                  f"and {size_text(free)} is free.", parent=self.root)
            return
        seconds = need / XLEF_COPY_RATE
        time_text = "a minute or two" if seconds < 90 else f"roughly {max(2, round(seconds / 60))} minutes"
        edits = self._viewing_edits(pid)
        if kind in (".czi", ".jpx"):
            outlines = sum(a.kind in ("polygon", "polyline") for e in entries for a in e.annotations)
            message = (f"This writes a copy of \"{name}\" as an .xlef experiment, in this folder:\n\n{folder}\n\n"
                       f"{'Each of its ' + str(len(entries)) + ' images' if len(entries) != 1 else 'Its image'} is written as uncompressed TIFF files, at full resolution, with a pyramid: about "
                       f"{size_text(need)} of disk space (the {kind} is {size_text(os.path.getsize(path))}) and {time_text}.\n\n"
                       + ("These are the .jpx's pictures: turned to fit the stack, and compressed with a little loss. For exact measurements of "
                          "brightness, use the original scans.\n\n" if kind == ".jpx" else "") +
                       f"The {kind} itself is not changed. " + ("In the copy, new channels can be made (File > Subtract channels). " if kind == ".jpx" else
                                                         "Channels made by subtraction become channels like the others. ") + "Names, colors, "
                       "contrast, flips, annotations and marked cells go along; the microscope's settings do not."
                       + (f"\n\n{outlines} ImageJ outline{'s' * (outlines != 1)} can't go along: LAS X's files have no place for them."
                          if outlines else "")
                       + ("\n\nOnly what is shown is copied: the first of the time points (or angles, ...)."
                          if kind == ".czi" and czi_reader.slide(path).others else ""))
        else:
            message = (f"This writes a copy of \"{name}\" as an .xlef experiment, in this folder:\n\n{folder}\n\n"
                       f"Every image's pixels are copied into TIFF files, as LAS X saves an .xlef (LAS X's reduced copies too), so it takes "
                       f"about {size_text(need)} of disk space and {time_text} on a hard disk.\n\n"
                       f"The .lif itself is not changed. The copy can be edited and saved (annotations, color maps, contrast, flips, names, "
                       f"the order of the list), opens more quickly, and opens in LAS X too."
                       + (f"\n\nWhat was changed while viewing the .lif ({len(edits)} image{'s' * (len(edits) != 1)}) is written into the copy."
                          if edits else ""))
        if ask_choice(self.root, "Save as .xlef?", message, [("Save as .xlef", "save"), ("Cancel", None)]) != "save":
            return
        self._run_save_as_xlef(pid, xlef, entries if kind == ".jpx" else None, trim)

    def _selected_entries(self, pid):
        """The images of project `pid` selected in the list (those in the folders selected, too; none, if the project itself is)."""
        mine, out = self._entries_of(pid), []
        for item in self.tree.selection():
            if item in mine:
                out.append(mine[item])
        return out

    def _run_save_as_xlef(self, pid, xlef_path, entries=None, trim=False):
        """Save the .lif (or .czi) as an .xlef in a thread and show a window with the progress and a Cancel button; when done, write the viewing
        edits into the copy and offer to open it in place of the .lif. entries, trim: a .jpx's sections to copy, and whether without the blank
        canvas around them."""
        state = {"done": 0, "total": 0, "name": "", "finished": False, "result": None, "error": None}
        lif_path, kind = self.projects[pid]["path"], self._xlef_source(pid)
        progress = lambda d, t, n: state.update(done=d, total=t, name=n)
        if kind in (".czi", ".jpx"):
            entries = entries or list(self._entries_of(pid).values())       # (as they are at the end, should the project be closed meanwhile)
            for e in entries if trim else ():
                if e.cells is None:             # (those saved beside it, not read yet: the trimming leaves them in)
                    try:
                        e.cells = e.cells_saved = cells.read(cells.cells_path(e), (e.width, e.height))
                    except (OSError, ValueError):
                        pass                    # (said at the end: see _copy_viewing_edits)
            job = czi_to_xlef.Job(lif_path, [czi_to_xlef.picture(e, trim) for e in entries], progress=progress, xlef_path=xlef_path)
        else:
            entries = None
            job = lif_to_xlef.Job(lif_path, progress=progress, xlef_path=xlef_path)

        def work():
            try:
                state["result"] = job.run()
            except lif_to_xlef.Cancelled:
                state["result"] = None
            except Exception as e:
                state["error"] = e
            state["finished"] = True
        self.xlef_job = job
        self.xlef_thread = threading.Thread(target=work, daemon=True)
        started = time.monotonic()
        dlg = tk.Toplevel(self.root)
        dlg.title("Saving as .xlef")
        dlg.transient(self.root)
        dlg.resizable(False, False)
        body = ttk.Frame(dlg, padding=14)
        body.pack(fill=tk.BOTH, expand=True)
        label = ttk.Label(body, text="Starting ...", width=66)
        label.pack(anchor=tk.W)
        bar = ttk.Progressbar(body, length=460, maximum=1000)
        bar.pack(fill=tk.X, pady=(8, 8))
        ttk.Label(body, text=f"The {kind} itself is not changed. Stopping takes back what has been written.",
                  style="Muted.TLabel").pack(anchor=tk.W)
        button = ttk.Button(body, text="Cancel", command=job.cancel.set)
        button.pack(side=tk.RIGHT, pady=(10, 0))
        dlg.protocol("WM_DELETE_WINDOW", job.cancel.set)
        dlg.geometry(f"+{self.root.winfo_rootx() + 200}+{self.root.winfo_rooty() + 160}")
        self.xlef_thread.start()

        def clock(s):
            s = int(s)
            return f"{s // 60}:{s % 60:02d}"

        def poll():
            done, total = state["done"], state["total"]
            seconds = time.monotonic() - started
            bar["value"] = 1000 * done / total if total else 0
            left = f", about {clock(seconds * (total - done) / done)} left" if done and seconds > 5 else ""
            if job.cancel.is_set():
                text = "Stopping ..."
            elif total:
                text = f"{state['name']}: {done / 1e9:.1f} of {total / 1e9:.1f} GB"
            else:
                text = f"Reading the {kind} ..."
            label.config(text=f"{text}   ({clock(seconds)}{left})")
            self.status.config(text=f"Saving as .xlef: {done / 1e9:.1f} of {total / 1e9:.1f} GB ...")
            if not state["finished"]:
                self.root.after(300, poll)
                return
            dlg.destroy()
            self.xlef_job = self.xlef_thread = None
            if state["error"] is not None:
                self.status.config(text="Saving as .xlef failed")
                messagebox.showerror("Save as .xlef", f"The {kind} could not be saved as .xlef (what was written is taken back):\n\n"
                                                      f"{state['error']}", parent=self.root)
                return
            if state["result"] is None:
                self.status.config(text="Saving as .xlef stopped; nothing was kept")
                return
            self._remember_xlef_copy(lif_path, state["result"])
            failed = self._copy_viewing_edits(pid, job.written, entries, getattr(job, "crops", {})) if entries or pid in self.projects else []
            self.status.config(text=f"Saved as .xlef in {clock(seconds)}")
            if failed:
                messagebox.showerror("Save as .xlef", f"The copy was made, but these changes made while viewing the {kind} could not be "
                                                      "written into it:\n\n" + "\n".join(failed[:12]), parent=self.root)
            n_lof = len(job.lof_images)
            raw = (f"\n\n{n_lof} image{'s' * (n_lof != 1)} that can't be split into one TIFF per channel (colour, tiles or time series) "
                   f"{'were' if n_lof != 1 else 'was'} saved as LAS X's .lof files instead." if n_lof else "")
            if ask_choice(self.root, "Saved as .xlef", f"Saved in {clock(seconds)}:\n\n{state['result']}{raw}\n\n"
                          f"Open it now in place of the {kind}?", [("Open it", "open"), ("Not now", None)]) == "open":
                self._open_copy_instead(pid, state["result"])
        poll()

    def _copy_viewing_edits(self, pid, written, scenes=None, crops={}):
        """Write what was changed while viewing .lif project `pid` into the images' new .xlif files (written: the .lif's UniqueIDs ->
        those files, see lif_to_xlef.Job). The list of what failed. scenes: a .czi's images, instead: all of what they show now is written,
        changed or not (their edits may have been saved, beside the .czi), into the files of their scenes' numbers. crops: {scene: the
        (x, y, w, h) of it that was copied}: what is marked on it moves along."""
        failed = []
        for e in self._viewing_edits(pid).values() if scenes is None else scenes:
            target = written.get(e.vsi[1] if scenes is not None else getattr(e, "ref_uuid", "") or "")
            if target is None:
                failed.append(f"{e.name}: not found in the copy")
                continue
            steps = []
            everything = scenes is not None
            notes = [a for a in e.annotations if a.kind not in ("polygon", "polyline")] if everything else e.annotations   # (see write_annotations)
            x0, y0, cw, ch = crops.get(e.vsi[1] if everything else None) or (0, 0, e.width, e.height)
            size = cw, ch
            if (x0, y0, cw, ch) != (0, 0, e.width, e.height) and notes:
                k = (e.ann_um or 0) * 1e-6              # (annotations are placed from the image's middle, in metres)
                notes = copy.deepcopy(notes)
                for a in notes:
                    a.set_pose((a._f("transTransX") - (x0 + cw / 2 - e.width / 2) * k, a._f("transTransY") - (y0 + ch / 2 - e.height / 2) * k))
            if everything:
                steps.append(("the name", lambda: write_element_name(target, e.name)))
            if notes if everything else e.annotations_changed:
                steps.append(("annotations", lambda: write_annotations(target, notes)))
            if e.luts_changed or everything:
                steps.append(("color maps", lambda: write_luts(target, [c.lut for c in e.channels])))
            if e.contrast_changed or everything:
                steps.append(("contrast", lambda: write_contrast(target, [(c.black, c.white) for c in e.channels],
                                                                 _saved_tops(target) if crops else [c.max_value for c in e.channels])))
            if (e.flipped or e.rotated) if everything else e.flip_changed:
                steps.append(("flip", lambda: write_flip(target, e.flipped, e.rotated)))
            if e.channel_names_changed or everything:
                steps.append(("channel names", lambda: write_channel_names(target, [c.name for c in e.channels])))
            if e.cells or e.cells is None:          # (those saved beside the .lif, too: a file of their own beside the copy)
                def copy_cells():
                    marked = e.cells if e.cells is not None else cells.read(cells.cells_path(e), (e.width, e.height))
                    if marked and (x0 or y0):
                        marked = [c.changed(out={z: p - (x0, y0) for z, p in c.out.items()}) for c in marked]
                    if marked:
                        cells.write(target + cells.SUFFIX, marked, size, [c.name for c in e.channels])
                steps.append(("cells", copy_cells))
            for what, step in steps:            # (each run here, before the next image: the lambdas use this one's e and target)
                try:
                    step()
                except Exception as err:
                    failed.append(f"{what} of {e.name}: {err}")
            try:
                if os.path.exists(target + BACKUP_SUFFIX):       # (a copy of the file just made, from before these: nothing to go back to)
                    os.remove(target + BACKUP_SUFFIX)
            except OSError:
                pass
        return failed

    def _open_copy_instead(self, pid, xlef_path):
        """Close .lif project `pid` (nothing in it is saved: it is only read) and open its .xlef copy, offered pyramids as any .xlef
        opened is (a .lif can't have them made: it never was). A .czi's unsaved edits (which go beside it) are asked about first."""
        if pid in self.projects:
            self.close_project(pid, ask=self._xlef_source(pid) in (".czi", ".jpx"))
            if pid in self.projects:            # (cancelled)
                return
        self.open_xlef(xlef_path)

    def _measure_sizes(self, pid):
        """The size of each of the project's images at full resolution (its channel TIFFs), read in the background from the file
        system only (os.stat: an online-only file is not downloaded), then shown in the list (see _show_sizes)."""
        entries = list(self._entries_of(pid).values())

        def work():
            for e in entries:
                if e.lif_block or e.vsi:     # (a .lif's images share its one file: their sizes came from its metadata; a .vsi's
                    continue                 # scenes, from their .ets files)
                total = 0
                for f in e.all_files():
                    try:
                        total += os.path.getsize(f)
                    except OSError:
                        pass
                e.full_bytes = total
            self.results.put(("sizes", pid, None))

        threading.Thread(target=work, daemon=True).start()

    def _show_sizes(self):
        """The size column of the list: each image's full resolution, and the total of what each folder and project lists now
        (images dragged in or out, or deleted, counted as they are shown)."""
        def total(node):
            entry = self.entries.get(node)
            if entry is not None:
                b = entry.full_bytes
            else:
                sizes = [total(child) for child in self.tree.get_children(node)]
                b = sum(x for x in sizes if x is not None) if any(x is not None for x in sizes) else None
            if node:
                gone = node in self.item_missing and not b          # (none of its full-resolution files is there)
                self.tree.set(node, "size", "missing" if gone else size_text(b) if b is not None else "")
            return b
        total("")

    def _projects_changed(self):
        """After a project was opened or closed: the thumbnail grid, the title, and the background work (thumbnails, first pictures)
        start again over all open projects' images (what was done already comes from the cache or memory)."""
        self.thumb_gen += 1
        self.thumbs_started = False
        self.preload_full = []
        self.unkept_previews.clear()
        self.thumb_grid.set_items(self._grid_rows_all(), message="No images" if self.projects else "Open an experiment", keep=True)
        self._start_preload()               # (first: the thumbnails wait for its previews, see _start_thumbnails)
        if self.view_mode.get() == "thumbs":
            self._start_thumbnails()
        self._update_title()

    def _update_title(self):
        names = [p["name"] for p in self.projects.values()]
        self.root.title("XLEF viewer" + (f" - {names[0]}" if len(names) == 1 else f" - {len(names)} experiments" if names else ""))
        self.file_label.config(text=next(iter(self.projects.values()))["path"] if len(names) == 1
                               else f"{len(names)} experiments open" if names else "No file open")

    def _project_of(self, item):
        while item and self.tree.parent(item):
            item = self.tree.parent(item)
        return item if item in self.projects else None

    def _entries_of(self, pid):
        return {i: e for i, e in self.entries.items() if self._project_of(i) == pid}

    def _project_items(self, pid):
        """Every item under project `pid` in the list, at any depth."""
        items = []

        def walk(node):
            for child in self.tree.get_children(node):
                items.append(child)
                walk(child)
        walk(pid)
        return items

    def _unsaved_names(self, pid):
        """The names of project `pid`'s images and folders (and the project itself) with unsaved changes, and of its deleted images."""
        root = self.projects[pid].get("root")
        objects = [self.entries.get(i) or self.folders.get(i) for i in self._project_items(pid)]
        changed = [o.name for o in objects if o is not None and o.unsaved]
        changed += [self.projects[pid]["name"]] if root is not None and root.unsaved else []
        changed += [e.name + " (deleted)" for i, e in self.deleted.items() if self.home.get(i) == pid]
        return changed

    def close_project(self, pid, ask=True):
        """Close one open project. With unsaved changes in it (or images dragged between it and another project), asking first: Save
        (that project, and any linked to it by a dragged image, see _linked_projects; closed if everything was saved), Don't save
        (closed as it is, the linked projects read again from their files), or Cancel."""
        if pid not in self.projects or (ask and self.save_job is not None and pid in self.save_job.only and self._save_running("Close project")):
            return
        changed = self._unsaved_names(pid)
        linked = self._linked_projects([pid]) - {pid}
        here = os.path.normcase(self.projects[pid]["path"])
        if ask and (changed or linked):
            name = self.projects[pid]["name"]
            names = ("These have unsaved changes:\n\n" + "\n".join(self._unsaved_summary([pid])) if changed
                     else f"Images were dragged between {name} and another project")
            those, its = ("that project", "its") if len(linked) == 1 else ("those projects", "their")
            also = (f"\n\nImages were dragged between {name} and {', '.join(self.projects[p]['name'] for p in linked)}: "
                    f"saving saves {those} too, and not saving reloads {those} from {its} files, losing {its} unsaved changes."
                    if linked else "")
            answer = ask_choice(self.root, "Unsaved changes", f"{names}{'' if changed else '.'}{also}\n\nSave before closing {name}?",
                                [("Save", "save"), ("Don't save", "discard"), ("Cancel", None)])
            if answer is None:
                return
            if answer == "discard":     # (the linked projects read again: a dragged image can't stay half-moved)
                paths = [self.projects[p]["path"] for p in self.projects if p in linked]
                for p in [pid, *linked]:
                    self.equalized.discard(os.path.normcase(self.projects[p]["path"]))      # (their levels are as in the files again)
                    self.close_project(p, ask=False)
                for path in paths:
                    self.open_xlef(path, offer_pyramids=False)
                return
            self.save_annotations([pid], closing={pid})
            if pid in self.projects and (self._unsaved_names(pid) or self._linked_projects([pid]) - {pid}):
                return                  # (not all saved: its confirmation cancelled, or a file could not be written)
            if pid not in self.projects:
                self.equalized.discard(here)
                return                  # (closed already: its files changed, and it was not read again)
        if ask:
            self.equalized.discard(here)
        items = self._project_items(pid)
        closing = {self.entries[i] for i in items if i in self.entries}
        if self.img is not None and self.img.entry in closing:
            self._close_image()
            self.show_message("Select an image")
        for e in closing:
            kept = self.kept_images.pop(e, None)
            if kept is not None:
                kept.close()
        self._kept_changed()
        gone = [i for i in self.deleted if self.home.get(i) == pid]
        for i in gone:
            if self.tree.exists(i):
                self.tree.delete(i)                 # (deleted images are kept out of the list, detached, until Save)
        items += gone
        for i in items:
            self.entries.pop(i, None)
            self.folders.pop(i, None)
            self.deleted.pop(i, None)
            self.home.pop(i, None)
            self.item_cloud.discard(i)
            self.item_missing.discard(i)
            self.preload_progress.pop(i, None)
            self.download_progress.pop(i, None)
            if i in self.download_queue:
                self.download_queue.remove(i)
        self.tree.delete(pid)
        path = self.projects.pop(pid)["path"]
        if self.slide_project == pid:
            self.slide_project = self.slide_entry = None
            self.slide_gen += 1
            self.slide.pack_forget()
        self._projects_changed()
        if czi_reader.is_czi(path):
            czi_reader.forget(path)             # (else it could not be moved or deleted while the viewer runs)
        elif jpx_reader.is_jpx(path):
            jpx_reader.forget(path)             # (gigabytes, once zoomed in)

    def close_all(self):
        """Close every open project; with unsaved changes in any, asking first, once for all of them (as on closing the viewer)."""
        if self._save_running("Close all projects") or not self.saved_or_discarded(closing=True):
            return
        for pid in list(self.projects):
            self.equalized.discard(os.path.normcase(self.projects[pid]["path"]))
            self.close_project(pid, ask=False)

    def _label_item(self, item):
        """An image's or folder's name in the list: its name (a cloud after an image with online-only files), a red * after it (see _place_unsaved_mark) while it has
        unsaved changes (a rename, or edited annotations), and how far the reading of its preview has got ("45% preview": in the background, or as it is opened) while that runs. An
        image with nothing of it in memory yet (not open, not kept or preloaded: see _loaded_entries) is dimmed."""
        if self.slide_entry is not None and self.entries.get(item) is self.slide_entry:
            self._name_slide()                  # (renamed?)
        obj = self.entries.get(item) or self.folders.get(item)
        if obj is None or not self.tree.exists(item):
            return
        if item in self.entries:
            cloud = item in self.item_cloud
            if obj.problem:
                tags = ("bad",)
            elif obj in self._loaded_entries():
                tags = ("cloud",) if cloud else ()
            else:
                tags = ("cloud_dim",) if cloud else ("dim",)
            self.tree.item(item, tags=tags)
            self.thumb_grid.set_dimmed(item, tags in (("cloud_dim",), ("dim",)))
        state = self._orientation_words(obj) if item in self.entries else ""
        text = obj.name + (f"  ({state})" if state else "") + ("  ☁" if item in self.item_cloud else "")
        if item in self.preload_progress:
            text += f"  {self.preload_progress[item]}% preview"
        elif self.open_progress is not None and self.open_progress[0] == item:
            text += f"  {self.open_progress[1]}% preview"
        if item in self.download_progress:
            p = self.download_progress[item]
            step = (self.download_what.get(item) or (None, None))[1]
            eta = self.download_eta.get(item)
            text += ("  ⇣ " + (f"1/{step}: " if step else "") + ("waiting" if p == "waiting" else f"{p}%")
                     + (f", {duration_text(eta)} left" if eta is not None and p != "waiting" else ""))
        self.tree.item(item, text=text)
        self._place_list_bar(item)
        self._place_unsaved_mark(item)
        if item in self.entries:
            self.thumb_grid.update_orientation([item])

    def _list_bar_fraction(self, item):
        """How far the bar under an image's name is (0-1) and its color: its preview being read (blue), else its full resolution
        being downloaded from OneDrive (white; grey in the light theme); or (None, None)."""
        if item in self.preload_progress:
            return self.preload_progress[item] / 100, "#3a8fff"
        if self.open_progress is not None and self.open_progress[0] == item:
            return self.open_progress[1] / 100, "#3a8fff"
        if item in self.download_progress:
            p = self.download_progress[item]
            return (0 if p == "waiting" else p / 100), PAL["download_bar"]
        return None, None

    def _place_list_bar(self, item):
        """The thin bar under an image's name in the list while its preview is read (blue, as along a thumbnail's bottom) or its full
        resolution downloaded (white): a small canvas laid over the list, moved whenever the rows move (scrolling, folders opened or
        closed, resizing)."""
        frac, color = self._list_bar_fraction(item) if item in self.entries else (None, None)
        self.thumb_grid.set_progress(item, frac, color)         # (the same bar along its thumbnail's bottom)
        bar = self.list_bars.get(item)
        box = self.tree.bbox(item, "#0") if frac is not None and self.tree.exists(item) else ""      # (the name's column)
        if not box:
            if bar is not None:
                if frac is None or not self.tree.exists(item):
                    bar.destroy()
                    del self.list_bars[item]
                else:
                    bar.place_forget()           # (scrolled out of view, or in a closed folder: back when it shows again)
            return
        x, y, w, h = box
        start = x + 20 * (self._tree_depth(item) + 1)            # (where the name starts, as in _tree_motion)
        width = max(40, min(x + w, self.tree.winfo_width()) - start - 8)     # (to the right edge of the list, whatever the name's length)
        if bar is None:
            bar = self.list_bars[item] = tk.Canvas(self.tree, height=3, highlightthickness=0, borderwidth=0,
                                                   background=PAL["placeholder"])
            bar.create_rectangle(0, 0, 0, 3, fill=color, outline="", tags=("fill",))
            self._pass_mouse_to_list(bar)
        bar.coords("fill", 0, 0, width * frac, 3)
        bar.itemconfigure("fill", fill=color)
        bar.configure(width=width)
        bar.place(x=start, y=y + h - 4, width=width, height=3)

    def _place_list_bars(self):
        for item in list(self.list_bars):
            self._place_list_bar(item)
        for item in list(self.unsaved_marks):
            self._place_unsaved_mark(item)

    def _pass_mouse_to_list(self, widget):
        """The mouse on something laid over the list (a progress bar, an unsaved mark) acts on the list under it: selecting,
        dragging, the menu, the wheel, hover notes."""
        for ev in ("<ButtonPress-1>", "<B1-Motion>", "<ButtonRelease-1>", "<Double-Button-1>", *RIGHT_CLICKS, "<Motion>"):
            widget.bind(ev, lambda e, ev=ev, w=widget: self.tree.event_generate(
                ev, x=e.x + w.winfo_x(), y=e.y + w.winfo_y(), rootx=e.x_root, rooty=e.y_root))
        widget.bind("<MouseWheel>", lambda e, w=widget: self.tree.event_generate(
            "<MouseWheel>", x=e.x + w.winfo_x(), y=e.y + w.winfo_y(), rootx=e.x_root, rooty=e.y_root, delta=e.delta))

    def _mark_text(self, item):
        """The red mark after a row's name: "!" when an image's full-resolution files are missing, "*" while it has unsaved changes (a
        project: while anything in it has)."""
        unsaved = self._any_unsaved(item) if item in self.projects else self._is_unsaved(item)
        return ("!" if item in self.item_missing else "") + ("*" if unsaved else "")

    def _missing_files_note(self, item):
        """The note on a red !: which full-resolution files aren't there."""
        e = self.entries[item]
        gone, n = len(missing_files(e)), len(e.all_files())
        what = "Its full-resolution image file is missing" if n == 1 else (
            "All of its full-resolution image files are missing" if gone >= n else f"{gone} of its {n} full-resolution image files are missing")
        return what + (" (only its metadata and pyramid were copied?): zooming in stops at the pyramid's sharpest copy" if e.pyramid
                       else " (only its metadata was copied?)")

    def _any_unsaved(self, pid):
        """Has project `pid`, or anything in it, unsaved changes?"""
        return (self._is_unsaved(pid) or any(self._is_unsaved(i) for i in self._project_items(pid))
                or any(self.home.get(i) == pid for i in self.deleted))

    def _is_unsaved(self, item):
        """(A project: its own changes, not those of what is in it: see _any_unsaved.)"""
        if item in self.projects:
            root = self.projects[item].get("root")
            return root is not None and root.unsaved
        obj = self.entries.get(item) or self.folders.get(item)
        return obj is not None and obj.unsaved

    def _unsaved_what(self, item):
        """What isn't saved yet of this image, folder or project, for the note on its red *: e.g. ["contrast", "color maps"]."""
        obj = self.projects[item].get("root") if item in self.projects else (self.entries.get(item) or self.folders.get(item))
        if obj is None:
            return []
        marked = [f"cells ({obj.cells_note() or 'changed'})"] if getattr(obj, "cells_changed", False) else []
        if getattr(obj, "copy_of", None):
            marked.insert(0, f"copied from {obj.copy_of[1]}")
        if isinstance(obj, ImageEntry) and not obj.unsaved_edits:       # (a .lif's other changes are only for viewing)
            return marked
        what = []
        if obj.name != obj.saved_name:
            what.append(f"renamed (was \"{obj.saved_name}\")")
        if getattr(obj, "annotations_changed", False):
            what.append("annotations")
        if isinstance(obj, ImageEntry):
            what += (["channel names"] * obj.channel_names_changed + ["color maps"] * obj.luts_changed + ["contrast"] * obj.contrast_changed
                     + ["flip"] * (obj.flipped != obj.saved_flipped) + ["rotation"] * (obj.rotated != obj.saved_rotated))
        if getattr(obj, "order_changed", False):
            what.append("the order of what it holds")
        return what + marked

    def _unsaved_tip(self, item, event):
        """The pointer on a row's red * (or !): a note saying what isn't saved yet (or what is missing). True if it is on one."""
        mark = self.unsaved_marks.get(item)
        if mark is None or not mark.winfo_manager():
            return False
        left = int(float(mark.place_info().get("x", 0)))
        if not left - 3 <= event.x <= left + mark.winfo_reqwidth() + 3:
            return False
        what = self._unsaved_what(item)
        notes = [self._missing_files_note(item) + "."] if item in self.item_missing else []
        if item in self.projects:
            if self._any_unsaved(item):
                notes.append("\n".join(["Unsaved changes:", *self._unsaved_summary([item])]))
        elif self._is_unsaved(item):
            obj = self.entries.get(item)
            notes.append("Unsaved changes" + (": " + ", ".join(what) if what else "") + (
                ".\nSave writes them into a file beside the image." if obj is not None and not obj.unsaved_edits else
                ".\nSave writes them into LAS X's files."))
        if self.tree_tip is None:
            self.tree_tip = PointerTip(self.tree)
        self.tree_tip.show("\n".join(notes), event.x_root, event.y_root)
        return True

    def _place_unsaved_mark(self, item):
        """A red * at the end of the row's name while an image, folder or project has unsaved changes (the list can't color part of a
        row, so it is a label laid over the list, moved with the row as the progress bars are). On a name too long for the list, it
        sits at the list's right edge, over the name's cut-off end. The pointer on it: a note saying what isn't saved (_unsaved_tip)."""
        if self.grid_marks_job is None:         # (and the thumbnail grid's, all at once)
            self.grid_marks_job = self.root.after_idle(self._place_grid_marks)
        mark = self.unsaved_marks.get(item)
        text = self._mark_text(item) if self.tree.exists(item) else ""
        if not text:
            if mark is not None:
                mark.destroy()
                del self.unsaved_marks[item]
            return
        box = self.tree.bbox(item, "#0")
        if mark is None:
            mark = self.unsaved_marks[item] = tk.Label(self.tree, text=text, bd=0, padx=1, pady=0, font=("Segoe UI", 12, "bold"))
            mark.keep_colors = True
            self._pass_mouse_to_list(mark)
        mark.configure(text=text)
        if not box:
            mark.place_forget()                 # (scrolled out of view, or in a closed folder)
            return
        x, y, w, h = box
        font = tkfont.Font(font=("Segoe UI", 10, "bold")) if item in self.projects else tkfont.nametofont("TkDefaultFont")
        start = x + 20 * (self._tree_depth(item) + 1)            # (where the name starts, as in _tree_motion)
        left = min(start + font.measure(self.tree.item(item, "text")) + 3, x + w - mark.winfo_reqwidth() - 2)
        style = ttk.Style()
        selected = item in self.tree.selection()
        bg = (style.lookup("Treeview", "background", ("selected",)) or PAL["selected"]) if selected else             (style.lookup("Treeview", "background") or PAL["field"])
        mark.configure(fg="#ffb4b4" if selected else PAL["warn"], bg=bg)
        if left < start:
            mark.place_forget()                 # (no room at all in a very narrow list)
            return
        mark.place(x=left, y=y + (h - mark.winfo_reqheight()) // 2)

    def _place_grid_marks(self):
        try:
            for pid in list(self.projects):     # (a project's mark goes by all that is in it)
                self._place_unsaved_mark(pid)
        finally:
            self.grid_marks_job = None          # (only now: placing a mark asks for this again)
        self.thumb_grid.place_unsaved_marks()

    def _fill_tree(self, parent, folder, listings=None):
        """The folder's images and sub-folders, in LAS X's order (the order its file lists them in, which dragging changes)."""
        listings = {} if listings is None else listings         # (the folders listed, for missing_files)
        for child in folder.children:
            if isinstance(child, FolderEntry):
                item = self.tree.insert(parent, tk.END, text=child.name, open=True)
                self.folders[item] = child
                self.home[item] = self._project_of(parent)
                self._fill_tree(item, child, listings)
                continue
            cloud = bool(child.online_only_files())
            tags = ("bad",) if child.problem else (("cloud",) if cloud else ())
            item = self.tree.insert(parent, tk.END, text=child.name, tags=tags)
            self.entries[item] = child
            self.home[item] = self._project_of(parent)
            if cloud:
                self.item_cloud.add(item)
            if not child.problem and child.files and missing_files(child, listings):
                self.item_missing.add(item)
            self._label_item(item)

    # --- list / thumbnail view

    def show_view_mode(self):
        thumbs = self.thumbs_shown = self.view_mode.get() == "thumbs"
        for value, b in self.view_buttons.items():
            on = value == self.view_mode.get()
            style_toggle(b, on)
        (self.list_frame.pack_forget if thumbs else self.thumb_grid.pack_forget)()
        (self.thumb_grid if thumbs else self.list_frame).pack(fill=tk.BOTH, expand=True)
        self.settings["view_mode"] = self.view_mode.get()
        sel = self.tree.selection()
        if thumbs:
            self._start_thumbnails()
            if sel:
                self.root.after_idle(lambda: self.thumb_grid.see(sel[0]))
        elif sel:
            self.tree.see(sel[0])

    def _project_label(self, pid):
        """A project's name as the list and the thumbnails' heading show it: with "(.lif: read only)" or "(.vsi: read only)" after it
        when nothing is written into its file."""
        root = self.projects[pid].get("root")
        if root is None or not root.read_only:
            return self.projects[pid]["name"]
        return self.projects[pid]["name"] + (f"   ({os.path.splitext(self.projects[pid]['path'])[1].lower()})" if root.vsi else "   (TIFF)" if root.tiff else "   (.lif: read only)")   # (a .vsi's
        # or TIFF's edits: in its sidecar)

    def _grid_rows_all(self):
        """The thumbnail grid's rows: each open project under a heading of its own (a line across, its name), then its folders and
        images."""
        rows = []
        for pid in self.tree.get_children(""):
            if pid in self.projects:
                rows.append(("project", self._project_label(pid), pid))
                if pid in self.loading_rows:
                    rows.append(("loading", "Loading...", pid))       # (still being read: see open_xlef)
                else:
                    rows.extend(self._grid_rows(pid))
        return rows

    def _grid_rows(self, parent, path=()):
        """The list's rows for the thumbnail grid: folders as headings, then their images. A heading is the folder's whole path in the
        experiment ("vgf62 ctb in ipac / s1"): the grid is flat, and folders of the same name ("s1", "s2") are common."""
        rows = []
        for item in self.tree.get_children(parent):
            if item in self.entries:
                tag = "bad" if self.entries[item].problem else "cloud" if item in self.item_cloud else ""
                rows.append(("image", item, self.entries[item].name, tag))
            else:
                folder = path + (self.tree.item(item, "text"),)
                rows.append(("folder", " / ".join(folder), item))
                rows.extend(self._grid_rows(item, folder))
        return rows

    def _start_thumbnails(self):
        """Make the thumbnails in a background thread, in list order. Only images stored on this computer are read (and only every n-th
        row of them); online-only ones get a placeholder. Made once per experiment, and cached on disk.
        An image whose thumbnail would be read from its own files (no pyramid) gets it from its preview instead, as the background
        loader brings that in (see _start_preload): one reader of the files, not two (scattered rows, for a thumbnail, cost the
        network drive's disks a seek each: as long as reading the denser preview). Only those the loader leaves out (memory full,
        ...) are read here, once it has finished."""
        if self.thumbs_started or not self.entries:
            return
        self.thumbs_started = True
        done = self.thumb_grid.thumbs                # (thumbnails already made, kept when another project was opened or closed)
        gen, todo = self.thumb_gen, [(i, e) for i, e in self.entries.items() if done.get(i, (None, None))[1] != "ok"]
        self.thumbs_busy = True

        def work():
            try:
                make_all()
            finally:
                if gen == self.thumb_gen:
                    self.thumbs_busy = False

        def go():
            """An image being opened comes first: wait (reading nothing) until it is shown, sharp level included. While the list is
            showing instead of the thumbnails, wait too. False: another experiment."""
            while not self.thumbs_go.wait(0.2) or not self.thumbs_shown:
                if gen != self.thumb_gen:
                    return False
                if not self.thumbs_shown:
                    time.sleep(0.2)
            return gen == self.thumb_gen

        def make(item, entry, preview):
            try:
                image, state = make_thumbnail(entry, preview=preview, shown=self._thumb_shown(entry))
            except Exception:
                image, state = None, "none"
            self.results.put(("thumb", gen, (item, image, state)))
            self.unkept_previews.pop(entry, None)

        def from_own_files(entry):
            """The thumbnail would be read from the image's own files (not cached, no pyramid level)."""
            try:
                return not os.path.isfile(_thumb_cache_path(entry, THUMB_SIZE)) and _thumb_source(entry, THUMB_SIZE)[0] is entry
            except (OSError, ET.ParseError):
                return False

        def make_all():
            later = []                                   # (made from their previews, as the background loader brings them in)
            for item, entry in todo:
                if not go():
                    return
                preview = self._preview_arrays(entry)
                if preview is None and self.preloading == gen and from_own_files(entry):
                    later.append((item, entry))
                    continue
                make(item, entry, preview)
            while later:
                waiting = []
                for item, entry in later:
                    if not go():
                        return
                    preview = self._preview_arrays(entry)
                    if preview is None and self.preloading == gen:
                        waiting.append((item, entry))
                    else:                                # (else the loader left it out: read here, the loader being done)
                        make(item, entry, preview)
                later = waiting
                if later:
                    time.sleep(0.2)

        threading.Thread(target=work, daemon=True).start()

    def _preview_arrays(self, entry):
        """The preview of an image if it is in memory (kept, or open), each channel's array of layer 0 (at the preview's step), for its
        thumbnail; else None."""
        img = self.kept_images.get(entry)
        if img is None and self.img is not None and self.img.entry is entry:
            img = self.img
        if img is None or not img.has_all(0):
            return self.unkept_previews.get(entry)
        return [img.overviews.get((0, c)) for c in range(len(entry.channels))]

    def _start_preload(self):
        """Load each image's first picture (the pyramid level that fills the window, as when it is opened) in the background, in list
        order, and keep it with the recently viewed images: picking it then shows it at once. The thumbnails of images without a
        pyramid are made from these (see _start_thumbnails). It only fills memory that is free (the share set in Settings: see kept_limit), and stops when that is
        used up, saying so in the status bar. An image being opened comes first: the loader pauses, mid-file if need be, until that image is shown, then goes on where it stopped. Images
        whose files would need asking (large and online-only: see needs_asking_all) are skipped."""
        gen, todo = self.thumb_gen, list(self.entries.items())
        cw, ch = self.canvas_size()
        self.preloading = gen

        def wait(entry):
            """Wait while an image is opened; "stop" (another experiment), "skip" (this image needs no preloading any more: it is
            open, or kept) or "go"."""
            while not self.thumbs_go.is_set():
                if gen != self.thumb_gen:
                    return "stop"
                time.sleep(0.05)
            if gen != self.thumb_gen:
                return "stop"
            if entry in self.kept_images or (self.img is not None and self.img.entry is entry):
                return "skip"
            return "go"

        def work():
            try:
                load_all()
            finally:
                self.results.put(("preload_done", gen, None))     # (after its last picture: see _start_thumbnails)

        def load_all():
            first = next((f for _, e in todo for f in e.all_files() if f), None)
            if first is not None and SPEED.due(first):
                SPEED.probe(first)                  # (the storage's speed, as early as can be: see StorageSpeed)
            for item, entry in todo:
                state = wait(entry)
                if state == "stop":
                    return
                if state == "skip" or entry.problem or not entry.width:       # (a z-stack: its first layer, the one it opens on)
                    continue
                try:
                    img = OpenImage(entry)
                    level = img.quick_level(max(entry.width, entry.height) * min(cw / entry.width, ch / entry.height)) or img.pyramid
                    n = len(entry.channels)
                    if level is not None:
                        files, step, pages = [level[0].files[(0, c)] for c in range(n)], level[1], level[0].pages
                        size = level[0].width * level[0].height * 2 * n
                    else:
                        files, step, pages = [entry.files[(0, c)] for c in range(n)], img.ov_step, entry.pages
                        size = -(-entry.width // step) * -(-entry.height // step) * 2 * n
                    if needs_asking_all(files):
                        continue                        # (large online-only files: only after asking, when opened)
                    if self.kept_bytes + size > self.kept_limit():
                        self.results.put(("preload_full", gen, [e for i, e in todo[todo.index((item, entry)):]]))
                        return                          # (memory for kept images is full)
                    arrays, last = [], -1
                    for c, f in enumerate(files):
                        if entry.vsi:                   # (from its pyramid, at the preview's step: see vsi_reader.overview)
                            if wait(entry) in ("stop", "skip"):
                                break
                            arrays.append(vsi_reader.overview(*entry.vsi, c, 0, entry.width, entry.height, step))
                            self.results.put(("preload_progress", gen, (item, int(100 * (c + 1) / n))))
                            continue

                        def progress(frac, c=c):
                            nonlocal last
                            pct = int(100 * (c + frac) / n)
                            if pct != last:
                                last = pct
                                self.results.put(("preload_progress", gen, (item, pct)))
                        if isinstance(pages.get((0, c)), MadePlane):        # (from the channels before it)
                            arrays.append(pages[(0, c)].combine(arrays.__getitem__, step))
                            continue
                        a = read_rows(f, 1 if level is not None else step, lambda: wait(entry), progress, page=pages.get((0, c)))
                        if not isinstance(a, np.ndarray):
                            break                       # ("stop" or "skip")
                        arrays.append(pyramid_to_original(a, entry.channels[c].max_value, entry) if level is not None and a.dtype == np.uint8
                                      else a)
                    if len(arrays) == n:
                        self.results.put(("preloaded", gen, (item, entry, img, arrays, step)))
                    else:
                        self.results.put(("preload_progress", gen, (item, None)))
                        if a == "stop":
                            return
                except Exception:
                    self.results.put(("preload_progress", gen, (item, None)))

        threading.Thread(target=work, daemon=True).start()

    def _preloaded(self, item, entry, img, arrays, step):
        """A picture loaded in the background: kept with the recently viewed images (as the first to go), unless it is no longer
        needed or there is no room."""
        self.preload_progress.pop(item, None)
        self._label_item(item)
        if entry in self.kept_images or (self.img is not None and self.img.entry is entry):
            return
        img.use_step(step)
        img.overviews.update({(0, c): a for c, a in enumerate(arrays)})
        if self.kept_bytes + img.nbytes() > self.kept_limit():
            if self.thumb_grid.thumbs.get(item, (None, None))[1] != "ok":
                self.unkept_previews[entry] = arrays            # (still read once only: its thumbnail is made from it)
            return
        self.kept_images[entry] = img
        self.kept_images.move_to_end(entry, last=False)         # (dropped before any image that was actually looked at)
        self._kept_changed()

    def _kept_changed(self):
        self.kept_bytes = sum(k.nbytes() for k in self.kept_images.values())
        self._trim_regions()
        self._show_loaded()

    def _stash_region(self, cache):
        """A sharp view being replaced (by another one, or by leaving the image): its full-resolution pixels are kept, so that a view
        within them later needs no reading (see _use_region). They only use the memory for previews that the previews leave free, and
        go first, the oldest first: the previews always stay."""
        if cache is None or self.img is None or not any(a is not None for a in cache["arrays"]):
            return
        r = {"entry": self.img.entry, "key": cache["key"], "arrays": cache["arrays"],
             "bytes": sum(a.nbytes for a in cache["arrays"] if a is not None)}
        if cache.get("rgb") is not None:            # (mixed already: kept too, for drawing it while zooming out, see _sharp_kept)
            r["rgb"], r["sig"] = cache["rgb"], cache.get("sig")
            r["bytes"] += sum(a.nbytes for a in r["rgb"])
        self.regions.append(r)
        self._trim_regions()

    def _trim_regions(self):
        """Drop kept regions, the oldest first, until they fit beside the previews (and those of images no longer listed)."""
        listed = set(map(id, self.entries.values()))
        self.regions = [r for r in self.regions if id(r["entry"]) in listed]
        room = self.kept_limit() - getattr(self, "kept_bytes", 0)
        while self.regions and sum(r["bytes"] for r in self.regions) > room:
            self.regions.pop(0)

    def _use_region(self, step, channels):
        """Before reading a sharp view from the files: if a kept region of this image covers it (at `step` or finer, with these
        channels), it becomes the sharp view's pixels (the one there now is kept in its place). True if one did."""
        if self._kept_covers(step, channels):
            return False
        for k in range(len(self.regions) - 1, -1, -1):          # (the newest first)
            r = self.regions[k]
            if r["entry"] is not self.img.entry:
                continue
            cache = {"key": (id(self.img),) + tuple(r["key"][1:]), "arrays": r["arrays"], "rgb": r.get("rgb"), "sig": r.get("sig")}
            if self._kept_covers(step, channels, cache):
                del self.regions[k]
                self._stash_region(self.detail_cache)
                self.detail_cache = cache
                return True
        return False

    def _loaded_entries(self):
        """The images with a picture in memory: kept (recently viewed, or preloaded) or open."""
        return set(self.kept_images) | ({self.img.entry} if self.img is not None else set())

    def _show_loaded(self):
        """Dim or undim the names of images whose picture came into memory or left it since the last call (see _label_item)."""
        now = self._loaded_entries()
        for entry in now ^ getattr(self, "shown_loaded", set()):
            item = self._item_of(entry)
            if item is not None:
                self._label_item(item)
        self.shown_loaded = now

    def _name_slide(self):
        """Above the slide overview on show, when its project has several: its name, and the project it was scanned in (they look alike)."""
        ov, entries = self.slide_entry, self._entries_of(self.slide_project)
        if ov is None or sum(is_overview(e) for e in entries.values()) < 2:
            self.slide.set_title("")
            return
        project = next((e.project_name for e in entries.values() if ov.scanned_in and e.scanned_in == ov.scanned_in and e.project_name), None)
        project = project or ov.scanned_in           # (its images, if any, have the name as it was typed)
        self.slide.set_title(ov.name + (f"  ({project})" if project else ""))

    def _slide_for(self, item):
        """The overview, in its project, that image `item` is on (or is); None if there is none."""
        e = self.entries.get(item)
        if e is None or is_overview(e):
            return e
        mine = [o for o in self._entries_of(self._project_of(item)).values() if is_overview(o) and on_slide(e, o)]
        return max(mine, key=lambda o: o.width * o.height * o.pixel_um ** 2, default=None)

    def _start_slide(self, pid):
        """Show a slide overview of project `pid` above the list (the project of the image selected), when it has one: the one the image
        selected is on (a project can hold sections, and overviews, of several slides); outlines at once, the picture of the slide made
        in the background (like a thumbnail: from LAS X's pyramid if possible, never from online-only files; cached)."""
        self.slide_gen += 1
        self.slide_project = pid
        entries = self._entries_of(pid) if pid else {}
        overviews = [e for e in entries.values() if is_overview(e)]
        sel = self._main_selected()
        ov = self._slide_for(sel) if sel in entries else None
        if ov is None and overviews:            # (nothing selected, or on no overview here: the one on show stays, else the largest)
            ov = self.slide_entry if self.slide_entry in overviews else max(overviews, key=lambda e: e.width * e.height * e.pixel_um ** 2)
        self.slide_entry = ov
        if ov is None:
            self.slide.pack_forget()
            return
        self.slide.set_slide(*slide_layout(entries, ov))
        self._name_slide()
        if ov in self.slide_pictures:           # (as last made: at once, so that going from slide to slide doesn't blink)
            self.slide.set_picture(self.slide_pictures[ov])
        self.slide.pack(fill=tk.X, padx=4, pady=(4, 0), before=self.list_bar)
        if sel:
            self.slide.set_current(sel)
        self._make_slide_picture()

    def _make_slide_picture(self):
        """The picture of the slide (self.slide_entry), made in the background, with its contrast and color maps as they are now."""
        ov, gen = self.slide_entry, self.slide_gen

        def work():
            try:
                image, _ = make_thumbnail(ov, size=2 * SLIDE_HEIGHT)
            except Exception:
                image = None
            self.results.put(("slide", gen, image))

        threading.Thread(target=work, daemon=True).start()

    def select_item(self, item, how=None):
        """A click (or arrow key) in the thumbnail grid: select that image in the list, which opens it. how: "toggle" (Ctrl-click), it is
        added to those selected or taken out of them; "range" (Shift-click), all from the last one clicked to it are selected."""
        if how and self.tree.exists(item):
            images = [r[1] for r in self.thumb_grid.rows if r[0] == "image"]
            start = self.tree.focus()
            if how == "range" and start in images and item in images:
                a, b = sorted((images.index(start), images.index(item)))
                self.tree.selection_set(images[a:b + 1])
            else:
                self.tree.selection_toggle(item)
                self.tree.focus(item)
        elif self.tree.exists(item):
            self.tree.focus(item)
            self.tree.selection_set(item)
            self.tree.see(item)
            self.thumb_grid.set_selected(item)

    def _set_open_progress(self, progress):
        """(item, percent) of the image opened, or None once it is read (or left): shown after its name in the list."""
        old, self.open_progress = self.open_progress, progress
        for item in {p[0] for p in (old, progress) if p is not None}:
            self._label_item(item)

    def _check_pyramid_gamma(self):
        """Once per bit depth on this computer: LAS X's pyramid gamma for the image just loaded, measured in the background (see
        measure_pyramid_gamma), so that a bit depth whose gamma was assumed wrongly is found out and corrected (see _gamma_checked)
        rather than showing a zoomed-out view brighter or darker than the image. An image that can't tell (files online-only, too
        little signal) leaves it for the next of that bit depth, up to 3 a session."""
        img = self.img
        if img is None or not img.entry.pyramid or pyramid_made_here(img.entry) or img.entry.vsi or img.entry.lif_block:
            return
        top = max(c.max_value for c in img.entry.channels)
        if str(top) in (self.settings.get("pyramid_gamma") or {}) or self.gamma_checking or self.gamma_tries.get(top, 0) >= 3:
            return
        self.gamma_checking = True
        self.gamma_tries[top] = self.gamma_tries.get(top, 0) + 1
        entry = img.entry

        def work():
            try:
                got = measure_pyramid_gamma(img)
            except Exception as err:
                print(f"Pyramid gamma check of {entry.name}: {err}", flush=True)
                got = None
            self.results.put(("gamma_checked", None, (entry, top, got)))

        threading.Thread(target=work, daemon=True).start()

    def _gamma_checked(self, entry, top, got):
        """A pyramid gamma check is done (see _check_pyramid_gamma): noted in the settings for that bit depth. If LAS X's gamma isn't
        the one assumed (more than 10% off), the measured one is used from now on: the image on screen is read again, and the
        thumbnails of that bit depth made again."""
        self.gamma_checking = False
        if got is None or got["error"] > 0.02:           # (couldn't tell, or the level doesn't match the image well enough to say)
            return
        assumed = xlef_pyramids.default_gamma(top)
        before = xlef_pyramids.gamma_for(top)
        got["gamma"] = round(got["gamma"], 3)          # (as kept in the settings, and used again from them)
        off = abs(got["gamma"] - assumed) > 0.1 * assumed
        bits = int(np.ceil(np.log2(top + 1)))
        record = {"gamma": round(got["gamma"], 3), "assumed": assumed, "error": round(got["error"], 4), "blocks": got["blocks"],
                  "image": entry.name, "date": time.strftime("%Y-%m-%d")}
        if off:
            record["used"] = True
        self.settings.setdefault("pyramid_gamma", {})[str(top)] = record
        self._save_settings()
        print(f"Pyramid gamma of {bits}-bit images, measured on {entry.name}: {got['gamma']:.2f} (assumed {assumed}; median error "
              f"{got['error']:.4f} of the range over {got['blocks']} blocks)" + (": using the measured one" if off else ""), flush=True)
        if not off:
            return
        xlef_pyramids.MEASURED[top] = got["gamma"]
        if abs(before - got["gamma"]) < 1e-9:
            return
        same = [i for i, e in self.entries.items() if isinstance(e, ImageEntry) and any(c.max_value == top for c in e.channels)
                and not pyramid_made_here(e)]
        if self.img is not None and any(c.max_value == top for c in self.img.entry.channels):
            shown = self.img.entry
            self._close_image()
            self.forget_kept_images()
            self.show_entry(shown)
        else:
            self.forget_kept_images()
        self._refresh_thumbnails(same)
        note = (f"The zoomed-out view of {bits}-bit images was {'darker' if got['gamma'] < assumed else 'brighter'} than the image "
                f"itself, and is now corrected.\n\nLAS X's reduced copies of {bits}-bit images (its pyramid) have a brightness curve "
                f"(gamma) of {got['gamma']:.2f}, not {assumed} as the viewer assumed. Measured on {entry.name}; from now on the measured "
                f"one is used on this computer.")
        self.status.config(text=note.split("\n")[0])
        messagebox.showinfo("Zoomed-out brightness corrected", note, parent=self.root)     # (once per bit depth, ever: worth a box)

    def _remember_view(self):
        """The zoom and place of the image on show, and its plane (or Max / EFI), kept with its section for when it is shown again
        (see _restore_view and show_entry), until its project is closed."""
        if self.glide is not None and "view" in self.glide:         # (still on its way: where it was going)
            self.cx, self.cy, self.scale = self.glide["view"](1)
        elif self.glide is not None:
            self._set_zoom(self.glide["target"], self.glide["x"], self.glide["y"])
        fitted = self.scale <= self.fit_scale * (1 + 1e-6)
        self.img.entry.view = None if fitted else (self.scale, self.cx, self.cy, self.pixel_grid)
        kind = self._z_kind()
        self.img.entry.z_kept = (kind, self.z if kind == "plane" else self.z_max_plane)

    def _restore_view(self):
        """The image just opened as it was when last left; all of it in view the first time, or if it was then."""
        self.fit(redraw=False)
        if self.img.entry.view is not None:
            self.scale, self.cx, self.cy, self.pixel_grid = self.img.entry.view
            self.clamp_view()

    def _close_image(self):
        self.download_wait = False
        if self.img:
            self._remember_view()
        self.generation += 1
        self.overview_token += 1
        self.overview_prefetch = None
        self.prefetch_token += 1
        self.prefetch = None
        self._set_open_progress(None)
        self._stash_partial()                           # (what was read of a sharp view still coming in, and the last whole one:
        self._stash_region(self.detail_cache)          # kept for coming back)
        if self.img:
            if self.img.has_all(self.z):          # (its sharper copy may still be to come, or put off: see _want_sharp_level)
                self._keep_image(self.img)
            else:
                self.img.close()
        self._stop_glide()
        self.img = self.drag = None
        self.analysis.call("image_shown", all=True)
        self._show_loaded()
        self.photo = None
        self.flip_one.set(False)
        self.flip_one_check.configure(state=tk.DISABLED)        # (no section shown)
        self.rotate_one.set(0)
        self.rotate_button.configure(state=tk.DISABLED)
        self.last_view_rgb = self.base_view = None
        self.shrunk.clear()
        self.selected = self.ann_drag = self.hover_ann = self.roi_over = None
        self._hide_roi_tip()
        self._each_canvas(lambda: self.canvas.delete("all"))
        self.cursor_label.config(text="")
        self._show_cursor_values([])
        self.cursor_all = ([], [])
        self.canvas_message = ""
        self.detail_pending = False
        self.detail_cache = self.detail_partial = None
        self.thumbs_go.set()            # (no image is loading now)
        self._update_annotations_check()

    def _keep_image(self, img):
        """Keep an image that is being left, fully loaded, so that coming back to it needs no reading: its pictures (overviews) stay in
        memory, newest last, up to kept_limit in all (the longest unseen go first); its full-resolution files are closed (they
        are opened again if it is zoomed into)."""
        img.planes.clear()
        self.kept_images[img.entry] = img
        self._keep_within_limit()

    def _keep_within_limit(self):
        """Drop kept images, the longest unseen first, until they fit in the memory for previews."""
        while sum(k.nbytes() for k in self.kept_images.values()) > self.kept_limit() and self.kept_images:
            self.kept_images.popitem(last=False)[1].close()
        self._kept_changed()

    def forget_kept_images(self):
        for img in self.kept_images.values():
            img.close()
        self.kept_images.clear()
        self.regions.clear()
        self._kept_changed()

    def _main_selected(self):
        """The one selected in the list, or if several are, the one of them on show (else the first); None if nothing is."""
        sel = self.tree.selection()
        shown = self._item_of(self.img.entry) if self.img is not None and len(sel) > 1 else None
        return shown if shown in sel else sel[0] if sel else None

    def on_select(self, event=None):
        """Something was selected in the list: it is shown. Several (Ctrl- or Shift-click, to drag them together): what is on show stays."""
        sel = self.tree.selection()
        loading = [i for i in sel if i in self.loading_rows.values()]        # (the "Loading..." row: nothing to show yet)
        if loading:
            self.tree.selection_remove(*loading)
            return
        main = self._main_selected()
        self.thumb_grid.set_marked(sel if len(sel) > 1 else ())
        if len(sel) > 1:
            n = sum(i in self.entries for i in sel)
            self.status.config(text=f"{n} section{'s' * (n != 1)} selected: drag one of them to move them all, or right-click one to delete them")
            return
        if sel:
            self.thumb_grid.set_selected(main)
            project = self._project_of(main)
            if project != self.slide_project or self._slide_for(main) not in (None, self.slide_entry):
                self._start_slide(project)
            self.slide.set_current(main)
        entry = self.entries.get(main) if sel else None
        if entry is None or (self.img and self.img.entry is entry):
            return
        if entry.problem:
            self._close_image()
            self.show_message(f"{entry.name} can't be shown.\n{entry.problem}")      # (in the image area too: not a blank)
            self.status.config(text=f"{entry.name}: {entry.problem}")
            return
        ask = [] if entry in self.kept_images else self._files_to_ask(entry)
        if ask:
            size = size_text(sum(os.path.getsize(f) for f in ask))
            if not messagebox.askyesno("Download from OneDrive?",
                                       f"{len(ask)} of {entry.name}'s files ({size}) are online-only.\n\n"
                                       "Viewing the image makes OneDrive download them in full."
                                       + self._no_pyramid_note(entry) + "\n\nContinue?", parent=self.root):
                self.status.config(text=f"{entry.name} not opened (online-only).")
                return
        self.show_entry(entry, full_res_ok=True if ask else None)

    def _no_pyramid_note(self, entry):
        """For the download question when opening `entry`: why its full files are needed (LAS X made no pyramid for it), and a reminder
        that the viewer can make one, once they are downloaded (right-click on the project). "" when it has a pyramid, or can't get one
        (a .lif, .vsi, a small image...: see xlef_pyramids.why_not; online-only files don't count, they are about to be downloaded)."""
        if entry.pyramid is not None or xlef_pyramids.why_not(entry, lambda f: False) is not None:
            return ""
        pid = self._project_of(self._item_of(entry))
        name = self.projects[pid]["name"] if pid in self.projects else "the project"
        return ("\n\nThis section has no pyramid (the small copies that the list's thumbnail and the zoomed-out view are made from, "
                "without downloading the full image). Once its files are downloaded, you can make one: right-click on the project "
                f"and choose \"Make pyramids...\" (it makes a copy of the project, {name}{xlef_pyramids.SUFFIX}.xlef, "
                "to open instead from then on).")

    def _files_to_ask(self, entry):
        """The large online-only files (see needs_asking_all) that showing `entry` would read: none when its pyramid can be used (its
        full-resolution files are then read only when zooming in, and asked about then), else its own."""
        if entry.pyramid and OpenImage(entry).pyramid is not None:
            return []
        files = entry.all_files()
        return [f for f in files if is_online_only(f)] if needs_asking_all(files) else []

    def _warn_about(self, entry):
        """An image's warning (see ImageEntry.warning): in the log each time it opens; in a box once a session for its folder (the
        images of one scan are alike: one box is enough)."""
        print(f"{entry.name}: {entry.warning}", flush=True)
        where = os.path.normcase(os.path.dirname(entry.xlif_path or ""))
        if where in self.warned_folders:
            return
        self.warned_folders.add(where)
        messagebox.showwarning("Check the channel names", f"{entry.name}:\n\n{entry.warning}", parent=self.root)

    def show_entry(self, entry, full_res_ok=None):
        """Show `entry`. full_res_ok: may its large online-only full-resolution files be downloaded when zooming in needs them (True:
        agreed to already; None: ask then; False: no)."""
        self.full_res_ok = full_res_ok
        if self.img is not None and self.img.entry is entry:
            self._remember_view()
        if entry.view is None:
            entry.full_res_declined = False    # (Cancel in the download question lasts until the section is opened again; one that opens
            #                                     zoomed in, as it was left, doesn't ask again just for being clicked on)
        self._download_first(next((i for i, x in self.entries.items() if x is entry), None))
        if entry.warning:
            self.root.after_idle(lambda: self._warn_about(entry))
        self._probe_speed(entry)
        names = tuple(c.name for c in entry.channels)
        shown = list(self.channels_on.get(names, ())) or [True] * len(entry.channels)
        kept = self.kept_images.pop(entry, None)        # (seen recently, or loaded in the background: its picture is in memory)
        self._kept_changed()
        self._close_image()
        kept_z = getattr(entry, "z_kept", None)
        if kept_z is not None:                          # (shown before this session: its plane, or Max / EFI, as it was left)
            self.z_mode, plane = kept_z[0], min(max(int(kept_z[1]), 0), entry.nz - 1)
        else:                                           # (the first time: the plane, or Max / EFI, of the image shown before)
            plane = min(self.z_max_plane if self.z_mode != "plane" else self.z, entry.nz - 1)
        self.z = self._z_for_mode(entry, self.z_mode, plane)                  # (a combined plane after the last: see OpenImage.max_z)
        instant = kept is not None and kept.has_all(self.z)
        if instant:
            self.img = kept
        else:
            if kept is not None:
                kept.close()
            n = len(entry.channels)
            self.show_message(f"Loading channel 1 of {n}..." if n > 1 else "Loading...")
            self.thumbs_go.clear()          # (the thumbnails wait until this image is shown: see _start_thumbnails)
            self.img = OpenImage(entry)
        self._show_loaded()
        # Each image opens with its own LAS X contrast; which channels are switched on carries over to images of the same channels,
        # even when images of other channels (an overview, say) were looked at in between.
        self.ch_settings = [{"on": on, "lo": c.black, "hi": c.white} for c, on in zip(entry.channels, shown)]
        self.flip_one.set(self._section_flipped(entry))
        self.flip_one_check.configure(state=tk.NORMAL)
        self.rotate_one.set(self._section_flipped(entry, "rotated"))
        self.rotate_button.configure(state=tk.NORMAL)
        self._restore_view()            # (here too: separated channels may be laid out anew next, which looks at whether all is in view)
        self._build_channel_controls()
        self._update_annotations_check()
        if entry.nz > 1 or getattr(entry, "vsi_efi", None):
            self.z_scale.config(to=entry.nz)
            self.z_max_plane = plane
            self.z_var.set(plane + 1)
            for b in self.z_mode_buttons.values():
                b.pack_forget()
            for mode, b in self.z_mode_buttons.items():         # (only those this image has, in order, above the slider)
                if (entry.nz > 1) if mode != "saved" else bool(getattr(entry, "vsi_efi", None)):
                    b.pack(side=tk.TOP, fill=tk.X, pady=(0, 2), before=self.z_up)
            self.z_frame.pack(side=tk.LEFT, fill=tk.Y, padx=(0, 4), before=self.ch_frame)
        else:
            self.z_frame.pack_forget()
        self._style_z_buttons()
        self._restore_view()
        self.analysis.call("image_shown", all=True)
        if instant and self.img.complete(self.z):
            self.loading = False
            self.redraw()
            self._update_cursor()
            self._start_overview_prefetch()
        elif instant and not self._want_sharp_level(self.img):     # (its small preview is in; the sharper copy waits for a zoom)
            self.loading = False
            self.redraw()
            self._update_cursor()
            self._start_overview_prefetch()
        elif instant:                   # (its first picture was loaded in the background: shown now, the sharper level read next)
            self.loading = True
            self.redraw(preview_only=True)
            self.thumbs_go.clear()
            self._load_overviews()
        else:
            self._load_overviews()

    def _load_overviews(self):
        """Read the overview of each channel in the background (the first read of a file is the slow part), showing each as it comes.
        With a pyramid, not its sharper copy after the first picture: its part in view is read when a zoom needs it (see
        _want_sharp_level)."""
        img, z, gen = self.img, self.z, self.generation
        self.loading = True
        self._update_cursor()
        n = len(img.entry.channels)
        plane = self._z_label(img, z)

        def on_disk():
            """For the status bar once it is read (asked of the files there, in the background: a round trip each on a network drive)."""
            mb = (img.entry.full_bytes if img.entry.full_bytes is not None else
                  sum(os.path.getsize(f) for f in img.entry.all_files() if os.path.exists(f))) / 1e6
            return f"{mb:,.0f} MB on disk"
        # With a pyramid, a level about the size of the fit view comes first (a quarter of the data, or less); the overview's own,
        # sharper level is read next and replaces it whole, once all its channels are in.
        quick = img.quick_level(max(img.entry.width, img.entry.height) * self.fit_scale)
        have_first = img.pyramid is not None and img.has_all(z)     # (first picture already loaded in the background: only sharpen)
        item = self._item_of(img.entry)
        last = [-1]

        def report(fraction):
            """How far the preview has got, after the name in the list ("45% preview"), as the background loader shows it."""
            pct = int(100 * fraction)
            if pct != last[0]:
                last[0] = pct
                self.results.put(("open_progress", gen, (item, pct)))

        if quick is None and not have_first:
            img.use_step(img.overview_step())       # (read below with img.overview(): at the pyramid's own step)

        def work():
            try:
                read(quick)
            except Exception as e:       # (always report: the thumbnails wait for this image)
                self.results.put(("error", gen, f"Can't read {img.entry.name}: {e}"))

        def read(quick):
            if quick is not None or have_first:
                # (the list's "% preview" is for the first picture only; the sharper level after it is read silently)
                first = have_first
                if not have_first:
                    report(0)
                    for c in range(n if quick is not None else 0):
                        if gen != self.generation:
                            return
                        self.results.put(("progress", gen, f"Reading {img.entry.name}{plane}: channel {c + 1} of {n} ..."))
                        a = img._from_pyramid(c, quick, z=z)
                        if a is None:
                            break
                        self.results.put(("quick", gen, (z, c, a, quick[1])))
                        report((c + 1) / n)
                    else:
                        first = quick is not None
                if first:
                    self.results.put(("open_progress", gen, None))
                    if not self._want_sharp_level(img):     # (the sharper copy waits until a zoom needs it)
                        self.results.put(("loaded", gen, on_disk()))
                        return
                sharp = []
                for c in range(n):
                    if gen != self.generation:
                        return
                    self.results.put(("progress", gen, f"Reading {img.entry.name}{plane}: sharper view, channel {c + 1} of {n} ..."))
                    sharp.append(img._from_pyramid(c, z=z))
                    if not first:
                        report((c + 1) / n)
                if all(a is not None for a in sharp):
                    self.results.put(("sharp", gen, (z, sharp, img.pyramid[1])))
                    self.results.put(("loaded", gen, on_disk()))
                    return
                # (a pyramid level's file is missing or unreadable: read from the image itself below, which says what is missing)
                img.use_step(img.overview_step())
            for c in range(n):
                if gen != self.generation:
                    return
                self.results.put(("progress", gen, f"Reading {img.entry.name}{plane}: channel {c + 1} of {n} ..."))
                try:
                    small = img.overview(z, c, lambda f, c=c: report((c + f) / n), stale=lambda: gen != self.generation)
                except StaleRead:
                    return              # (the z slider has moved on: the plane that is wanted now is read by its own thread)
                except FileNotFoundError:
                    self.results.put(("error", gen, self._missing_note(img, z, c)))
                    return
                except Exception as e:
                    self.results.put(("error", gen, f"Can't read channel {c + 1} of {img.entry.name}: {e}"))
                    return
                if small is None:
                    self.results.put(("error", gen, self._missing_note(img, z, c)))
                    return
                self.results.put(("overview", gen, None))
            self.results.put(("loaded", gen, on_disk()))

        threading.Thread(target=work, daemon=True).start()
        self.status.config(text=f"Reading {img.entry.name}{plane} ...")

    @staticmethod
    def _missing_note(img, z, c):
        """Why channel c of plane z couldn't be read (asked of the disk: os.path.exists only, no download)."""
        e = img.entry
        if img.combined(z):                 # (made of all the planes: the first plane missing a file, if any)
            z = next((k for k in img.layers(z) if not os.path.exists(e.files.get((k, c)) or "")), 0)
        path = e.files.get((z, c))
        if path is None:
            return f"Can't show {e.name}: its metadata names no image file for channel {c + 1}."
        if not os.path.exists(path):
            gone = sum(not os.path.exists(f) for f in e.all_files())
            what = ("none of its image files are there" if gone == len(e.all_files())
                    else f"{gone} of its {len(e.all_files())} image files are missing")
            return (f"Can't show {e.name}: {what} (only the metadata was copied?). Looked for {path}")
        return f"Can't read channel {c + 1} of {e.name} from {path}"

    # --- channel controls

    CH_LABEL_FONT = ("Segoe UI", 8)

    @staticmethod
    def short_channel_names(names, fits):
        """Each channel's name as its column has room for (`fits(text)`: True if it does; None, a channel LAS X left unnamed: ""): whole
        if it fits, else its beginning and "…". Where that leaves two alike (Channel1, Channel2 -> "Chan…" twice), the end that tells
        them apart is kept as well: the trailing number, else the last letter ("Ch…1", "Ch…2")."""
        def cut(name, tail=""):
            for n in range(len(name) - len(tail) - 1, 0, -1):
                text = name[:n].rstrip() + "…" + tail
                if fits(text):
                    return text
            return name[:1] + "…" + tail

        out = ["" if n is None else n if fits(n) else cut(n) for n in names]
        alike = [n is not None and out[i] != n and out.count(out[i]) > 1 for i, n in enumerate(names)]
        for i, n in enumerate(names):
            if alike[i]:
                m = re.search(r"\d+$", n)
                out[i] = cut(n, m.group() if m and len(m.group()) < len(n) else n[-1])
        return out

    def _channel_labels(self, slider_width):
        """The text above each channel's swatch: its name, shortened to the column's width (see short_channel_names)."""
        font = tkfont.Font(root=self.root, font=self.CH_LABEL_FONT)
        return self.short_channel_names([ch.name if ch.named else None for ch in self.img.entry.channels],
                                        lambda text: font.measure(text) <= slider_width - 4)     # (a ttk.Label is a few pixels wider than its text)

    def _build_channel_controls(self):
        self.analysis.call("channels_changed", all=True)
        self._show_equalized()
        for w in self.ch_frame.winfo_children():
            w.destroy()
        self.ch_widgets = []
        labels = None
        for i, (ch, st) in enumerate(zip(self.img.entry.channels, self.ch_settings)):
            # One column per channel: its name (as much as fits), its swatch (its color and number; click to switch the channel on/off,
            # grey when off), then its black/white slider standing up, with the white level above and the black level below.
            f = ttk.Frame(self.ch_frame)
            f.pack(side=tk.LEFT, fill=tk.Y, padx=2, pady=2)
            color = self._swatch_color(i)
            on = tk.BooleanVar(value=st["on"])
            label = ttk.Label(f, font=self.CH_LABEL_FONT, anchor=tk.CENTER)
            label.pack(fill=tk.X)
            swatch = tk.Label(f, text=str(i + 1), width=3, font=("Segoe UI", 9, "bold"), cursor="hand2", relief=tk.RAISED, bd=1)
            swatch.pack(pady=(0, 2))
            swatch.bind("<Button-1>", lambda e, i=i: self.toggle_channel(i))
            for ev in RIGHT_CLICKS:
                swatch.bind(ev, lambda e, i=i: self._channel_menu(i, e.x_root, e.y_root))
            name = ch.name + (f" ({ch.dye})" if ch.dye else "") + "\n" if ch.named else ""
            Tooltip(swatch, name + f"Click to show or hide this channel (or press {i + 1}).\nRight-click to change its color"
                            + (", edit it or remove it." if ch.derived is not None else "."))
            slider = RangeSlider(f, ch.max_value, st["lo"], st["hi"], color, command=lambda lo, hi, i=i: self._set_lo_hi(i, lo, hi),
                                 vertical=True)
            slider.pack(fill=tk.Y, expand=True)
            for ev in RIGHT_CLICKS:
                slider.bind(ev, lambda e, i=i: self.pick_channel_color(i))
            slider.bind("<Double-Button-1>", lambda e, i=i, s=slider: None if s._number_at(e) else (s.undo_press(), self.pick_channel_color(i)))
            Tooltip(slider, name + "Click the number above or below to type the white or black level.\nRight-click to change its color.",
                    at_pointer=True)                                                     # (as the swatch's, less showing and hiding; at the
                                                                                         # pointer: the slider is tall)
            if labels is None:
                labels = self._channel_labels(slider.winfo_reqwidth())
            label.configure(text=labels[i] or " ")      # (" ": an unnamed channel's column as tall as the others)
            label.configure(cursor="xterm")
            label.bind("<Double-Button-1>", lambda e, i=i: self.rename_channel(i))
            Tooltip(label, name + "Double-click to rename this channel (in every section that has it).")
            swatch.color = color
            swatch.keep_colors = True       # (styled by _show_channel_state)
            self.ch_widgets.append((on, slider, swatch))
            self._show_channel_state(i)
        if self.split:
            self._layout_panels()           # (this image's channels, each in a panel)

    def rename_channel(self, i):
        """Double-click on a channel's name above its swatch: a small box to rename it, in every section of this project that has a
        channel of that name (wherever it is in their list: the name, not the number, says which channel it is). Undoable (Ctrl+Z, all
        at once), and written by Save (into each .xlif, or a .vsi's edits file)."""
        if self.img is None or i >= len(self.img.entry.channels):
            return
        entry, old = self.img.entry, self.img.entry.channels[i].name
        pid = self._project_of(self._item_of(entry))
        others = list(self._entries_of(pid).values()) if pid else [entry]
        having = [e for e in others if any(c.name == old for c in e.channels)]
        lacking = len(others) - len(having)
        dlg = tk.Toplevel(self.root)
        dlg.title(f"Rename channel {i + 1}")
        dlg.transient(self.root)
        dlg.resizable(False, False)
        body = ttk.Frame(dlg, padding=12)
        body.pack(fill=tk.BOTH, expand=True)
        name = tk.StringVar(dlg, old)
        box = ttk.Entry(body, textvariable=name, width=36)
        box.pack(fill=tk.X)
        n = len(having)
        note = (f"Renames \"{old}\" in {'this section' if n == 1 else f'all {n} sections'} of this project that "
                f"{'has' if n == 1 else 'have'} a channel of that name.")
        if lacking:
            note += f" {lacking} other section{'s' * (lacking != 1)} {'has' if lacking == 1 else 'have'} none, and {'is' if lacking == 1 else 'are'} left as {'it is' if lacking == 1 else 'they are'}."
        ttk.Label(body, text=note, wraplength=300, justify=tk.LEFT, style="Muted.TLabel").pack(anchor=tk.W, pady=(6, 0))
        buttons = ttk.Frame(body)
        buttons.pack(fill=tk.X, pady=(10, 0))

        def done():
            new = name.get().strip()
            dlg.destroy()
            if not new or new == old:
                return
            changes = []
            for e in having:
                for k, c in enumerate(e.channels):
                    if c.name == old:
                        changes.append((e, k, old))
                        c.name, c.named = new, True
            self._did("chname", changes)
            self._channel_names_changed({e for e, _, _ in changes})
            m = len({e for e, _, _ in changes})
            self.status.config(text=f"Channel \"{old}\" renamed \"{new}\" in {m} section{'s' * (m != 1)}: not saved yet "
                                    "(Save writes it; Ctrl+Z undoes it)")
        ttk.Button(buttons, text="Cancel", command=dlg.destroy).pack(side=tk.RIGHT)
        ttk.Button(buttons, text="Rename", command=done).pack(side=tk.RIGHT, padx=(0, 6))
        dlg.bind("<Return>", lambda e: done())
        dlg.bind("<Escape>", lambda e: dlg.destroy())
        try:
            x, y = self.ch_widgets[i][2].winfo_rootx(), self.ch_widgets[i][2].winfo_rooty()
            dlg.geometry(f"+{x - 340}+{y - 20}")      # (by the channel's column, to its left)
            self._keep_on_screen(dlg)       # (on the viewer's monitor: one left of the main monitor has negative x, so not max(0, x))
        except (tk.TclError, IndexError):
            pass
        box.focus_set()
        box.select_range(0, tk.END)
        hold_input(dlg)
        self.rename_dialog = dlg                # (for tests)
        return dlg

    def _channel_names_changed(self, changed):
        """After channels of these images were renamed (or that was undone): the channel controls of the image on screen (the names
        above the swatches, the tips), the list's "unsaved" marks and Save."""
        if self.img is not None and self.img.entry in changed:
            self._build_channel_controls()
            self.redraw()
        for e in changed:
            self._label_item(self._item_of(e))
        self._update_annotations_check()

    def _show_channel_state(self, i):
        """A channel's swatch in its color (number in black or white, whichever reads), or grey when it is switched off; its slider too."""
        on, slider, swatch = self.ch_widgets[i]
        rgb = self.img.entry.channels[i].color
        light = 0.299 * rgb[0] + 0.587 * rgb[1] + 0.114 * rgb[2] > 0.5
        if on.get():
            swatch.configure(bg=swatch.color, fg="black" if light else "white", relief=tk.RAISED)
        else:
            swatch.configure(bg=PAL["off_bg"], fg=PAL["off_fg"], relief=tk.SUNKEN)
        slider.set_active(on.get())

    def _swatch_color(self, i):
        """The channel's color as the swatch and slider show it (a little muted, as LAS X's colors always were here)."""
        rgb = self.img.entry.channels[i].color
        return "#%02x%02x%02x" % tuple(int(200 * k + 30) for k in rgb)

    def _channel_menu(self, i, x_root, y_root):
        """Right-click on a channel's swatch: its color; a channel made in this viewer can also be removed, or made anew."""
        if not self.img or i >= len(self.img.entry.channels):
            return
        entry = self.img.entry
        ch = entry.channels[i]
        menu = tk.Menu(self.root, tearoff=0)
        menu.add_command(label="Change color...", command=lambda: self.pick_channel_color(i))
        busy = "a channel is being added" if self.subtract_job is not None else None
        reason = "an original channel" if ch.derived is None else busy
        add_menu_entry(menu, "Remove channel" + (f" ({reason})" if reason else "..."), lambda: self.remove_channel(entry, ch), reason is None)
        if ch.derived is not None:
            reason = busy or channel_subtract.why_not(entry) or ("built into the pyramid" if self._built_in(entry, ch) else None)
            add_menu_entry(menu, "Edit channel" + (f" ({reason})" if reason else "..."), lambda: self.subtract_channels(entry, ch),
                           reason is None)
        try:
            menu.tk_popup(int(x_root), int(y_root))
        finally:
            menu.grab_release()

    def pick_channel_color(self, i):
        """A channel's swatch menu, or a right-click on its slider: choose its LAS X colour map (see LutChooser)."""
        if self.img and i < len(self.img.entry.channels):
            LutChooser(self, i)

    def _set(self, i, key, value):
        if i >= len(self.ch_settings) or self.ch_settings[i][key] == value:
            return
        self.ch_settings[i][key] = value
        self.schedule_redraw()
        if key == "on":
            if self.img is not None and len(self.ch_settings) == len(self.img.entry.channels):
                self.channels_on[tuple(c.name for c in self.img.entry.channels)] = tuple(st["on"] for st in self.ch_settings)
            self._update_thumb_mask()

    def _thumb_shown(self, entry, mask=False):
        """Which channels the thumbnail of `entry` draws: the channel switches (on/off) last set for images of its channels (they are
        what it opens with: see show_entry); None: every channel. (Read by the thumbnail threads: thumb_mask is replaced whole, never
        changed in place.) mask: thumb_mask as it was earlier."""
        m = self.thumb_mask if mask is False else mask
        return (m or {}).get(tuple(c.name for c in entry.channels))

    def _update_thumb_mask(self):
        """After a channel was switched on or off: thumb_mask, and the thumbnails it changes (those of the images of the channels
        whose switches changed) made again."""
        old = self.thumb_mask
        new = {k: v for k, v in self.channels_on.items() if not all(v)}
        if new == old:
            return
        self.thumb_mask = new
        names = {k for k in set(old) | set(new) if old.get(k) != new.get(k)}
        self._refresh_thumbnails([i for i, e in self.entries.items() if tuple(c.name for c in e.channels) in names])

    def _set_lo_hi(self, i, lo, hi):
        """A slider moved: the image's contrast changed (an unsaved change: Save writes it into its .xlif; Undo takes back the whole
        drag at once)."""
        if i < len(self.ch_settings) and (self.ch_settings[i]["lo"], self.ch_settings[i]["hi"]) != (lo, hi):
            step = (id(self.img.entry), i, getattr(self.ch_widgets[i][1], "presses", 0))
            self._contrast_change([(i, lo, hi)], new_step=step != self.contrast_step)
            self.contrast_step = step

    def _contrast_change(self, changes, new_step=True):
        """Set the shown image's contrast: changes = [(channel, black, white)], kept in its channels (so it stays when coming back to
        the image) and remembered for Undo as one step (new_step False: part of the step before, as a slider drag). The project's other
        sections follow if they are equalized (see toggle_equalize)."""
        e = self.img.entry
        changes = [(i, lo, hi) for i, lo, hi in changes if (e.channels[i].black, e.channels[i].white) != (lo, hi)]
        if not changes:
            return
        before = [(e, i, e.channels[i].black, e.channels[i].white) for i, _, _ in changes]
        for i, lo, hi in changes:
            e.channels[i].black, e.channels[i].white = lo, hi
        pid = self._project_of(self._item_of(e))
        if self._is_equalized(pid):
            before += self._equalize(e, self._entries_of(pid).values(), {i for i, _, _ in changes})[0]
        if new_step or not self.history or self.history[-1][0] != "range":
            self._did("range", before)
        else:                           # (the same drag: the step keeps the values from before it)
            have = {(x, i) for x, i, _, _ in self.history[-1][1]}
            self.history[-1][1].extend(b for b in before if b[:2] not in have)
        for i, lo, hi in changes:
            self.ch_widgets[i][1].set(lo, hi)
            self.ch_settings[i]["lo"], self.ch_settings[i]["hi"] = lo, hi
        self.schedule_redraw()
        changed = {x for x, _, _, _ in self.history[-1][1]}     # (by the whole drag)
        if self.contrast_job is not None:
            self.root.after_cancel(self.contrast_job)
        self.contrast_job = self.root.after(400, lambda: self._contrast_settled(changed))    # (not on every step of a drag)

    def _contrast_settled(self, changed):
        """After contrast of these images changed (and the slider rests): the list's "unsaved" marks, Save, their thumbnails."""
        self.contrast_job = None
        self._show_ceiling()
        items = [i for i, e in self.entries.items() if e in changed]       # (not one closed meanwhile)
        for i in items:
            self._label_item(i)
        self._update_annotations_check()
        self._refresh_thumbnails(items)

    def toggle_channel(self, i):
        if self.img and i < len(self.ch_settings) and not isinstance(self.root.focus_get(), tk.Entry):
            on = self.ch_widgets[i][0]
            on.set(not on.get())
            self._show_channel_state(i)
            self._set(i, "on", on.get())
            if self.split:
                self._layout_panels()       # (a panel more, or one less)
            self._show_cursor_readout()     # (its value under the pointer gone, or back)

    def _auto_range(self, i):
        """Contrast from the overview: 0.1-99.9 percentile of the non-zero pixels (stitched scans have zero outside the tiles); or None."""
        if not self.img or (self.z, i) not in self.img.overviews:
            return None
        a = self.img.overviews[(self.z, i)]
        v = a[a > 0]
        if v.size == 0:
            return None
        lo, hi = np.percentile(v, [0.1, 99.9])
        return i, int(lo), max(int(hi), int(lo) + 1)

    def auto(self, i):
        r = self._auto_range(i)
        if r:
            self._contrast_change([r])

    def auto_all(self):
        if self.img:
            self._contrast_change([r for r in map(self._auto_range, range(len(self.ch_settings))) if r])

    def lasx_all(self):
        """Back to the contrast in the image's LAS X file (as last saved)."""
        if self.img:
            self._contrast_change([(i, ch.saved_black, ch.saved_white) for i, ch in enumerate(self.img.entry.channels)])

    # ---- levels that make up for different exposures

    @staticmethod
    def _light_of(e, i):
        """What channel i of the image was taken with (see channel_light). One made in this viewer: as the channel it was made from."""
        c = e.channels[i]
        if c.derived is not None:
            c = next((o for o in e.own_channels if c.derived["base"] in (o.name, o.saved_name)), c)
        return c.light

    def _equalize(self, src, entries, channels=None):
        """Give these images the levels that show them as bright as `src` is: its own, times how much more light each got. Channels are
        matched by name (the first of a name with the first, ...); channels: only these of src's. Returns ([(entry, channel, old black,
        old white)] of what changed, the images with a channel that can't be compared, those whose white level would be over the maximum, those
        with a channel that was compared). Not from or for a scan of the whole slide."""
        def numbered(e):
            seen = collections.Counter()
            out = {}
            for i, c in enumerate(e.channels):
                out[c.name, seen[c.name]] = i
                seen[c.name] += 1
            return out
        mine = {k: i for k, i in numbered(src).items() if channels is None or i in channels}
        before, unlike, over, alike = [], set(), set(), set()
        for e in entries:
            if e is src or is_overview(e) or is_overview(src):
                continue
            theirs = numbered(e)
            for key, i in mine.items():
                a, b = self._light_of(src, i), self._light_of(e, theirs[key]) if key in theirs else None
                if a is None or b is None or a[1] != b[1]:
                    unlike.add(e)
                    continue
                alike.add(e)
                c, ratio = e.channels[theirs[key]], b[0] / a[0]
                lo, hi = (round(v * ratio) for v in (src.channels[i].black, src.channels[i].white))
                if hi > c.max_value:
                    over.add(e)
                hi = max(1, min(hi, c.max_value))
                lo = max(0, min(lo, hi - 1))
                if (c.black, c.white) != (lo, hi):
                    before.append((e, theirs[key], c.black, c.white))
                    c.black, c.white = lo, hi
        return before, unlike, over, alike

    def _is_equalized(self, pid):
        return pid in self.projects and os.path.normcase(self.projects[pid]["path"]) in self.equalized

    def _show_equalized(self):
        """The checkbox as it is for the project of the image on show ("Use these levels ..." would undo what it does)."""
        on = self.img is not None and self._is_equalized(self._project_of(self._item_of(self.img.entry)))
        self.equalize_on.set(on)
        self.contrast_all_button.config(state=tk.DISABLED if on else tk.NORMAL)
        self._show_ceiling()

    def _ceilings(self, pid):
        """Channels of this project whose sections can't be equalized because a white level stops at its maximum: [(channel name, the
        images that stay too bright, how many times too bright the worst is, the highest white level of the image on show that all of
        them can follow (None if it can't be compared with them))]. From the levels as they are: a section is cut short if its white is at
        the maximum, yet lower for its light than another's."""
        rows = collections.defaultdict(list)
        for e in self._entries_of(pid).values():
            if is_overview(e):
                continue
            seen = collections.Counter()
            for i, c in enumerate(e.channels):
                light = self._light_of(e, i)
                if light is not None:
                    rows[c.name, seen[c.name], light[1]].append((e, c, light[0]))
                seen[c.name] += 1
        out = []
        for (name, _, _), group in rows.items():
            wanted = max(c.white / light for _, c, light in group)
            short = [(e, wanted * light / c.white) for e, c, light in group if c.white >= c.max_value and wanted * light > c.white * 1.01]
            if short:
                fits = min(c.max_value / light for _, c, light in group)
                mine = next(((c, light) for e, c, light in group if self.img is not None and e is self.img.entry), None)
                out.append((name, [e for e, _ in short], max(r for _, r in short),
                            None if mine is None else min(int(fits * mine[1]), mine[0].white - 1)))
        return out

    def _show_ceiling(self):
        """The note under "Equalize net exposure", while it is ticked and some sections stay too bright (see _ceilings)."""
        pid = self._project_of(self._item_of(self.img.entry)) if self.img is not None else None
        found = self._ceilings(pid) if pid is not None and self._is_equalized(pid) else []
        text = []
        for name, short, ratio, fits in found:
            here = self.img.entry in short
            text.append(f"{name}: white is at its maximum in " + ("this section" + (f" and {len(short) - 1} more" if len(short) > 1 else "") if here
                                                                  else f"{len(short)} section{'s' * (len(short) != 1)}")
                        + f", up to {100 * (ratio - 1):.0f}% too bright beside the others."
                        + (f" Set this section's white to {fits:,} or lower to match them all." if fits is not None else ""))
        text = "⚠ Not fully equalized\n" + "\n".join(text) if text else ""
        if self.ceiling_note.cget("text") != text:
            self.ceiling_note.config(text=text)
        if bool(text) != bool(self.ceiling_note.winfo_manager()):
            if text:                # (wrapped to the column as it is: it must not make it wider)
                self.ceiling_note.config(wraplength=max(self.equalize_check.winfo_width() - 14, 120))
                self.ceiling_note.pack(fill=tk.X, pady=(4, 0), after=self.equalize_check)
            else:
                self.ceiling_note.pack_forget()

    def toggle_equalize(self):
        """ "Equalize net exposure across all sections" was ticked: the other sections of the project get the shown one's levels, made up for
        their exposures, now and whenever a level of one is changed (_contrast_change), until it is unticked."""
        pid = self._project_of(self._item_of(self.img.entry)) if self.img is not None else None
        if pid is None:
            self._show_equalized()
            return
        path = os.path.normcase(self.projects[pid]["path"])
        if not self.equalize_on.get():
            self.equalized.discard(path)
            self._show_equalized()
            self.status.config(text="Sections are no longer equalized: their levels stay as they are now")
            return
        src = self.img.entry
        if is_overview(src):
            self._show_equalized()
            messagebox.showinfo("Equalize net exposure", "Open one of the sections first: the others are matched to the one on show.", parent=self.root)
            return
        if not any(self._light_of(src, i) for i in range(len(src.channels))):
            self._show_equalized()
            messagebox.showinfo("Equalize net exposure", f"The file of {src.name} doesn't say what light, exposure time and gain it was taken with, so the "
                                "other sections can't be matched to it.", parent=self.root)
            return
        before, unlike, over, alike = self._equalize(src, self._entries_of(pid).values())
        if not alike:
            self._show_equalized()
            messagebox.showinfo("Equalize net exposure", "No other section of this project can be matched to this one: their exposures aren't known, or "
                                "they have other channels, or were taken with another light or objective.", parent=self.root)
            return
        self.equalized.add(path)
        self._show_equalized()
        if before:
            self._did("range", before)
            self.contrast_step = None
            self._contrast_settled({e for e, _, _, _ in before})
        self.status.config(text=self._equalized_text(len({e for e, _, _, _ in before}), unlike, over))

    @staticmethod
    def _equalized_text(n, unlike, over):
        def count(k):
            return f"{k} section{'s' * (k != 1)}"
        return (f"Equalized: levels of {count(n)} changed to match this one" + (" (not saved yet)" if n else "")
                + (f"; {count(len(unlike))} with a channel that can't be compared, left as it is" if unlike else "")
                + (f"; {count(len(over))} still too bright: white is at its maximum" if over else ""))

    def _equalize_new(self, pid, items):
        """Sections were dragged into a project whose sections are equalized: they are, too, as part of the same step of Undo."""
        if not self._is_equalized(pid):
            return
        new = [self.entries[i] for i in items if i in self.entries]
        there = [e for i, e in self._entries_of(pid).items() if e not in new and not is_overview(e)]
        if self.img is not None and self.img.entry in there:
            there.insert(0, self.img.entry)
        if there and new:
            before = self._equalize(there[0], new)[0]
            if before:
                self._did("range", before)
                self._levels_shown(before)
                self._contrast_settled({e for e, _, _, _ in before})

    def _levels_shown(self, changes):
        """The sliders of the image on show, after its levels were changed by something else."""
        for e, i, _, _ in changes:
            if self.img is not None and self.img.entry is e and i < len(self.ch_widgets):
                c = e.channels[i]
                self.ch_widgets[i][1].set(c.black, c.white)
                self.ch_settings[i]["lo"], self.ch_settings[i]["hi"] = c.black, c.white
        self.schedule_redraw()

    def contrast_to_all(self):
        """ "Use these levels in all sections": the shown section's black and white levels for every other section of its project that has
        the same channels (by name, in the same order: a section of other channels is left as it is), kept within each one's own
        maximum. One step of Undo, written by Save."""
        if self.img is None:
            return
        src = self.img.entry
        names = [c.name for c in src.channels]
        pid = self._project_of(self._item_of(src))
        others = [e for e in (self._entries_of(pid).values() if pid else []) if e is not src]
        alike = [e for e in others if [c.name for c in e.channels] == names]
        changes = []
        for e in alike:
            for i, (ch, c) in enumerate(zip(src.channels, e.channels)):
                lo, hi = min(ch.black, c.max_value), min(ch.white, c.max_value)
                if (c.black, c.white) != (lo, hi):
                    changes.append((e, i, c.black, c.white))
                    c.black, c.white = lo, hi
        skipped = len(others) - len(alike)
        note = f" ({skipped} section{'s' * (skipped != 1)} with other channels left as {'it is' if skipped == 1 else 'they are'})" if skipped else ""
        if not changes:
            self.status.config(text=f"The other sections already have these levels{note}" if alike else
                                    f"No other section of this project has the same channels{note}")
            return
        self._did("range", changes)
        self.contrast_step = None
        changed = {e for e, _, _, _ in changes}
        self._contrast_settled(changed)
        self.status.config(text=f"These levels used in {len(changed)} other section{'s' * (len(changed) != 1)}{note}: not saved yet "
                                "(Save writes them; Ctrl+Z undoes it)")

    def _z_kind(self, img=None, z=None):
        """What plane z of the image shows: "plane", "max" (projection), "efi" (extended focus computed here) or "saved" (cellSens's)."""
        img = self.img if img is None else img
        z = self.z if z is None else z
        if img is None:
            return "plane"
        return "max" if z == img.max_z else "efi" if z == img.efi_z else "saved" if z == img.saved_efi_z else "plane"

    @staticmethod
    def _z_for_mode(entry, mode, plane):
        """The plane to show of `entry` for z_mode `mode` (a combined one after its last: see OpenImage.max_z), else `plane`: the saved
        extended focus if it has one (else the computed one, if it is a z-stack), ..."""
        nz = entry.nz
        if mode == "saved" and getattr(entry, "vsi_efi", None):
            return nz + 2
        if mode in ("saved", "efi") and nz > 1:
            return nz + 1
        if mode == "max" and nz > 1:
            return nz
        return plane

    def _z_label(self, img, z):
        """", z 3", ", max projection", ...: what is shown of a z-stack, for the status line ("" for a single plane)."""
        kind = self._z_kind(img, z)
        if kind == "plane":
            return f", z {z + 1}" if img.entry.nz > 1 else ""        # (numbered from 1, as the slider is)
        return {"max": ", max projection", "efi": ", extended focus", "saved": ", extended focus saved by cellSens"}[kind]

    def _layer_words(self, z=None):
        """"Layer 3 of 12", "Max projection of 12 layers", ...: for the status line."""
        z = self.z if z is None else z
        nz = self.img.entry.nz
        kind = self._z_kind(z=z)
        return {"max": f"Max projection of {nz} layers", "efi": f"Extended focus, computed from {nz} layers",
                "saved": "Extended focus, as saved by cellSens"}.get(kind, f"Layer {z + 1} of {nz}")

    def _style_z_buttons(self):
        """The Max / EFI / Saved EFI button of what is shown filled in."""
        kind = self._z_kind()
        for mode, b in self.z_mode_buttons.items():
            style_toggle(b, mode == kind)

    def toggle_z_mode(self, mode):
        """The Max, EFI and Saved EFI buttons: show that (see OpenImage.max_z), or, if it is on show, go back to the slider's plane."""
        if not self.img:
            return
        if self._z_kind() == mode:
            self.z_mode = "plane"
            self._go_to_z(self.z_var.get() - 1)
        else:
            target = self._z_for_mode(self.img.entry, mode, None)
            if target is None:
                return
            if self._z_kind() == "plane":
                self.z_max_plane = self.z
            self.z_mode = mode
            self._go_to_z(target)
        self._style_z_buttons()

    def step_z(self, delta):
        """The z buttons: one plane up or down (not past the first or last); from a combined plane, from the slider's plane."""
        if self.img and self.img.entry.nz > 1:
            here = self.z_var.get() - 1 if self._z_kind() != "plane" else self.z
            self.z_mode = "plane"
            shown = min(max(here + 1 + delta, 1), self.img.entry.nz)
            self.z_var.set(shown)
            self.on_z(shown)
            self._style_z_buttons()

    def on_z(self, value):
        z = int(float(value)) - 1          # (the slider counts planes from 1)
        if self._z_kind() != "plane":
            if z == self.z_max_plane:
                return                      # (not moved: the slider's value set again)
            self.z_mode = "plane"           # (the slider moved: back to one plane)
        self._go_to_z(z)
        self._style_z_buttons()

    def _go_to_z(self, z):
        """Show plane z (or the max projection: OpenImage.max_z)."""
        if TRACE_PATH and self.img and z != self.z:
            trace(f"on_z {self.z + 1} -> {z + 1}: previews in for it: {self.img.has_all(z)}, complete: {self.img.complete(z)}")
        if self.img and z != self.z:
            self.z = z
            self.generation += 1
            if getattr(self, "z_job", None) is not None:
                self.root.after_cancel(self.z_job)
                self.z_job = None
            self._use_prefetched_previews(z)
            if self.img.has_all(z) and (self.img.complete(z) or not self._want_sharp_level(self.img)):
                # (a note left by a layer the slider passed on the way, "reading when the slider stops", would stay: nothing reads now)
                self.status.config(text=self._layer_words(z))
                # A read of the layer passed on the way is stale now and ends without saying so (see _load_overviews): its "loading" would
                # stay, with the hourglass, and keep the sharp view of this layer from being drawn (see redraw).
                self.loading = False
                self._set_open_progress(None)
                self.redraw()
            else:
                # Dragging the slider passes every plane on the way: reading each (hundreds of MB, for a compressed stack) would bury the
                # one that is wanted. The read starts when the slider has rested for a moment.
                kind = self._z_kind(z=z)
                self.status.config(text={"max": "Max projection: reading every plane ...",
                                         "efi": "Extended focus: reading every plane ...",
                                         "saved": "Extended focus saved by cellSens: reading ..."}.get(
                                             kind, f"z = {z + 1}: reading when the slider stops ..."))
                self.z_job = self.root.after(Z_SETTLE_MS, self._load_overviews_for_z, self.generation)
                if any(r["entry"] is self.img.entry and r["key"][1] == z for r in self.regions):
                    # A sharp view of this layer was read ahead: drawn now (it also becomes the kept view, which the previews' redraws
                    # below are laid over: else they draw the coarse preview alone, enlarged, until the layer is loaded).
                    self.redraw()

    def _use_prefetched_previews(self, z):
        """Moving to layer z: if its previews were read ahead at the pyramid's own step while the viewer was showing a coarser one (the
        first picture of a pyramid: see use_step), show the finer ones: sharper, and nothing to load."""
        img = self.img
        fine = img.overview_step()
        if (img.pyramid is not None and fine != img.ov_step and not img.has_all(z)
                and all((z, c) in img.stashed.get(fine, {}) for c in range(len(img.entry.channels)))):
            img.use_step(fine)
            self.shrunk.clear()

    def _load_overviews_for_z(self, gen):
        self.z_job = None
        if self.img is not None and gen == self.generation:
            self._load_overviews()

    # --- view geometry

    def canvas_size(self):
        """The size of the view, as it is worked out (unturned): the canvas's, the other way round when the section is turned a
        quarter (see _quarter; screen_size is the canvas's own)."""
        w, h = max(self.canvas.winfo_width(), 1), max(self.canvas.winfo_height(), 1)
        return (h, w) if self._quarter() % 2 else (w, h)

    def clamp_view(self):
        """No zooming out past the fit view, no panning past the image edges."""
        if not self.img:
            return
        e = self.img.entry
        cw, ch = self.canvas_size()
        self.fit_scale = min(cw / e.width, ch / e.height)
        self.scale = min(max(self.scale, self.fit_scale), MAX_ZOOM)
        for attr, size, view in (("cx", e.width, cw), ("cy", e.height, ch)):
            half = view / self.scale / 2
            v = getattr(self, attr)
            v = size / 2 if half * 2 >= size else min(max(v, half), size - half)
            setattr(self, attr, v)

    def fit(self, redraw=True):
        if not self.img:
            return
        self._stop_glide()
        self.scale = 0
        self.pixel_grid = False
        self.cx, self.cy = self.img.entry.width / 2, self.img.entry.height / 2
        self.clamp_view()
        if redraw:
            self.schedule_redraw(0)

    def zoom_to(self, scale, sx=None, sy=None):
        """Zoom to `scale`, keeping the image point under screen point (sx, sy) (default: the centre) in place."""
        if not self.img:
            return
        self._stop_glide()
        if self._set_zoom(scale, sx, sy):
            self.schedule_redraw(0)

    def _set_zoom(self, scale, sx=None, sy=None):
        """The view's geometry for zoom_to, not drawn: True if it changed (False at the zoom limit already)."""
        cw, ch = self.canvas_size()
        sx = self.screen_size()[0] / 2 if sx is None else sx
        sy = self.screen_size()[1] / 2 if sy is None else sy
        ix, iy = self.screen_to_image(sx, sy)
        sx, sy = self._from_screen(sx, sy)
        before = (self.scale, self.cx, self.cy)
        self.scale = scale
        self.clamp_view()
        if self.scale < MAX_ZOOM - 1e-9:
            self.pixel_grid = False
        self.cx = ix - (sx - cw / 2) / self.scale
        self.cy = iy - (sy - ch / 2) / self.scale
        self.clamp_view()
        # (already at the zoom limit: a redraw would only blink, blurry then sharp again)
        return not np.allclose((self.scale, self.cx, self.cy), before, rtol=0, atol=1e-6)

    def screen_to_image(self, sx, sy):
        cw, ch = self.canvas_size()
        sx, sy = self._from_screen(sx, sy)
        return self.cx + (sx - cw / 2) / self.scale, self.cy + (sy - ch / 2) / self.scale

    def _view_corners(self):
        """The image points at the canvas's top-left and bottom-right corners, as if unflipped (ix0 <= ix1 either way)."""
        cw, ch = self.canvas_size()
        return (self.cx - cw / 2 / self.scale, self.cy - ch / 2 / self.scale,
                self.cx + cw / 2 / self.scale, self.cy + ch / 2 / self.scale)

    def on_flip_toggle(self):
        self.settings["flip_left_right"] = self.flip_x.get()
        self.thumb_grid.update_orientation()           # (every thumbnail: mirrored as its section is)
        if self.img:
            self.redraw()

    def _orientation(self, entry):
        """(flipped, quarter turns clockwise) of a section as it is shown when opened (see _section_flipped), without changing anything:
        this computer's note if there is one (kept, or not saved into the file yet), else the entry's."""
        notes = [self._flip_note(entry, kind) for kind in ("flipped", "rotated")]
        flipped = bool(entry.flipped if notes[0] is None else notes[0])
        return flipped, int(entry.rotated if notes[1] is None else notes[1]) % 4

    @staticmethod
    def _turn_first(flipped, q):
        """A stored (flipped, quarter turns) as the turn that comes first, before the flip: the picture is the same (a flip then a turn
        is the turn the other way, then the flip)."""
        return (-q) % 4 if flipped else q

    def _orientation_words(self, entry, long=False):
        """A section's own turn and flip, as words after its name ("rotated 90°", "flipped", both: the turn first, then the flip, as
        the picture is made), or "" for neither."""
        flipped, q = self._orientation(entry)
        q = self._turn_first(flipped, q)
        words = [f"rotated {q * 90}°"] * bool(q) + [("then " if long and q else "") + "flipped" + (" left for right" if long else "")] * flipped
        return (" and " if long else ", ").join(words)

    def _thumb_orient(self, item):
        """For the thumbnail grid: (mirrored left-right, mirrored top-bottom, badge) of an image's thumbnail, as the view shows it
        ("Flip all sections" included; the badge is the section's own flip and rotation only)."""
        e = self.entries.get(item)
        if e is None:
            return False, 0, ""
        flipped, q = self._orientation(e)
        first = self._turn_first(flipped, q)
        badge = ", ".join([f"{first * 90}°"] * bool(first) + ["flipped"] * flipped)
        return bool(self.flip_x.get()) ^ flipped, (-q) % 4 if flipped else q, badge

    def _thumb_ann_key(self, item):
        """For the thumbnail grid: None (Show annotations off, or nothing to draw on this image's thumbnail), else a value that changes
        with any of its visible annotations (texts left out: at thumbnail size their words would cover the picture)."""
        e = self.entries.get(item)
        if e is None or not e.ann_um or not e.width or not e.height or not self.show_annotations.get():
            return None
        key = tuple((tuple(a.attrs.items()), tuple(a.verts)) for a in e.annotations if a.visible and a.kind != "text")
        return key or None

    def _thumb_annotations(self, item, image):
        """An image's thumbnail with its visible annotations drawn on it (no texts): outlines and lines in their colours, about 1.5 px
        wide (drawn at twice the size, then shrunk, so that they are smooth), at least a pixel long however small they are."""
        e = self.entries[item]
        w, h = image.size
        k = 2
        layer = Image.new("RGBA", (w * k, h * k), (0, 0, 0, 0))
        draw = ImageDraw.Draw(layer)
        sx, sy = w * k / e.width, h * k / e.height
        um = 1e6 / e.ann_um
        for a in e.annotations:
            if not a.visible or a.kind == "text":
                continue
            pts = [((e.width / 2 + x * um) * sx, (e.height / 2 + y * um) * sy) for x, y in a.points()]
            if not pts:
                continue
            if a.kind in CLOSED and len(pts) >= 3:
                pts.append(pts[0])
            try:
                if len(pts) >= 2 and max(abs(p[0] - pts[0][0]) + abs(p[1] - pts[0][1]) for p in pts) >= 1:
                    draw.line(pts, fill=a.color, width=3, joint="curve")
                else:                                       # (smaller than a pixel: a dot, so that it is still seen)
                    x, y = pts[0]
                    draw.ellipse((x - 1.5, y - 1.5, x + 1.5, y + 1.5), fill=a.color)
            except ValueError:                              # (a colour PIL doesn't know)
                continue
        out = image.convert("RGBA")
        out.alpha_composite(layer.resize((w, h), Image.BOX))
        return out.convert("RGB")

    @staticmethod
    def _flip_key(entry):
        key = os.path.normcase(os.path.normpath(entry.xlif_path))
        return key + f"#{entry.vsi[1]}" if entry.vsi else key           # (the scenes of a .vsi share its one file)

    def _flip_in_files(self):
        """Settings: "Flip this section" is saved into the section's .xlif (see write_flip), not kept on this computer."""
        return self.settings.get("flip_in_files", True)

    def _flip_note(self, entry, kind="flipped"):
        """This computer's note of the section's flip (kind "flipped": True, False) or turn ("rotated": quarter turns clockwise, 0-3),
        by its .xlif's path, or None (none). In the settings: "flipped_sections" / "unflipped_sections"; "rotation_sections" {path:
        quarter turns} (and, from earlier versions, "rotated_sections" / "unrotated_sections": 180° / none). Kept while they aren't
        saved into the files, or by an earlier version."""
        key = self._flip_key(entry)
        if kind == "rotated" and key in self.settings.get("rotation_sections", {}):
            return int(self.settings["rotation_sections"][key]) % 4
        on = (True if key in self.settings.get(f"{kind}_sections", []) else
              False if key in self.settings.get(f"un{kind}_sections", []) else None)
        return on if kind != "rotated" or on is None else (2 if on else 0)

    def _set_flip_note(self, entry, on, kind="flipped"):
        """Note the section's flip (or turn, see _flip_note) on this computer (None: forget the note)."""
        key = self._flip_key(entry)
        for name in (f"{kind}_sections", f"un{kind}_sections"):
            if key in self.settings.get(name, []):
                self.settings[name] = [k for k in self.settings[name] if k != key]
        if kind == "rotated":
            turns = self.settings.setdefault("rotation_sections", {})
            turns.pop(key, None)
            if on is not None:
                turns[key] = int(on) % 4
            return
        if on is not None:
            self.settings.setdefault(f"{kind}_sections" if on else f"un{kind}_sections", []).append(key)

    def _section_flipped(self, entry, kind="flipped"):
        """Whether the section is shown flipped (kind "flipped"), or its quarter turns ("rotated"). Saved into the files (the setting): as in
        its .xlif, or as changed here and not saved yet; a note on this computer (from an earlier version, or from when the setting was
        off) counts as such a change, until Save writes it into the file. Else: this computer's note, or, without one, the .xlif's."""
        note = self._flip_note(entry, kind)
        now, saved = getattr(entry, kind), getattr(entry, "saved_" + kind)
        if not self._flip_in_files():
            return now if note is None else note
        if note is not None and note == saved:
            self._set_flip_note(entry, None, kind)        # (the file says so already)
        elif note is not None and note != now:
            setattr(entry, kind, note)
            self._label_item(self._item_of(entry))
            self._update_annotations_check()
        return getattr(entry, kind)

    def rotate_section(self):
        """Rotate +90°: the section a quarter turn further clockwise (after 270°, back to 0), about the middle of the view; the whole
        section in view again if it was (the view's shape turns with it)."""
        if not self.img:
            return
        fitted = self.scale <= self.fit_scale * (1 + 1e-6)
        self.rotate_one.set((self.rotate_one.get() + 1) % 4)
        if fitted:
            self.fit(redraw=False)
        else:
            self.clamp_view()
        self.on_flip_one_toggle("rotated")

    def on_flip_one_toggle(self, kind="flipped"):
        """"Flip this section" (or its turn, kind "rotated": see rotate_section): written into its .xlif by Save (until then, marked
        unsaved), or, with that setting off, noted on this computer at once."""
        if not self.img:
            return
        e = self.img.entry
        if kind == "flipped" and self.rotate_one.get() % 2:
            # (turned a quarter: the flip mirrors the picture as it is on the screen, left for right, i.e. after the turn. Stored
            # as "flipped, then turned": the same picture is the flip then the turn the other way, so the turn becomes that)
            self.rotate_one.set((-self.rotate_one.get()) % 4)
            self.on_flip_one_toggle("rotated")
        on = self.flip_one.get() if kind == "flipped" else self.rotate_one.get() % 4
        if self._flip_in_files():
            setattr(e, kind, on)
            self._set_flip_note(e, None, kind)
            self._label_item(self._item_of(e))
            self._update_annotations_check()
        else:
            self._set_flip_note(e, None if on == getattr(e, kind) else on, kind)
            self._label_item(self._item_of(e))
        if kind == "rotated":                       # (its thumbnail turns too: the flip's is redrawn by _label_item)
            self.thumb_grid.update_orientation([self._item_of(e)])
        self.redraw()

    def set_flip_in_files(self, on):
        """The setting: "Flip this section" saved into the files, or kept on this computer. Turned off, flips not saved yet are noted
        on this computer instead (and are no longer unsaved); turned on, the notes become unsaved changes (see _section_flipped)."""
        self.settings["flip_in_files"] = on
        if not on:
            for item, e in self.entries.items():
                if e.flip_changed:
                    for kind in ("flipped", "rotated"):
                        if getattr(e, kind) != getattr(e, "saved_" + kind):
                            self._set_flip_note(e, getattr(e, kind), kind)
                            setattr(e, kind, getattr(e, "saved_" + kind))
                    self._label_item(item)
        self._save_settings()
        if self.img:
            self.flip_one.set(self._section_flipped(self.img.entry))
            self.rotate_one.set(self._section_flipped(self.img.entry, "rotated"))
            self.redraw()
        self._update_annotations_check()

    def _flipped(self):
        """The view is mirrored left for right: by "Flip all sections" or "Flip this section" (both: not mirrored)."""
        shown = self.img is not None
        return bool(self.flip_x.get()) ^ (shown and bool(self.flip_one.get()))

    def _quarter(self):
        """The view's turn, in quarter turns clockwise (0-3), applied before the mirror of _flipped. As stored (see write_flip), the
        section is flipped by its own "Flip this section" first, then turned by Rotate +90°, then mirrored by "Flip all sections"
        (clicking Flip this section on a section turned a quarter mirrors it as it is on the screen: the stored turn is reversed then,
        see on_flip_one_toggle; the words for it are the turn first: see _turn_first). With its own flip, the turn goes
        the other way before that mirror (a mirror then a turn is the turn the other way, then the mirror), so that each click of
        Rotate +90° turns the picture clockwise on the screen (counterclockwise only with "Flip all sections": all of it mirrored)."""
        if self.img is None:
            return 0
        q = int(self.rotate_one.get()) % 4
        return (-q) % 4 if self.flip_one.get() else q

    def screen_size(self):
        """The canvas's own size (canvas_size is the view's: the other way round when the view is turned a quarter)."""
        return max(self.canvas.winfo_width(), 1), max(self.canvas.winfo_height(), 1)

    def _to_screen(self, x, y):
        """A point of the view (worked out unturned and unmirrored, in a canvas_size() frame) -> where it is on the canvas: turned
        (_quarter), then mirrored (_flipped). The view's pictures are turned and mirrored the same way (see _orient_picture)."""
        vw, vh = self.canvas_size()
        q = self._quarter()
        if q == 1:
            x, y = vh - y, x
        elif q == 2:
            x, y = vw - x, vh - y
        elif q == 3:
            x, y = y, vw - x
        if self._flipped():
            x = self.screen_size()[0] - x
        return x, y

    def _from_screen(self, x, y):
        """A canvas point (the pointer's, ...) -> the point of the view it shows (the inverse of _to_screen)."""
        if self._flipped():
            x = self.screen_size()[0] - x
        vw, vh = self.canvas_size()
        q = self._quarter()
        if q == 1:
            x, y = y, vh - x
        elif q == 2:
            x, y = vw - x, vh - y
        elif q == 3:
            x, y = vw - y, x
        return x, y

    def _orient_picture(self, im):
        """A picture of the view (a PIL image in the view's frame) as the canvas shows it: turned, then mirrored (see _to_screen)."""
        im = turned(im, self._quarter())
        return im.transpose(Image.FLIP_LEFT_RIGHT) if self._flipped() else im

    def _orient_place(self, left, top, w, h):
        """Where a w x h picture at (left, top) of the view goes on the canvas (its top-left corner), once turned and mirrored."""
        (x0, y0), (x1, y1) = self._to_screen(left, top), self._to_screen(left + w, top + h)
        return min(x0, x1), min(y0, y1)

    def show_message(self, text):
        """Words in the middle of the image area ("Loading...", ...) until a picture replaces them (any drawing clears the canvas)."""
        self.canvas_message = text
        self._each_canvas(lambda: self.canvas.delete("all"))
        if text:
            cw, ch = self.screen_size()
            self.canvas.create_text(cw / 2, ch / 2, text=text, fill="#b0b0b0", font=("Segoe UI", 16), tags="message",
                                    width=max(cw - 60, 200), justify=tk.CENTER)

    def on_resize(self):
        if self.photo is None and getattr(self, "canvas_message", ""):
            self.show_message(self.canvas_message)          # (kept in the middle)
        going = self.glide["goal"] if self.glide is not None and "goal" in self.glide else None
        self._stop_glide()
        if self.img and going is not None:          # (on its way to another place, see travel_to: still there, from where it is)
            self.clamp_view()
            self.redraw(preview_only=True)
            self.travel_to(*going)
        elif self.img:
            at_fit = abs(self.scale - self.fit_scale) < 1e-9
            self.clamp_view()
            if at_fit:
                self.fit(redraw=False)
            self.schedule_redraw()

    def _smooth_zoom(self):
        """Settings: "Prioritize zoom smoothness over pure speed" (on unless switched off)."""
        return self.settings.get("smooth_zoom", True)

    def on_wheel(self, event, delta=None):
        """A wheel click: one zoom step. Smooth zoom (Settings): the zoom glides there (see _glide_frame), through pictures made from
        the one on screen, and the clicks that come meanwhile move where it glides to; else taken at once, and clicks that come while
        a step is drawn are drawn together, as one jump."""
        self._drag_over(event)
        d = event.delta if delta is None else delta
        if not self._smooth_zoom():
            if d > 0 and self.img is not None and self.scale >= MAX_ZOOM - 1e-9:
                if not self.pixel_grid:
                    self.pixel_grid = True
                    self.schedule_redraw(0)
                return
            if d < 0 and self.pixel_grid:
                self.pixel_grid = False
                self.schedule_redraw(0)
                return
            self._moving()
            self.zoom_to(self.scale * (ZOOM_STEP ** wheel_notches(d)), event.x, event.y)
            return
        if self.img is None:
            return
        if self.glide is not None and "view" in self.glide:         # (on its way somewhere, see travel_to: the zoom starts from here)
            self._stop_glide()
            if self.base_view["z"] != self.z:
                self.redraw(preview_only=True)       # (a picture of this plane to zoom)
        g = self.glide
        goal = g["target"] if g is not None else self.scale
        if d > 0 and goal >= MAX_ZOOM - 1e-9:
            if g is None and not self.pixel_grid:   # (at the largest zoom already: show the pixels' edges instead)
                self.pixel_grid = True
                self.schedule_redraw(0)
            return
        if d < 0 and self.pixel_grid:               # (back from the grid: the same zoom, smooth again)
            self.pixel_grid = False
            self.schedule_redraw(0)
            return
        target = min(max(goal * ZOOM_STEP ** wheel_notches(d), self.fit_scale), MAX_ZOOM)
        if not self._can_glide():
            self._moving()
            self.zoom_to(target, event.x, event.y)
            return
        if g is None and abs(target - self.scale) < 1e-9:
            return
        if self.redraw_job:                         # (the drawing at the end of a glide just ended: not yet, the zoom moves on)
            self.root.after_cancel(self.redraw_job)
            self.redraw_job = None
        if g is None:
            self.glide = {"target": target, "x": event.x, "y": event.y, "img": self.img, "t": time.perf_counter() - 1 / 60,
                          "frames": 0, "start": time.perf_counter()}
            self._backdrop()                        # (made in the background if not here yet: for zooming out)
            self.glide_job = self.root.after(0, self._glide_frame)
        else:
            g.update(target=target, x=event.x, y=event.y)

    def _can_glide(self):
        """A glide's pictures can be made from the one on screen (see _put): one there, of this image, for each canvas, at this size."""
        b = self.base_view
        return (b is not None and self.img is not None and b["img"] is self.img and len(b["ims"]) == len(self.canvases)
                and b["size"] == self.canvas_size())

    def _stop_glide(self):
        """The glide given up where it is (a drag, fit, another image, the window resized, ...), and the view drawn properly there."""
        if self.glide_job is not None:
            self.root.after_cancel(self.glide_job)
            self.glide_job = None
        if self.glide is not None:
            self.glide = None
            self.schedule_redraw(0)

    def travel_to(self, cx, cy, scale, z=None):
        """The view taken to image point (cx, cy) at zoom `scale`, slowly enough to see which way it goes (see travel_path); and to plane z,
        if given, blending through the planes between on the way (as when focusing), as another plane all at once looks like another
        place. At once, if there is no picture to do it with."""
        if self.img is None:
            return
        was = self.plane_seen()
        self._stop_glide()
        turn = z is not None and z != self.z

        def go_to_z():
            if turn:
                self.z_var.set(z + 1)
                self.on_z(z + 1)
        start = (self.cx, self.cy, self.scale)
        self.cx, self.cy, self.scale = cx, cy, scale
        self.clamp_view()
        end = (self.cx, self.cy, self.scale)
        luts = make_luts(self.img.entry.channels, self.ch_settings)
        first, last = was, z if turn else self.z
        if (first == last and np.allclose(start, end, rtol=0, atol=1e-6)) or not self._can_glide() or all(t is None for t in luts):
            go_to_z()
            self.schedule_redraw(0)
            return
        self.pixel_grid = False
        self.cx, self.cy, self.scale = start
        view, seconds = travel_path(start, end, self.canvas_size())
        if first != last:
            seconds = max(seconds, min(TRAVEL_PLANES + 0.05 * abs(last - first), 1.0))
        views = [view(k / 20) for k in range(21)]
        g = {"view": view, "goal": (cx, cy, scale), "seconds": seconds, "p": 0.0, "img": self.img, "z": last, "from": first, "views": views,
             "planes": [(0.0, first, self._travel_patches(first, views, luts, first == last))]}
        self.glide = g                              # (from here on, nothing else draws: see redraw)
        go_to_z()
        if self.redraw_job:                         # (not before it is there)
            self.root.after_cancel(self.redraw_job)
            self.redraw_job = None
        if first != last:
            nz = self.img.entry.nz
            step = 1 if last > first else -1
            between = list(range(first + step, last, step)) if first < nz and last < nz else []
            between = [k for k in between if self.img.has_all(k)]
            if len(between) > TRAVEL_BETWEEN:       # (evenly spread)
                between = [between[round((k + 0.5) * len(between) / TRAVEL_BETWEEN - 0.5)] for k in range(TRAVEL_BETWEEN)]
            if self.img.has_all(last):
                g["planes"] += [(abs(k - first) / abs(last - first), k, self._travel_patches(k, views, luts, k == last)) for k in between + [last]]
        g["t"] = time.perf_counter()
        self.glide_job = self.root.after(0, self._travel_frame)

    def plane_seen(self):
        """The plane on show; on the way to another one (see travel_to), the one the picture is nearest to by now."""
        g = self.glide
        if g is None or g.get("from", self.z) == self.z or self.img is None or len(g["planes"]) < 2:
            return self.z if g is None or "from" not in g or len(g["planes"]) > 1 else g["from"]
        if max(g["from"], g["z"]) >= self.img.entry.nz:             # (from a picture made of all the planes)
            return g["from"] if self._travel_part() < 0.5 else g["z"]
        return round(g["from"] + (g["z"] - g["from"]) * self._travel_part())

    def _travel_part(self):
        """How much of the way between the planes is behind (0 to 1): gently at both ends."""
        p = min(self.glide["p"], 1.0)
        return p * p * (3 - 2 * p)

    def _travel_patches(self, z, views, luts, ends):
        """Plane z for the way through `views`, from the previews in memory: [(a PIL image per canvas, image pixels per its pixel, its left,
        its top)]: all that comes into view, no larger than a few screens; and (ends) then, if that made it coarser, the last view."""
        img, e, st = self.img, self.img.entry, self.img.ov_step
        ovs = [img.overviews.get((z, c)) if t is not None else None for c, t in enumerate(luts)]
        if any(o is None and t is not None for o, t in zip(ovs, luts)):
            return []
        cw, ch = self.canvas_size()

        def patch(views, most):
            i0, j0 = (max(0, int(min(v[k] - n / 2 / v[2] for v in views) // st)) for k, n in ((0, cw), (1, ch)))
            i1, j1 = (int(max(v[k] + n / 2 / v[2] for v in views) // st) + 2 for k, n in ((0, cw), (1, ch)))
            by = 1
            while (min(i1, e.width // st) - i0) * (min(j1, e.height // st) - j0) > most * by * by:
                by *= 2
            crops = [None if o is None else np.ascontiguousarray(o[j0:j1:by, i0:i1:by]) for o in ovs]
            if any(a is not None and not a.size for a in crops):
                return None, by
            return ([Image.fromarray(rgb) for rgb in mix_panels(crops, luts, list(self.panel_channels))], st * by, i0 * st, j0 * st), by
        whole, by = patch(views, max(600_000, cw * ch))
        last = patch(views[-1:], 2_000_000)[0] if by > 1 and ends else None
        return [p for p in (whole, last) if p is not None]

    def _travel_frame(self):
        """One picture on the way (see travel_to), as _glide_frame's of the zoom."""
        self.glide_job = None
        g = self.glide
        if g is None:
            return
        now = time.perf_counter()
        g["p"] += min(now - g["t"], 0.05) / g["seconds"]           # (at most 0.05 s: after a pause, e.g. a picture drawn, no jump)
        g["t"] = now
        ended = g["img"] is not self.img or g["z"] != self.z or not self._can_glide()        # (e.g. the z slider moved: there at once)
        if g["img"] is self.img:
            self.cx, self.cy, self.scale = g["goal"] if ended else g["view"](g["p"])
            self.clamp_view()
        if ended or g["p"] >= 1:
            self._stop_glide()
            return
        if g["planes"][-1][1] != self.z and self.img.has_all(self.z):          # (the plane was still being read when it set off)
            g["planes"] = [(self._travel_part(), *g["planes"][-1][1:]), (1.0, self.z, self._travel_patches(
                self.z, g["views"], make_luts(self.img.entry.channels, self.ch_settings), True))]
            g["t"] = time.perf_counter()
        self._moving()
        self._draw_glide()
        self.root.update_idletasks()
        if self.glide is g:
            self.glide_job = self.root.after(1, self._travel_frame)

    def _travel_pictures(self, cw, ch):
        """The view now, on the way (see travel_to), a picture per canvas: of the plane it is passing, or of two blended."""
        g, b, part = self.glide, self.base_view, self._travel_part()
        planes = g["planes"]
        k = next((k for k in range(len(planes) - 1, 0, -1) if planes[k][0] <= part), 0)
        mix = min(max((part - planes[k][0]) / max(planes[k + 1][0] - planes[k][0], 1e-6), 0.0), 1.0) if k + 1 < len(planes) else 0.0
        left, top = self.cx - cw / 2 / self.scale, self.cy - ch / 2 / self.scale

        def picture(plane, panel):
            _, z, patches = plane
            frame = Image.new("RGB", (cw, ch), self.canvas_rgb)
            layers = [(ims[panel], (1 / (self.scale * f), (left - x0) / f, 1 / (self.scale * f), (top - y0) / f))
                      for ims, f, x0, y0 in patches if panel < len(ims)]
            if b["z"] == z:                         # (sharper, where it set off)
                layers.append((b["ims"][panel], self._base_map(b, cw, ch)))
            rects = [self._glide_rect(m, im.width, im.height, cw, ch) for im, m in layers]
            under = max((n for n, r in enumerate(rects) if r == (0, 0, cw, ch)), default=0)         # (what is wholly covered isn't drawn)
            for (im, m), r in list(zip(layers, rects))[under:]:
                self._glide_paste(frame, im, m, cw, ch, r)
            return frame
        out = []
        for panel in range(len(b["ims"])):
            frame = picture(planes[k], panel)
            if mix > 0.004:
                frame = Image.blend(frame, picture(planes[k + 1], panel), mix)
            out.append(self._orient_picture(frame) if self._flipped() or self._quarter() else frame)
        return out

    def _base_map(self, b, cw, ch):
        """Where the last picture drawn properly falls in the view now, as (ax, bx, ay, by): see _draw_glide."""
        a = b["scale"] / self.scale
        return (a, (self.cx - b["cx"] - cw / 2 / self.scale) * b["scale"] + cw / 2 - b["left"],
                a, (self.cy - b["cy"] - ch / 2 / self.scale) * b["scale"] + ch / 2 - b["top"])

    def _glide_frame(self):
        """One picture of the glide: the zoom taken a step closer to where the clicks asked for (exponentially, ZOOM_GLIDE), the
        picture on screen scaled to it (see _draw_glide) and painted at once; then the next, until it is there. The view is drawn
        properly ZOOM_SETTLE after that, unless another click comes first."""
        self.glide_job = None
        g = self.glide
        if g is None:
            return
        if g["img"] is not self.img or not self._can_glide():
            self._stop_glide()
            return
        start = time.perf_counter()
        dt, g["t"] = min(start - g["t"], 0.1), start      # (at most 0.1 s: after a pause, e.g. the window busy, no jump)
        target = g["target"]
        scale = target * (self.scale / target) ** float(np.exp(-dt / ZOOM_GLIDE))
        done = abs(np.log(scale / target)) < ZOOM_LAND
        self._moving()
        moved = self._set_zoom(target if done else scale, g["x"], g["y"])
        times = self._draw_glide() if moved else {}
        drawn = time.perf_counter()
        self.root.update_idletasks()                      # (on screen now: Tk paints when idle, and the next frame's timer comes first)
        g["frames"] += 1
        if TRACE_PATH:
            last, self.last_frame_at = getattr(self, "last_frame_at", None), time.perf_counter()
            trace(f"  glide frame {g['frames']}: zoom {self.scale:.3f} -> {target:.3f}, ms: "
                  + ", ".join(f"{k} {v:.0f}" for k, v in times.items())
                  + f", paint {(self.last_frame_at - drawn) * 1000:.0f} (frame {(self.last_frame_at - start) * 1000:.0f}"
                  + (f", {(start - last) * 1000:.0f} since the last" if last and start - last < 1 else "") + ")")
        if done or not moved:
            if TRACE_PATH:
                trace(f"  glide done: {g['frames']} frames in {(time.perf_counter() - g['start']) * 1000:.0f} ms")
            self.glide = None
            self.schedule_redraw(int(ZOOM_SETTLE * 1000))
        else:
            self.glide_job = self.root.after(1, self._glide_frame)

    def _draw_glide(self):
        """The view now, made from the last picture drawn properly (base_view: scaled and moved to this zoom; never from another
        glide picture, which would blur more at every frame), over the whole section at about the fit view's size where that picture
        doesn't reach (zooming out: see _backdrop); one canvas-sized picture per canvas, put into the PhotoImage kept for it. Returns
        the time of each part (ms), for tracing."""
        b = self.base_view
        cw, ch = self.canvas_size()
        e = self.img.entry
        t0 = time.perf_counter()
        times = {}
        if not hasattr(self, "canvas_rgb"):
            self.canvas_rgb = tuple(v // 256 for v in self.root.winfo_rgb(self.canvas.cget("background")))
        if "view" in (self.glide or {}):            # (on the way to another place: see travel_to)
            frames = self._travel_pictures(cw, ch)
            return self._put_glide(frames, times, self._lap(times, "way", t0))
        # Each picture placed as (ax, bx, ay, by): its pixel (u, v) = (ax * X + bx, ay * Y + by) at screen point (X, Y) of the view
        # now (unflipped).
        base_map = self._base_map(b, cw, ch)
        W, H = b["ims"][0].size
        base_rect = self._glide_rect(base_map, W, H, cw, ch)
        image_rect = (max(0, round(-self.cx * self.scale + cw / 2)), max(0, round(-self.cy * self.scale + ch / 2)),
                      min(cw, round((e.width - self.cx) * self.scale + cw / 2)), min(ch, round((e.height - self.cy) * self.scale + ch / 2)))
        bd = None
        if base_rect is None or (base_rect[0] > image_rect[0] or base_rect[1] > image_rect[1] or base_rect[2] < image_rect[2]
                                 or base_rect[3] < image_rect[3]):
            bd = self._backdrop()               # (the picture on screen doesn't cover the image in view: zooming out)
        sharp = []
        if bd is not None:
            for kept in self._sharp_kept(mixed_only=True):
                if kept.get("pil_sig") != kept["sig"]:          # (made into pictures once, not at every frame)
                    kept["pil"], kept["pil_sig"] = [[Image.fromarray(rgb)] for rgb in kept["rgb"]], kept["sig"]   # (and halved copies)
                sharp.append(kept)
            t0 = self._lap(times, "find kept", t0)
        frames = []
        for k, im in enumerate(b["ims"]):
            frame = Image.new("RGB", (cw, ch), self.canvas_rgb)
            if bd is not None and k < len(bd["ims"]):
                fx, fy = bd["f"]
                bmap = (1 / (self.scale * fx), self.cx / fx - cw / 2 / (self.scale * fx),
                        1 / (self.scale * fy), self.cy / fy - ch / 2 / (self.scale * fy))
                self._glide_paste(frame, bd["ims"][k], bmap, cw, ch)
                t0 = self._lap(times, "backdrop", t0)
            if bd is not None:
                for kept in sharp:              # (zooming out: the sharp views kept, e.g. from the way in, over the backdrop)
                    if k < len(kept["pil"]):
                        st = kept["key"][6]
                        x0, y0 = self._origin(kept["key"])
                        # (from a copy halved n times, no larger than needed: shrinking the full one at every frame took ~30 ms)
                        n = min(6, max(0, int(np.log2(1 / max(self.scale * st, 1e-9)))))
                        levels = kept["pil"][k]
                        while len(levels) <= n:
                            levels.append(levels[-1].reduce(2))
                        f = st * 2 ** n
                        kmap = (1 / (self.scale * f), (self.cx - cw / 2 / self.scale) / f - x0 / f,
                                1 / (self.scale * f), (self.cy - ch / 2 / self.scale) / f - y0 / f)
                        rect = self._glide_rect(kmap, levels[n].width, levels[n].height, cw, ch)
                        for strip in self._outside(rect, base_rect):        # (only where the picture on screen won't cover it)
                            self._glide_paste(frame, levels[n], kmap, cw, ch, strip)
                t0 = self._lap(times, "kept", t0)
            self._glide_paste(frame, im, base_map, cw, ch, base_rect)
            t0 = self._lap(times, "scale", t0)
            if self._flipped() or self._quarter():
                frame = self._orient_picture(frame)
                t0 = self._lap(times, "flip", t0)
            frames.append(frame)
        return self._put_glide(frames, times, t0)

    def _put_glide(self, frames, times, t0):
        """(For _draw_glide) its pictures, put on the canvases."""
        frames = self.analysis.call("paint", frames, 0, 0, False) or frames
        t0 = self._lap(times, "cells", t0)
        photos = self.glide_photos
        for k, frame in enumerate(frames):
            if k < len(photos) and (photos[k].width(), photos[k].height()) == frame.size:
                photos[k].paste(frame)
            elif k < len(photos):
                photos[k] = ImageTk.PhotoImage(frame, master=self.root)
            else:
                photos.append(ImageTk.PhotoImage(frame, master=self.root))
        t0 = self._lap(times, "photo", t0)

        def draw():
            c = self.canvas
            c.delete("all")
            c.create_image(0, 0, anchor=tk.NW, image=photos[self.drawing_panel])
            self._draw_panel_label()
            self._draw_annotations()
            self._draw_scale_bar()
            self._draw_load_note()
            self._draw_hires_note_here()
        self._each_canvas(draw)
        self._lap(times, "canvas", t0)
        return times

    @staticmethod
    def _lap(times, part, since):
        """(For _draw_glide's tracing) the time since `since` added to times[part], in ms; returns now."""
        now = time.perf_counter()
        times[part] = times.get(part, 0.0) + (now - since) * 1000
        return now

    @staticmethod
    def _outside(rect, hole):
        """The parts of rect (X0, Y0, X1, Y1) outside `hole` (or all of it, if hole is None): up to 4 strips (top, bottom, left,
        right); none if rect is None."""
        if rect is None:
            return []
        if hole is None:
            return [rect]
        X0, Y0, X1, Y1 = rect
        h0, k0, h1, k1 = max(hole[0], X0), max(hole[1], Y0), min(hole[2], X1), min(hole[3], Y1)
        if h1 <= h0 or k1 <= k0:
            return [rect]
        strips = [(X0, Y0, X1, k0), (X0, k1, X1, Y1), (X0, k0, h0, k1), (h1, k0, X1, k1)]
        return [r for r in strips if r[2] > r[0] and r[3] > r[1]]

    @staticmethod
    def _glide_rect(m, W, H, cw, ch):
        """Where a W x H picture placed by m = (ax, bx, ay, by) (see _draw_glide) falls on a cw x ch canvas, in whole pixels:
        (X0, Y0, X1, Y1), or None if not at all."""
        ax, bx, ay, by = m
        X0, X1 = max(0, round(-bx / ax)), min(cw, round((W - bx) / ax))
        Y0, Y1 = max(0, round(-by / ay)), min(ch, round((H - by) / ay))
        return (X0, Y0, X1, Y1) if X1 > X0 and Y1 > Y0 else None

    @classmethod
    def _glide_paste(cls, frame, im, m, cw, ch, rect=None):
        """Picture `im`, placed by m (see _draw_glide), scaled into the part of `frame` it covers (bilinear)."""
        rect = rect or cls._glide_rect(m, im.width, im.height, cw, ch)
        if rect is None:
            return
        ax, bx, ay, by = m
        X0, Y0, X1, Y1 = rect
        box = (min(max(ax * X0 + bx, 0), im.width), min(max(ay * Y0 + by, 0), im.height),
               min(max(ax * X1 + bx, 0), im.width), min(max(ay * Y1 + by, 0), im.height))
        if box[2] - box[0] <= 0 or box[3] - box[1] <= 0:
            return
        frame.paste(im.resize((X1 - X0, Y1 - Y0), Image.BILINEAR, box=box), (X0, Y0))

    def _backdrop(self):
        """The whole section (this layer), mixed as shown, at about the fit view's size: what a glide shows where the picture on screen
        doesn't reach, zooming out. Made in the background when not here yet or out of date (the sliders, the panels), not while the
        image is loading: {"key", "ims" (a PIL image per canvas), "f" (image pixels per its pixel, across and down)}. The one here is
        given if it is of this image and layer, even out of date (its colors are put right by the drawing at the end), else None."""
        img = self.img
        if img is None:
            return None
        key = (id(img), self.z, img.ov_step, self._mix_sig(), self.canvas_size())
        bd = self.backdrop
        if (bd is None or bd["key"] != key) and not self.backdrop_busy and not self.loading:
            self._make_backdrop(key)
        return bd if bd is not None and bd["key"][:3] == key[:3] else None

    def _make_backdrop(self, key):
        """See _backdrop: made from the previews in memory (nothing is read), in a thread."""
        img, z, e = self.img, self.z, self.img.entry
        luts = make_luts(e.channels, self.ch_settings)
        ovs = [img.overviews.get((z, c)) if luts[c] is not None else None for c in range(len(luts))]
        if not any(o is not None for o in ovs) or any(lut is not None and o is None for lut, o in zip(luts, ovs)):
            return
        s, panels, (cw, ch) = img.ov_step, list(self.panel_channels), key[4]
        fit = min(cw / e.width, ch / e.height)
        self.backdrop_busy = True

        def work():
            started = time.perf_counter()
            try:
                rows, cols = next(o.shape for o in ovs if o is not None)
                bw, bh = min(cols, max(1, round(e.width * fit))), min(rows, max(1, round(e.height * fit)))
                arrays = [o if o is None or (bw, bh) == (cols, rows) else
                          np.asarray(Image.fromarray(np.ascontiguousarray(o)).resize((bw, bh), Image.BOX)) for o in ovs]
                self.backdrop = {"key": key, "ims": [Image.fromarray(rgb) for rgb in mix_panels(arrays, luts, panels)],
                                 "f": (s * cols / bw, s * rows / bh)}
                if TRACE_PATH:
                    trace(f"  glide backdrop made: {bw}x{bh}, {(time.perf_counter() - started) * 1000:.0f} ms")
            except Exception as ex:
                if TRACE_PATH:
                    trace(f"  glide backdrop failed: {ex!r}")
            finally:
                self.backdrop_busy = False

        threading.Thread(target=work, daemon=True).start()

    def on_press(self, event):
        self.canvas.focus_set()
        self._hide_roi_tip()
        self.tool_press = bool(self.analysis.call("press", event))
        if self.tool_press or self.ann_press(event):
            return
        self.pan_start(event)

    def on_drag(self, event):
        if self.tool_press:
            self.analysis.call("drag", event)
        elif self.ann_drag:
            self.ann_motion(event)
        else:
            self.pan_move(event)

    def on_release(self, event):
        if self.tool_press:
            self.tool_press = False
            self.analysis.call("release", event)
        elif self.ann_drag:
            self.ann_release(event)
        else:
            if self.drag and abs(event.x - self.drag[0]) < 4 and abs(event.y - self.drag[1]) < 4 and self._selection():
                self.selected = None             # (a click, not a drag, beside the annotations: none selected)
                self._draw_annotations()
            self.pan_end(event)

    def _hover_handles(self, sx, sy):
        """The mouse at (sx, sy), or off the image (None): the hand pointer over a handle, the move pointer over an outline, and the
        handles of the shape or line under the mouse shown (hollow) when it isn't the selected one."""
        on = (sx is not None and self.img is not None and bool(self.img.entry.ann_um) and self.show_annotations.get()
              and self.analysis.call("cursor") is None)          # (its tool has the mouse)
        grab = self._handle_at(sx, sy) if on else None
        hover = grab[1] if grab else self._hover_target(sx, sy) if on else None
        if hover is self.selected:
            hover = None
        over = None if grab is None else "move" if grab[0] == "move" else "handle"
        self.point_at_roi((grab[1] if grab else self._hit(sx, sy)) if on else None)
        if not on:
            self._hide_roi_tip()
        if over != getattr(self, "over_handle", None):
            self.over_handle = over
            self._update_cursor()
        if hover is not getattr(self, "hover_ann", None):
            self.hover_ann = hover
            self._each_canvas(self._draw_hover_handles)

    def pan_start(self, event):
        if self.glide is not None:
            self._stop_glide()
        if self.img is not None:
            self.drag = (event.x, event.y, self.cx, self.cy)

    def pan_move(self, event):
        if not self.drag or not self.img:
            return
        x0, y0, cx0, cy0 = self.drag
        self._moving()
        (ax, ay), (bx, by) = self._from_screen(x0, y0), self._from_screen(event.x, event.y)     # (the drag in the view's frame)
        self.cx = cx0 - (bx - ax) / self.scale
        self.cy = cy0 - (by - ay) / self.scale
        self.clamp_view()
        self.redraw(preview_only=True)

    def pan_end(self, event):
        if self.drag:
            self.drag = None
            self.schedule_redraw(0)

    def _drag_over(self, event):
        """The mouse moved or its wheel turned with no button down: a drag still on has ended without our being told (the button let go over
        a dialog that opened meanwhile). Left on, no sharp view would be drawn again: those read during a drag are not (see _poll_results)."""
        if self.drag and not int(getattr(event, "state", 0) or 0) & 0x700:         # (Button1 to Button3)
            self.pan_end(event)

    def on_motion(self, event):
        self._drag_over(event)
        if not self.img:
            return
        self._hover_handles(event.x, event.y)
        self._show_roi_tip(event.x_root, event.y_root)
        self.analysis.call("hover", event)
        e = self.img.entry
        ix, iy = self.screen_to_image(event.x, event.y)
        if not (0 <= ix < e.width and 0 <= iy < e.height):
            self.cursor_label.config(text="")
            self._show_cursor_values([])
            self.cursor_all = ([], [])
            return
        x, y = int(ix), int(iy)
        parts = [f"x {x}, y {y} px"]
        if e.pixel_um:
            parts.append(f"({x * e.pixel_um:,.1f}, {y * e.pixel_um:,.1f} µm)")
        vals = []
        for c, ch in enumerate(e.channels):
            v = self._value_at(c, x, y)
            if v is not None:
                vals.append((c, f"{ch.name}: {'' if v[1] else '≈'}{v[0]}"))
        self.cursor_all = (parts, vals)         # (every channel's: shown again, less those switched off, when one is switched)
        self._show_cursor_readout()

    def _show_cursor_readout(self):
        """The pointer's position and the values under it (see on_motion), only of the channels switched on."""
        parts, vals = getattr(self, "cursor_all", ([], []))
        vals = [(c, text) for c, text in vals if c < len(self.ch_settings) and self.ch_settings[c]["on"]]
        if any("≈" in text for _, text in vals):
            parts = parts + ["(≈: from the zoomed-out picture; zoom in for exact values)"]
        self.cursor_label.config(text="   ".join(parts))
        self._show_cursor_values(vals)

    def _value_at(self, c, x, y):
        """Channel c's value at image pixel (x, y) of the plane shown, from pixels already in memory (hovering must not open files):
        (value, exact), or None. Exact from a whole plane, or from sharp pixels read at full resolution (the view on screen, one being
        read, or one kept from before); otherwise the nearest pixel of a coarser copy (a zoomed-out sharp view, or the overview, which
        may come from LAS X's 8-bit pyramid), only near the pixel's value."""
        img = self.img
        p = img.planes.get((self.z, c))
        if p is not None and not self.loading and y < p.shape[0] and x < p.shape[1]:
            return int(p[y, x]), True
        best = None
        partial = getattr(self, "detail_partial", None)
        regions = [r for r in reversed(self.regions) if r["entry"] is img.entry]      # (kept regions: of this image, newest first)
        for k, cache in enumerate([self.detail_cache, partial] + regions):
            if cache is None or (k < 2 and cache["key"][0] != id(img)):           # (the view on screen, or being read: of this image?)
                continue
            _, cz, i0, j0, i1, j1, st, _ = cache["key"]
            a = cache["arrays"][c] if c < len(cache["arrays"]) else None
            if cz != self.z or a is None:
                continue
            row, col = y // st - j0, x // st - i0
            rows = cache["rows"] if cache is partial else a.shape[0]
            if 0 <= row < min(rows, a.shape[0]) and 0 <= col < a.shape[1] and (best is None or st < best[1]):
                best = (int(a[row, col]), st)
                if st == 1:
                    break
        if best is not None:
            return best[0], best[1] == 1
        ov = img.overviews.get((self.z, c))
        if ov is not None:
            s = img.ov_step
            row, col = min(y // s, ov.shape[0] - 1), min(x // s, ov.shape[1] - 1)
            return int(ov[row, col]), False
        return None

    def _show_cursor_values(self, vals):
        """After the pointer's position: each channel's value under it, "DAPI: 1234", in the channel's color (made lighter or darker
        when it would hardly show on the theme's background: see readable_color)."""
        labels = self.cursor_values
        while len(labels) < len(vals):
            lb = tk.Label(self.cursor_row, text="", anchor=tk.W, padx=6, bd=0, font=tkfont.nametofont("TkDefaultFont"))
            lb.keep_colors = True
            labels.append(lb)
        bg = self.root.winfo_rgb(PAL["bg"])
        bg = tuple(v / 65535 for v in bg)
        for k, lb in enumerate(labels):
            if k < len(vals):
                c, text = vals[k]
                lb.configure(text=text, fg=readable_color(self.img.entry.channels[c].color, bg), bg=PAL["bg"])
                if not lb.winfo_manager():
                    lb.pack(side=tk.LEFT)
            elif lb.winfo_manager():
                lb.pack_forget()

    # --- drawing

    def schedule_redraw(self, delay=30):
        if self.redraw_job:
            self.root.after_cancel(self.redraw_job)
        self.redraw_job = self.root.after(delay, self._redraw_job)

    def _redraw_job(self):
        self.redraw_job = None
        self.redraw()

    def _geom(self, x0, y0, st, cols, rows):
        """Where an array of cols x rows pixels, each st image pixels across, its top-left edge at image point (x0, y0) (fractions too:
        see _origin), falls on the canvas, exactly: (left, top, w, h, box), the whole canvas pixels it covers (on the canvas only) and
        the part of the array (box: x0, y0, x1, y1 in its pixels, fractions too) that is scaled onto them; None if none of it is on
        the canvas. Every drawing is placed this way, as the zoom's glide places its frames: rounding each one's position and size to
        whole pixels moved the picture by up to a pixel as a zoom settled (the preview, then the sharp view, rounded differently)."""
        cw, ch = self.canvas_size()
        k = st * self.scale                                     # (canvas pixels per array pixel)
        X0, Y0 = (x0 - self.cx) * self.scale + cw / 2, (y0 - self.cy) * self.scale + ch / 2
        X1, Y1 = X0 + cols * k, Y0 + rows * k
        left, top = max(0, int(np.ceil(X0 - 1e-6))), max(0, int(np.ceil(Y0 - 1e-6)))
        right, bottom = min(cw, int(np.floor(X1 + 1e-6))), min(ch, int(np.floor(Y1 + 1e-6)))
        if right <= left or bottom <= top:
            return None
        box = (min(max((left - X0) / k, 0.0), cols), min(max((top - Y0) / k, 0.0), rows),
               min(max((right - X0) / k, 0.0), cols), min(max((bottom - Y0) / k, 0.0), rows))
        if box[2] <= box[0] or box[3] <= box[1]:
            return None
        return left, top, right - left, bottom - top, box

    def _scaled(self, rgb, geom, smooth):
        """The part geom's box names of an RGB array, scaled to geom's size: shrunk smoothly (bilinear), or enlarged as chosen in
        Settings; just cut out when that is all it takes (at 100%, on whole pixels)."""
        _, _, w, h, (a0, b0, a1, b1) = geom
        if all(abs(v - round(v)) < 1e-6 for v in (a0, b0, a1, b1)) and (round(a1 - a0), round(b1 - b0)) == (w, h):
            return Image.fromarray(np.ascontiguousarray(rgb[round(b0):round(b1), round(a0):round(a1)]))
        if smooth:
            return Image.fromarray(rgb).resize((w, h), Image.BILINEAR, box=(a0, b0, a1, b1))
        return enlarge(rgb, w, h, self._draw_method(), (a0, b0, a1, b1))

    def _origin(self, key):
        """The image point of the top-left edge of a sharp view's (or kept region's) array, `key` its key. A pixel read as every
        st-th pixel of the full-resolution files is the one at the top-left corner of the st x st block it stands for: its middle is
        half a pixel in, not half a block, so the array lies (st - 1) / 2 image pixels up and left of the blocks. A pyramid level's
        pixel (read at the level's own step) is the whole block's (see _note_level)."""
        _, _, i0, j0, _, _, st, _ = key
        whole = st if self.img is not None and key[0] == id(self.img) and self.img.entry.whole_blocks else 1     # (a .vsi's pixels: the whole
        off = (self.key_level.get((key[0],) + tuple(key[2:]), whole) - st) / 2                         # block's, see vsi_reader)
        return i0 * st + off, j0 * st + off

    def _note_level(self, key, level_step):
        """A sharp view's key, read from a pyramid level whose pixels are each level_step image pixels (see _origin); the same view of
        other layers (read ahead: see _start_prefetch) shares it."""
        self.key_level[(key[0],) + tuple(key[2:])] = level_step
        while len(self.key_level) > 1000:
            del self.key_level[next(iter(self.key_level))]

    def _key_geom(self, key, arrays):
        """_geom for a sharp view's arrays (of `key`)."""
        a = next((a for a in arrays if a is not None), None)
        if a is None:
            return None
        x0, y0 = self._origin(key)
        return self._geom(x0, y0, key[6], a.shape[1], a.shape[0])

    def _ov_offset(self):
        """(See _origin) for the previews: none if they come from the pyramid; else, read as every ov_step-th pixel, (1 - ov_step) / 2."""
        img = self.img
        return 0.0 if img.pyramid is not None or img.entry.whole_blocks else (1 - img.ov_step) / 2      # (a .vsi's: the whole block's too)

    def _view_rect(self, step):
        """The visible part of the image, in units of `step` image pixels (i0, j0, i1, j1: columns/rows of a [::step, ::step] array),
        and where it goes on the canvas (left, top, width, height)."""
        e = self.img.entry
        cw, ch = self.canvas_size()
        ix0, iy0, ix1, iy1 = self._view_corners()
        i0, j0 = max(0, int(ix0 // step)), max(0, int(iy0 // step))
        i1, j1 = min(-(-e.width // step), int(-(-ix1 // step))), min(-(-e.height // step), int(-(-iy1 // step)))
        left = round((i0 * step - self.cx) * self.scale + cw / 2)
        top = round((j0 * step - self.cy) * self.scale + ch / 2)
        w = max(1, round((i1 - i0) * step * self.scale))
        h = max(1, round((j1 - j0) * step * self.scale))
        return (i0, j0, i1, j1), (left, top, w, h)

    def _detail_rect(self, step, level=None):
        """_view_rect at `step`; read from a pyramid level (at its own step), within it: a level drops the last partial block at the
        right and bottom edges."""
        (i0, j0, i1, j1), (left, top, w, h) = self._view_rect(step)
        if level is not None and (i1 > level.width or j1 > level.height):
            i1, j1 = min(i1, level.width), min(j1, level.height)
            w, h = max(1, round((i1 - i0) * step * self.scale)), max(1, round((j1 - j0) * step * self.scale))
        return (i0, j0, i1, j1), (left, top, w, h)

    def _hist_bins(self, array, max_value, from_pyramid=False):
        """(counts, shape) of `array`'s pixel values, not 0, in HIST_BINS bins over 0..max_value (kept for as long as the array is: a plane gone
        back to is not counted again). `counts` are what the bins hold; `shape` is what to draw, None to draw the counts. A pyramid level has only
        256 values (LAS X's 8-bit copy, taken back to the image's range through its gamma, see pyramid_to_original), so its counts stand in
        thin teeth with gaps between them that widen with the brightness; then (see _smooth_levels) the counts are spread over the values each
        level stands for, and the shape is a line through the levels' own counts."""
        hit = self.hist_cache.get(id(array))
        if hit is not None and hit[0]() is array:
            self.hist_cache.move_to_end(id(array))
            return hit[1], hit[2]
        stride = max(1, int(np.ceil(np.sqrt(array.size / HIST_SAMPLE))))
        v = array[::stride, ::stride].ravel()
        v = v[v > 0]
        nb = min(HIST_BINS, max_value + 1)
        bins, shape = np.bincount((v.astype(np.int64) * nb) // (max_value + 1), minlength=nb)[:nb], None
        if from_pyramid and len(v):
            per_value = np.bincount(v.astype(np.int64), minlength=max_value + 1)[:max_value + 1]
            levels = np.flatnonzero(per_value)
            if 3 <= len(levels) <= 256:
                bins, shape = self._smooth_levels(levels, per_value[levels], max_value, nb)
        self.hist_cache[id(array)] = (weakref.ref(array), bins, shape)
        while len(self.hist_cache) > 256:
            self.hist_cache.popitem(last=False)
        return bins, shape

    @staticmethod
    def _smooth_levels(values, counts, max_value, nb):
        """For an image of only a few values (a pyramid level's 256): (bins, shape) over `nb` bins on 0..max_value+1. bins: each value's count
        spread evenly over the stretch of values it stands for (half way to its neighbours), so a count taken over a range of values is
        about right. shape: the values' own counts joined by straight lines (down to 0 one step past the first and the last), as the
        mass of each bin: drawn with the same scale across, not divided by how many values a level stands for, so that the tail, where
        the levels are far apart, stays as high as the counts say."""
        bw = (max_value + 1) / nb
        gaps = np.diff(values).astype(float)
        bounds = np.concatenate(([values[0] - gaps[0] / 2], (values[:-1] + values[1:]) / 2, [values[-1] + gaps[-1] / 2]))
        cum = np.concatenate(([0.0], np.cumsum(counts)))
        bins = np.diff(np.interp(np.arange(nb + 1) * bw, bounds, cum, left=0.0, right=cum[-1]))
        xs = np.concatenate(([values[0] - gaps[0]], values, [values[-1] + gaps[-1]]))
        ys = np.concatenate(([0.0], counts, [0.0]))
        shape = np.interp((np.arange(nb) + 0.5) * bw, xs, ys, left=0.0, right=0.0) * bw
        return bins, shape

    def _hist_refresh(self):
        """The histogram below the sliders: of the shown plane's overview, whole, for each channel switched on. Cheap when nothing it
        shows has changed (every redraw asks)."""
        img = self.img
        chans = []
        if img is not None and len(self.ch_settings) == len(img.entry.channels):
            for i, (ch, st) in enumerate(zip(img.entry.channels, self.ch_settings)):
                if st["on"]:
                    chans.append((i, ch, st, img.overviews.get((self.z, i))))
        key = (id(img), self.z, PAL["bg"], PAL["muted"],
               tuple((i, id(a), st["lo"], st["hi"], tuple(ch.color)) for i, ch, st, a in chans))
        if key == self.hist_key:
            return
        self.hist_key = key
        shown = []
        for i, ch, st, a in chans:
            bins, shape = (None, None) if a is None else self._hist_bins(a, ch.max_value, from_pyramid=img.pyramid is not None)
            shown.append({"index": i, "name": ch.name, "scale": 1 if a is None else max(1, int(np.ceil(np.sqrt(a.size / HIST_SAMPLE)))) ** 2,
                          "bins": bins, "draw_bins": shape, "width": (ch.max_value + 1) / min(HIST_BINS, ch.max_value + 1),
                          "color": ch.color, "black": st["lo"], "white": st["hi"], "max": ch.max_value})
        (self.hist_float or self.hist).show(shown)

    def _hist_dragged(self, i, lo, hi, first):
        """A black or white bar of the histogram was dragged: as the channel's slider would (a drag is one step of Undo)."""
        if self.img and i < len(self.ch_settings):
            self._contrast_change([(i, lo, hi)], new_step=first)
            self.contrast_step = None
            self._hist_refresh()          # (at once, not with the image's redraw: the bar follows the mouse)

    def toggle_hist_window(self):
        """The histogram in a window of its own (it can be made larger, for finer black/white levels), or back below the sliders.
        Remembered, with the window's size and place."""
        if self.hist_window is None:
            win = self.hist_window = tk.Toplevel(self.root)
            win.title("Histogram")
            win.transient(self.root)            # (kept above the viewer)
            win.configure(background=PAL["bg"])
            win.geometry(on_screen_geometry(self.root, self.settings.get("histogram_geometry") or
                                            f"520x260+{self.root.winfo_rootx() + 200}+{self.root.winfo_rooty() + 200}"))
            self.hist_float = HistogramView(win, command=self._hist_dragged, popout=self.toggle_hist_window, corner="⇲", help=HIST_TIP)
            self.hist_float.pack(fill=tk.BOTH, expand=True, padx=6, pady=6)
            win.protocol("WM_DELETE_WINDOW", self.toggle_hist_window)
            win.bind("<Escape>", lambda e: self.toggle_hist_window())
            self.hist.pack_forget()
        else:
            self.settings["histogram_geometry"] = self.hist_window.geometry()
            self.hist_window.destroy()
            self.hist_window = self.hist_float = None
            self.hist.pack(fill=tk.X, pady=(4, 0), after=self.contrast_buttons)
        self.settings["histogram_window"] = self.hist_window is not None
        self._save_settings()
        self.hist_key = None
        self._hist_refresh()

    def redraw(self, preview_only=False):
        """Draw at once from the overview; if the view needs more detail than the overview has, read it from the files in the background."""
        if not self.img:
            self._hist_refresh()
            return
        self._hist_refresh()
        if self.glide is not None and "view" in self.glide:
            return                              # (on its way to another place, see travel_to: drawn when there)
        n = len(self.img.entry.channels)
        luts = make_luts(self.img.entry.channels, self.ch_settings)
        s = self.img.ov_step
        ovs = [self.img.overviews.get((self.z, c)) if luts[c] is not None else None for c in range(n)]
        if all(lut is None for lut in luts):        # every channel switched off
            self._each_canvas(lambda: self.canvas.delete("all"))
            self._draw_annotations()
            self._draw_scale_bar()
            self._draw_load_note()
            return
        step = max(1, int(1 / self.scale))
        if self.img.entry.vsi:                  # (a power of 2: read from the .vsi's pyramid in place, see vsi_reader's note)
            step = vsi_reader.pow2_below(step)
        need = [c for c in range(n) if luts[c] is not None]           # (the channels to read for a sharp view, if one is needed)
        plan = self._read_plan(s, step, need) if not preview_only and not self.loading and step < s else True
        detail, level = plan is not True, None
        if TRACE_PATH:
            c = self.detail_cache
            trace(f"redraw {'preview-only' if preview_only else 'full'}: layer {self.z + 1}, zoom {self.scale:.3f}, needs step {step}, previews at step {s} "
                  f"(shown: {self.img.ov_step}), loading={self.loading}, plan="
                  f"{'none' if plan is True else (plan[0], 'pyramid level' if plan[1] is not None else 'full-resolution files')}, "
                  f"kept view: {'none' if c is None else ('layer %d, step %d' % (c['key'][1] + 1, c['key'][6]))}, regions: {len(self.regions)}")
        if detail:
            step, level = plan                    # (level: read from the pyramid's sharper copy, see _read_plan)
            self.sharp_level = level
            self._set_download_wait(False)        # (set again below if this view waits on its download: _full_res_allowed)
            # The sharp view's pixels for this very view are still here (only the contrast, or a channel, changed): recolor them
            # at once instead of drawing the blurrier overview first and reading the files again (that blinked).
            (i0, j0, i1, j1), place = self._detail_rect(step, level)
            key = (id(self.img), self.z, i0, j0, i1, j1, step, place)
            t0 = time.perf_counter()
            self._use_region(step, need)          # (a full-resolution region kept from before, if one covers this view)
            fin = self._interim_level(level, step, need)
            if fin is not None:
                self._use_region(fin[1], need)    # (else the pyramid's finest level, read ahead for this layer: shown while it is decoded)
            self._tick("find kept", t0)
            cache = self.detail_cache
            if cache is not None and cache["key"] != key and self._kept_covers(step, need):
                # The new view lies within the sharp pixels already here, at the detail it needs (zooming in, or panning within
                # them): draw it from those; reading the files again would bring the same pixels.
                overlay = self._detail_overlay(luts)
                if TRACE_PATH:
                    trace("  drawn from the sharp pixels kept (no read)" if overlay is not None else "  kept pixels cover the view but gave no picture")
                if overlay is not None:
                    self._put(*overlay)
                    self.detail_pending = False
                    self._update_cursor()
                    return
            if cache is not None and cache["key"] == key:
                arrays = [a if luts[c] is not None else None for c, a in enumerate(cache["arrays"])]
                if TRACE_PATH:
                    trace("  the kept sharp view is exactly this view: drawn from it")
                geom = self._key_geom(key, arrays)
                if any(a is not None for a in arrays) and geom is not None:
                    self._show(self._mix(arrays, luts), geom, smooth=self.scale * step < 1)
                need = [c for c in need if cache["arrays"][c] is None]
                if not need:
                    self.detail_pending = False
                    self._update_cursor()
                    self._start_prefetch()
                    return
                ovs = [None] * n                  # (skip the overview: the sharp view stays while the missing channel is read)
        if any(o is not None for o in ovs):
            (i0, j0, i1, j1), place = self._view_rect(s)
            crop = [o[j0:j1, i0:i1] if o is not None else None for o in ovs] if i1 > i0 and j1 > j0 else []
            shape = next((a.shape for a in crop if a is not None), None)
            off = self._ov_offset()
            geom = self._geom(i0 * s + off, j0 * s + off, s, shape[1], shape[0]) if shape is not None and min(shape) > 0 else None
            if geom is not None:
                rows, cols = shape
                left, top, w, h, box = geom
                t0 = time.perf_counter()
                if cols > w and rows > h:
                    # Zoomed out: shrink each channel to the screen size first (averaging, Pillow handles 16-bit), so that the slow part,
                    # mixing the channels, works on only as many pixels as are shown. The shrunk channels are kept for this view, so a
                    # redraw for a slider, or for the next channel arriving, shrinks nothing again.
                    view = (id(self.img), self.z, i0, j0, i1, j1, left, top, w, h, tuple(round(v, 4) for v in box))
                    for c, a in enumerate(crop):
                        if a is not None:
                            key = view + (c,)
                            if key not in self.shrunk:
                                self.shrunk[key] = np.asarray(Image.fromarray(np.ascontiguousarray(a)).resize((w, h), Image.BOX, box=box))
                            crop[c] = self.shrunk[key]
                    for key in [k for k in self.shrunk if k[:-1] != view]:
                        del self.shrunk[key]
                    geom = (left, top, w, h, (0.0, 0.0, float(w), float(h)))       # (shrunk to the picture already)
                t0 = self._tick("shrink", t0)
                rgbs = self._mix(crop, luts)
                t0 = self._tick("mix", t0)
                # (the sharp pixels in memory for this view, the last sharp view's and those kept from before, e.g. read on the
                # way in: zooming out, they are drawn at once, where the preview alone would be blurrier)
                sharp = [self._detail_overlay(luts, k) for k in self._sharp_kept()]     # (times itself: "sharp mix", "sharp scale")
                t0 = time.perf_counter()
                overlay = sharp + [self._partial_overlay(luts)]
                self._tick("bands", t0)
                self._show(rgbs, geom, smooth=self.scale * s < 1, overlay=overlay)
        if not detail:
            if not preview_only:
                self.detail_pending = False
                self._set_download_wait(False)    # (zoomed out: the pyramid is as sharp as the screen)
                self._update_cursor()
            return
        if level is None and (self._full_res_gone(need) or not self._full_res_allowed()):
            # The full resolution isn't here (missing; or online-only: being downloaded, or not wanted): the pyramid's sharpest copy
            # stands in, if it is sharper than the preview and not in already. The sharp view follows when a download is in (see
            # _downloaded).
            fin = self.img.usable_at_most(max(self.img.entry.width, self.img.entry.height) / 2 - 2)     # (its sharpest that can be read)
            if fin is None or not step < fin[1] < s or self._covered_at(fin[1], need):
                return
            level, step = fin
            self.sharp_level = level
        self.generation += 1
        self.read_sig = self._prefetch_sig()          # (the view this read is for: see "detail" in _poll_results)
        self.detail_pending = True           # (an hourglass until the sharper view is in)
        self.hires_progress = None
        self.hires_label = ("Loading full resolution..." if step == 1 else "Loading a sharper image...") if level is None             else "Loading a sharper view..."
        if level is None:
            where = f"{self._layer_words()}; " if self.img.entry.nz > 1 else ""
            self.status.config(text=f"{where}reading this view at {_resolution_text(step)} ...")
        self._update_cursor()
        gen, img, z = self.generation, self.img, self.z
        if TRACE_PATH:
            trace(f"  read started (generation {gen}): layer {z + 1}, step {step}, {'pyramid level' if level is not None else 'full-resolution files'}")
        (i0, j0, i1, j1), place = self._detail_rect(step, level)
        key = (id(img), z, i0, j0, i1, j1, step, place)
        if level is not None:
            self._note_level(key, round(img.entry.width / level.width))
        elif img.entry.whole_blocks:            # (each pixel the whole block's, as a pyramid level's: see vsi_reader)
            self._note_level(key, step)
        smooth = self.scale * step < 1

        self._stash_partial()
        sources = self._sharp_sources(z, step, i0, i1)
        interim = self._interim_view(level, step, need)

        def work():
            """In bands of rows, top to bottom, all channels of a band together; each band is sent on as it is in ("detail_band": drawn
            over the blurrier picture, see _partial_overlay), the whole view at the end ("detail"). A plain TIFF is read row by row,
            several rows at once (see _RowReader), and only where no sharp pixels kept from before (`sources`) have its row already
            (see _fill_row); any other through its memory map."""
            readers, files = {}, {}
            tally, started = [0, 0], time.perf_counter()          # (bytes and reads from the files, for SPEED)
            try:
                rows, cols = j1 - j0, i1 - i0
                band = max(8, -(-rows // DETAIL_BANDS))
                for c in need:
                    if level is not None:
                        f = level.files.get((img.layers(z)[0], c))
                        readers[c] = img.level_reader(level, z, c, step)
                    else:
                        f = img.file_of(z, c)
                        readers[c] = img.row_reader(z, c)
                    files[c] = f
                arrays = [None] * n
                if level is None and all(readers[c] is None for c in need):
                    if interim is not None and gen == self.generation:
                        ilevel, istep, irect, iplace, ismooth = interim
                        quick = read_level_crop(img, ilevel, z, need, istep, irect)
                        if quick is not None and gen == self.generation:
                            self.results.put(("detail", gen, ((id(img), z) + tuple(irect) + (istep, iplace), quick, iplace, ismooth, True)))
                    # Planes that are decoded whole (compressed): every pixel of the view is in memory once they are, so the view is kept as
                    # fine as FINER_CROP_BYTES allows, not just as fine as this zoom shows: zooming in further finds it already here.
                    stale = lambda: gen != self.generation
                    planes = {c: img.plane(z, c, stale=stale) for c in need}
                    if not any(isinstance(pl, np.memmap) for pl in planes.values()):
                        itemsize = max(pl.dtype.itemsize for pl in planes.values())
                        f = next((d for d in range(1, step + 1) if step % d == 0
                                  and rows * cols * (step // d) ** 2 * itemsize <= FINER_CROP_BYTES), step)
                        if f < step:
                            k = step // f
                            ent = img.entry
                            fi0, fj0, fi1, fj1 = i0 * k, j0 * k, min(-(-ent.width // f), i1 * k), min(-(-ent.height // f), j1 * k)
                            for c in need:
                                arrays[c] = np.ascontiguousarray(planes[c][fj0 * f:fj1 * f:f, fi0 * f:fi1 * f:f])
                            self.results.put(("detail", gen, ((id(img), z, fi0, fj0, fi1, fj1, f, place), arrays, place, self.scale * f < 1)))
                            return
                for b0 in range(0, rows, band):
                    b1 = min(rows, b0 + band)
                    if gen != self.generation:
                        return
                    pending = {}
                    for c in need:
                        if readers[c] is not None:
                            if arrays[c] is None:
                                arrays[c] = np.empty((rows, cols), readers[c].out_dtype)
                            pending[c] = [(k, run, _READ_POOL.submit(readers[c].row, (j0 + k) * step, (i0 + run[0]) * step, run[1] - run[0], step))
                                          for k in range(b0, b1)
                                          for run in _fill_row(arrays[c][k], c, (j0 + k) * step, i0, step, sources)]
                            for _, (a, b), _ in pending[c]:
                                tally[0] += readers[c].cost(b - a, step)
                                tally[1] += 1
                        else:
                            part = np.ascontiguousarray(img.plane(z, c, stale=lambda: gen != self.generation)[(j0 + b0) * step:(j0 + b1) * step:step, i0 * step:i1 * step:step])
                            if arrays[c] is None:
                                arrays[c] = np.empty((rows, cols), part.dtype)
                            arrays[c][b0:b1] = part
                    for c, futures in pending.items():
                        for k, (a, b), f in futures:
                            arrays[c][k, a:b] = f.result()
                    if b1 < rows:
                        self.results.put(("detail_band", gen, (key, arrays, b1)))
                if tally[1]:
                    SPEED.observe(files[need[0]], tally[0], tally[1], READ_THREADS, time.perf_counter() - started)
                self.results.put(("detail", gen, (key, arrays, place, smooth)))
            except StaleRead:
                return                  # (the view has moved on: the read that is wanted now has its own thread)
            except Exception as e:
                self.results.put(("error", gen, f"Can't read {img.entry.name}: {e}"))
            finally:
                for r in readers.values():
                    if r is not None:
                        r.close()

        thread = threading.Thread(target=work, daemon=True)
        self.detail_thread = (gen, thread)          # (see _sharp_read_running)
        thread.start()

    def _sharp_read_running(self):
        """A sharper view of the view on show is still being read (its thread, started by redraw, hasn't finished)."""
        gen, thread = getattr(self, "detail_thread", None) or (None, None)
        return gen == self.generation and thread is not None and thread.is_alive()

    def _interim_level(self, level, step, need):
        """(level, its step) of the pyramid's finest level when a view at `step` from the full-resolution files (level None) would have
        to decode compressed planes whole (seconds), and that level is sharper than the preview, so that it can be shown meanwhile;
        else None. Not for online-only files: finding out whether they are compressed means reading their header, and OneDrive answers
        a read of any part of a file only once it has downloaded all of it (minutes, for a large one, with the window frozen)."""
        img, z = self.img, self.z
        if level is not None or any(is_online_only(f) for c in need for f in img.files_of(z, c)):
            return None
        if not any((z, c) not in img.planes and img.is_compressed(z, c) for c in need):
            return None
        if any(img.raw_layout(z, c) is not None for c in need):
            return None
        fin = img.usable_level(max(img.entry.width, img.entry.height) / 2 - 2)
        return fin if fin is not None and step < fin[1] < img.ov_step else None

    def _interim_view(self, level, step, need):
        """A quick look to show while a compressed plane is decoded whole: (level, its step, rect, place, smooth) for read_level_crop and
        _show; None if there is no need for one, or the pixels are here already (kept from before). Sets the status line text for when
        it is in."""
        fin = self._interim_level(level, step, need)
        if fin is None or self._covered_at(fin[1], need):
            return None
        rect, place = self._detail_rect(fin[1], fin[0])
        z, img = self.z, self.img
        self._note_level((id(img), z) + tuple(rect) + (fin[1], place), fin[1])      # (the quick look: the level at its own step)
        where = f"Layer {z + 1} of {img.entry.nz}; " if img.entry.nz > 1 else ""
        self.interim_status = (f"{where}reading this view at {_resolution_text(step)}; the {_resolution_text(fin[1])} "
                               f"pyramid copy is shown meanwhile ...")
        self.interim_level = fin[0]
        return fin[0], fin[1], rect, place, self.scale * fin[1] < 1

    def _moving(self):
        """The view is being zoomed or dragged: until it rests for MOVING_PAUSE, enlarged pixels are drawn the fast way (bilinear),
        then the view is drawn once more, the way chosen in Settings (Mitchell-Netravali takes 40-90 ms for a large view: too slow
        for every wheel click)."""
        self.moving_until = time.monotonic() + MOVING_PAUSE
        if self.rest_job is not None:
            self.root.after_cancel(self.rest_job)
        self.rest_job = self.root.after(int(MOVING_PAUSE * 1000) + 20, self._at_rest)

    def _held_back(self):
        """While the wheel is zooming (smooth zoom, see _glide_frame): sharper pixels coming in for an earlier view aren't drawn
        between two steps (a drawing more, ~100 ms at full screen: that gap twice the others), but once at rest (see _at_rest)."""
        if (self._smooth_zoom() or self.glide is not None) and time.monotonic() < self.moving_until:
            self.owed_redraw = True
            return True
        return False

    def _at_rest(self):
        """Drawn once more the way chosen in Settings, only if bilinear stood in for it in the picture on show: zoomed out, or not
        enlarged, the picture is the same either way (redrawing it anyway held up the next wheel click: ~100 ms at full screen);
        or if sharper pixels came in while zooming and were held back (see _held_back)."""
        self.rest_job = None
        if self.glide is not None:
            return                          # (still gliding: a frame took longer than MOVING_PAUSE)
        owed, self.owed_redraw = getattr(self, "owed_redraw", False), False
        if self.img is not None and (self.fast_shown or owed) and not self.drag:
            self.redraw()                   # (from the pixels already here: nothing is read again)
        if self.img is not None and self._smooth_zoom():
            self._backdrop()                # (for the next zoom out, made in the background if out of date)

    def _draw_method(self):
        """How zoomed-in pixels are enlarged: as chosen in Settings (bilinear while moving, or for a sharp view's bands as they come in,
        for speed); with the pixel grid shown, as
        squares of one color each, filling the grid's cells."""
        if self.pixel_grid:
            return "nearest"
        if (time.monotonic() < self.moving_until or self.drawing_bands) and self.enlarge_method in _KERNELS:
            self.fast_now = True            # (to be drawn again once at rest: see _at_rest)
            return "bilinear"
        return self.enlarge_method

    def _mix_sig(self):
        """What the mixed colours depend on: each channel on/off, its levels and its colour map, and the panels (see _mix)."""
        return (tuple((s["on"], s["lo"], s["hi"]) for s in self.ch_settings), tuple(c.lut for c in self.img.entry.channels),
                tuple(self.panel_channels))

    def _detail_overlay(self, luts, cache=None):
        """While a new view waits for its sharp pixels: the sharp pixels of the last sharp view (or of `cache`, a kept region of this
        image: see _sharp_kept), for the part of it still on screen, scaled to the new view: (PIL image, canvas x, canvas y), to lay
        over the zoomed-out picture; or None. Zooming in, they cover the whole new view; zooming out or panning, part of it. (Not when
        a channel shown now wasn't read for it: it would lack that color.)"""
        if cache is None:
            cache = self.detail_cache
            if cache is None or cache["key"][0] != id(self.img):
                return None
        if cache["key"][1] != self.z:
            return None
        _, _, i0, j0, i1, j1, st, _ = cache["key"]
        arrays = cache["arrays"]
        on = [c for c, lut in enumerate(luts) if lut is not None]
        if not on or any(arrays[c] is None for c in on):
            return None
        sig = self._mix_sig()
        t0 = time.perf_counter()
        if cache.get("sig") != sig:            # (mixed once per slider setting, not on every wheel click)
            cache["rgb"] = self._mix([a if luts[c] is not None else None for c, a in enumerate(arrays)], luts)
            cache["sig"] = sig
            t0 = self._tick("sharp mix", t0)
            if TRACE_PATH:
                trace(f"  sharp pixels mixed: {arrays[on[0]].shape[1]}x{arrays[on[0]].shape[0]} at step {st}, {len(on)} channels")
        rgbs = cache["rgb"]
        rows, cols = rgbs[0].shape[:2]
        x0, y0 = self._origin(cache["key"])                 # (image point of rgb[0, 0]'s top-left edge)
        vx0, vy0, vx1, vy1 = self._view_corners()
        a0, b0 = max(0, int((vx0 - x0) // st) - 2), max(0, int((vy0 - y0) // st) - 2)       # (the part in view, and 2 pixels more for
        a1, b1 = min(cols, int(-(-(vx1 - x0) // st)) + 2), min(rows, int(-(-(vy1 - y0) // st)) + 2)     # the enlarging's taps)
        if a1 <= a0 or b1 <= b0:
            return None
        geom = self._geom(x0 + a0 * st, y0 + b0 * st, st, a1 - a0, b1 - b0)
        if geom is None:
            return None
        ims = [self._scaled(np.ascontiguousarray(rgb[b0:b1, a0:a1]), geom, self.scale * st < 1) for rgb in rgbs]   # (one per canvas)
        self._tick("sharp scale", t0)
        return ims, geom[0], geom[1]

    def _sharp_kept(self, mixed_only=False):
        """The sharp pixels in memory to draw over the preview for the view now: the last sharp view's, and the kept regions of this
        image and layer (views read before, e.g. on the way in) that are in view and sharper than the preview, the finest
        KEPT_OVERLAYS of them; the coarsest first, each to be laid over the ones before (the last sharp view last of those as fine).
        mixed_only: only those whose colors are mixed for the sliders as they are now (the glide's pictures mix nothing)."""
        img, out = self.img, []
        sig = self._mix_sig() if mixed_only else None
        c = self.detail_cache
        if c is not None and c["key"][0] == id(img) and c["key"][1] == self.z and (not mixed_only or c.get("sig") == sig):
            out.append(c)
        vx0, vy0, vx1, vy1 = self._view_corners()
        for r in self.regions:
            if r["entry"] is not img.entry or r["key"][1] != self.z or r["key"][6] >= img.ov_step:
                continue
            if mixed_only and (r.get("rgb") is None or r.get("sig") != sig):
                continue
            _, _, i0, j0, i1, j1, st, _ = r["key"]
            rows, cols = next(a.shape for a in r["arrays"] if a is not None)
            if i0 * st < vx1 and (i0 + cols) * st > vx0 and j0 * st < vy1 and (j0 + rows) * st > vy0:
                out.append(r)
        out.sort(key=lambda k: (-k["key"][6], k is c))
        return out[-KEPT_OVERLAYS:]

    def _slow(self, seconds, budget=READ_BUDGET, path=None):
        """Whether a read expected to take `seconds` (None: not known) from where `path` is is slow enough to be put off (Settings:
        "Reading", see READ_BUDGET): "Automatic" by the measured speed (unless asked about a slow drive, "Read normally" was
        chosen for it: see _ask_about_slow_drives), else always ("Save reading") or never ("Always the sharpest")."""
        mode = self.settings.get("reading", "auto")
        if mode == "auto" and path is not None and self._drive_choice(path) == "normal":
            return False
        return mode == "save" or (mode == "auto" and seconds is not None and seconds > budget)

    def _drive_choice(self, path):
        """What was chosen when asked about the slow drive (or network share) `path` is on: "optimize", "normal", or None."""
        return self.drive_choices.get(SPEED.location(path))

    def _measured_slow(self, where):
        """The drive or network share `where` (see StorageSpeed.location), as measured, counts as slow (it transfers less
        than SLOW_RATE); False if not measured."""
        return SPEED.is_slow(SPEED.found.get(where))

    def _ask_about_slow_drives(self):
        """A drive (or network share) that an open project is on was measured as slow: say so, once, and ask whether to optimize
        for it (the preview shown enlarged further before a sharper picture is read: see _read_plan), read it normally anyway (it
        may be a hiccup: then a fast drive is read as fast), or test it again. Asked once a session: the answer holds for that drive
        until the viewer is closed (Settings: forgotten sooner with "Ask again about slow drives"); closing the question leaves the
        drive optimized."""
        if self.settings.get("reading", "auto") != "auto" or getattr(self, "asking_slow", False):
            return
        if getattr(self, "speed_window", None) is not None:
            return                          # (File > Test drive speed's window shows it: asked once that is closed)
        asked = self.__dict__.setdefault("slow_asked", set())
        for pid, proj in list(self.projects.items()):
            where = SPEED.location(proj["path"])
            if where in asked or self._drive_choice(proj["path"]) is not None or not self._measured_slow(where):
                continue
            asked.add(where)
            e = SPEED.found[where]
            name = where.upper() or "this computer's drive"
            self.asking_slow = True
            try:
                answer = ask_choice(self.root, "Slow storage", (
                    f"Reading from {name} is slow: {e['rate'] / 1e6:,.1f} MB/s (measured {PROBE_ROUNDS} times just now, the middle "
                    f"result kept). A drive counts as slow below {SLOW_RATE / 1e6:.0f} MB/s.\n\n"
                    f"Optimize the viewer for it? Then, as you zoom in, the preview is shown enlarged up to {RELAXED_ENLARGE:g} times "
                    "before a sharper picture is read, and then only the part in view, so zooming stays quick; the picture is a "
                    "little softer at in-between zooms.\n\n"
                    f"If {name} is usually fast, this may have been a hiccup: test it again, or read it normally."),
                    [("Optimize", "optimize", "Recommended for a slow network share or a USB drive"),
                     ("Read normally", "normal", "The sharpest picture as soon as you zoom in, however long it takes"),
                     ("Test again", "retest", f"Time {name} once more")])
            finally:
                self.asking_slow = False
            if answer in ("optimize", "normal"):
                self.drive_choices[where] = answer
                if answer == "normal" and self.img is not None:
                    self.redraw()
            elif answer == "retest":
                self._retest_drive(pid, where)
            return                          # (one question at a time: another slow drive is asked about at the next measurement)

    def _retest_drive(self, pid, where):
        """The slow-drive question's Test again: the drive timed once more in the background; still slow, it is asked about again."""
        f = next((f for e in self._entries_of(pid).values() for f in e.all_files()
                  if f and _size_or_0(f) >= PROBE_MIN_BYTES and not is_online_only(f)), None)
        if f is None:
            return
        name = where.upper() or "the drive"
        self.status.config(text=f"Testing {name} again ...")

        def work():
            try:
                e = SPEED.test(f)
                text = (f"{name} tested again: {e['rate'] / 1e6:,.1f} MB/s, " + ("still slow" if SPEED.is_slow(e) else "fast")
                        + f" (slow is below {SLOW_RATE / 1e6:.0f} MB/s)")
            except OSError as err:
                text = f"{name} couldn't be tested again: {err}"
            self.results.put(("progress", self.generation, text))      # (the status line, from the Tk loop)
        self.slow_asked.discard(where)
        threading.Thread(target=work, daemon=True).start()

    def _forget_drive_choices(self):
        self.drive_choices.clear()
        self.__dict__.pop("slow_asked", None)
        self.redraw()

    def _want_sharp_level(self, img):
        """When an image opens with its small preview: read the pyramid's sharper copy whole now, or not (the usual): its part in
        view is read once the view is zoomed into far enough to need it (see _read_plan)."""
        if img.pyramid is None:
            return True
        level = img.pyramid[0]
        return (level.files.get((self.z, 0)) or level.files.get((0, 0))) is None

    def _covered_at(self, step, need):
        """The sharp pixels kept from before (the view's, or a kept region) cover all of the view at `step` or finer."""
        img = self.img
        return self._kept_covers(step, need) or any(
            self._kept_covers(step, need, {"key": (id(img),) + tuple(r["key"][1:]), "arrays": r["arrays"]})
            for r in self.regions if r["entry"] is img.entry)

    def _read_plan(self, s, step, need):
        """The view needs more detail than the preview has (preview pixels larger than screen pixels, `step` < s): what to read.
        True: nothing now, the preview (or sharp pixels kept from before) is drawn enlarged; or (step, level): a sharp view to read at
        that step, from that pyramid level (its pixels in view only), or from the full-resolution files (level None).
        - Pixels kept from before at `step` are always used (read at `step`: see redraw).
        - Fast storage (see _slow, by the time the pyramid's whole sharper copy would take): read as soon as more detail would show,
          the sharper copy's pixels in view when it gives all the detail needed, else the full-resolution files.
        - Slow storage: what is shown (the preview, or a sharper view kept from before) stands in until it is enlarged more than
          RELAXED_ENLARGE; then the sharper copy's pixels in view are read, or, if those too would be enlarged more than that, the
          full-resolution files."""
        img = self.img
        if self._covered_at(step, need):
            return step, None
        pyr = img.pyramid
        if pyr is not None:
            # (A level of the pyramid that has the detail this zoom needs, if there is one, is the sharper copy to read from: 8-bit and
            # uncompressed, far less to read than the full-resolution files, which a compressed TIFF must decode whole.)
            best = img.usable_at_most(max(img.entry.width, img.entry.height) / step)
            if best is not None and best[1] < pyr[1]:
                pyr = best
        shown = s
        if pyr is not None and pyr[1] < s and self._covered_at(pyr[1], need):
            shown = pyr[1]                                           # (the sharper copy's pixels in view are in)
        level_helps = pyr is not None and pyr[1] < shown
        if level_helps:
            level, n = pyr[0], len(img.entry.channels) * len(img.layers(self.z))     # (the max projection: every plane is read)
            f = level.files.get((img.layers(self.z)[0], 0)) or level.files.get((0, 0))
            slow = self._slow(SPEED.estimate(f, level.width * level.height * n) if f else None, LEVEL_BUDGET, f)
            if not slow:
                return (pyr[1], level) if step >= pyr[1] else (step, None)
            if self.scale * shown <= RELAXED_ENLARGE:
                return True
            if self.scale * pyr[1] <= RELAXED_ENLARGE or step >= pyr[1]:
                return pyr[1], level
            return step, None
        if self.scale * shown <= RELAXED_ENLARGE and self._slow_full(step, need):
            return True
        return step, None

    def _slow_full(self, step, need):
        """The full-resolution files are on slow storage (see _slow): judged by the drive, by a typical sharper copy (32 MB),
        as Settings and the project's note say ("Fast storage: sharper pictures are read as soon as you zoom in"), not by this view's
        read. (Judged by the view's own read, a large window on a fast drive counted as slow: at 29% on a 2560 x 1440 screen a view is
        ~80 MB, over READ_BUDGET, so the preview stood in, with only the middle sharp, from the view before.)"""
        f = self.img.file_of(self.z, need[0]) if need else None
        if f is None:
            return False
        k = len(self.img.layers(self.z))           # (the max projection: every plane is read)
        return self._slow(SPEED.estimate(f, 32e6 * k), LEVEL_BUDGET, f)

    def _probe_speed(self, entry):
        """Measure, in the background, the storage of this image's full-resolution files if it is due (see StorageSpeed)."""
        f = next((f for f in entry.all_files() if f), None)
        if f is not None and SPEED.due(f):
            threading.Thread(target=SPEED.probe, args=(f,), daemon=True).start()

    def _speed_note(self, path):
        """For a project's note: the measured speed of the drive or network share it is on, and whether that counts as slow (see
        SLOW_RATE: the real decision is made for each image, see _read_plan)."""
        where = SPEED.location(path).upper() or "this drive"
        e = SPEED.found.get(SPEED.location(path))
        mode = self.settings.get("reading", "auto")
        if mode != "auto":
            return f"Reading sharper pictures: {READING_MODES[mode]} (Settings)"
        if e is None:
            return f"Speed of {where} not measured yet (it is as a project opens)"
        speed = f"{e['latency'] * 1000:.0f} ms per read, {e['rate'] / 1e6:.0f} MB/s"
        if self._drive_choice(path) == "normal" and self._measured_slow(SPEED.location(path)):
            return f"Slow storage ({where} measured at {speed}), read normally as you chose (Settings: Ask again about slow drives)"
        if self._measured_slow(SPEED.location(path)):
            return (f"Slow storage ({where} measured at {speed}; slow is below {SLOW_RATE / 1e6:.0f} MB/s):\n"
                    f"previews are shown enlarged up to {RELAXED_ENLARGE:g} times before sharper pictures are read")
        return f"Fast storage ({where} measured at {speed}): sharper pictures are read as soon as you zoom in"

    def test_drive_speed(self):
        """File > Test drive speed: every lettered drive timed now (see StorageSpeed.test), each in a row of a window as it is done:
        how fast, and whether the viewer counts it as slow; what was measured before is replaced (a drive measured as slow by a
        hiccup, e.g. as a project first opened on a new computer, is put right without restarting). A drive is timed by reading
        bits of a large file on it: the open projects' first, else one found in its folders (see timing_files)."""
        if getattr(self, "speed_window", None) is not None and self.speed_window.winfo_exists():
            self.speed_window.lift()
            return
        drives = lettered_drives()
        prefer = [f for e in self.entries.values() for f in e.all_files() if f]
        before = {where: dict(e) for where, e in SPEED.found.items()}
        rows, state = [], {"now": None, "finished": False, "stop": False}

        def work():
            for root, kind in drives:
                if state["stop"]:
                    break
                state["now"] = root
                e, note = None, "No file of 32 MB or more found on it to time it with"
                for f in timing_files(root, prefer, time.monotonic() + DRIVE_SEARCH_SECONDS):
                    try:
                        e, note = SPEED.test(f), None
                        break
                    except OSError:
                        continue
                rows.append((root, kind, e, note))
            state["finished"] = True

        dlg = self.speed_window = tk.Toplevel(self.root)
        dlg.title("Drive speed")
        dlg.transient(self.root)
        body = ttk.Frame(dlg, padding=14)
        body.pack(fill=tk.BOTH, expand=True)
        label = ttk.Label(body, text="Testing ...")
        label.pack(anchor=tk.W)
        cols = ("drive", "kind", "wait", "rate", "verdict", "before")
        tree = ttk.Treeview(body, columns=cols, show="headings", height=min(max(len(drives), 3), 12), selectmode="none")
        for c, text, w in zip(cols, ("Drive", "Kind", "Wait per read", "Transfer rate", "The viewer counts it as", "Measured before"),
                              (60, 80, 100, 100, 170, 200)):
            tree.heading(c, text=text, anchor=tk.W)
            tree.column(c, width=w, anchor=tk.W, stretch=c == "before")
        tree.pack(fill=tk.BOTH, expand=True, pady=(8, 8))
        mode = self.settings.get("reading", "auto")
        ttk.Label(body, style="Muted.TLabel", justify=tk.LEFT, text=(
            "Each drive is timed 3 times, reading bits of a large file on it, and the middle result kept. It replaces what was\n"
            f"measured before. A drive counts as slow if its transfer rate is below {SLOW_RATE / 1e6:.0f} MB/s, whatever its wait per read:\n"
            "its previews are then shown enlarged further before sharper pictures are read."
            + ("" if mode == "auto" else f"\nNow in Settings: {READING_MODES[mode]} (the speed isn't used)"))).pack(anchor=tk.W)
        buttons = ttk.Frame(body)
        buttons.pack(fill=tk.X, pady=(10, 0))
        again = ttk.Button(buttons, text="Test again", state=tk.DISABLED, command=lambda: (close(), self.test_drive_speed()))
        again.pack(side=tk.RIGHT, padx=(6, 0))
        ttk.Button(buttons, text="Close", command=lambda: close()).pack(side=tk.RIGHT)

        def close():
            state["stop"] = True
            self.speed_window = None
            dlg.destroy()
            self.root.after(0, self._ask_about_slow_drives)
        dlg.protocol("WM_DELETE_WINDOW", close)
        dlg.geometry(f"+{self.root.winfo_rootx() + 160}+{self.root.winfo_rooty() + 120}")

        def fmt(e):
            return (f"{e['latency'] * 1000:.1f} ms" if e["latency"] < 0.01 else f"{e['latency'] * 1000:.0f} ms",
                    f"{e['rate'] / 1e6:,.0f} MB/s")
        shown = [0]

        def poll():
            if not dlg.winfo_exists():
                return
            while shown[0] < len(rows):
                root, kind, e, note = rows[shown[0]]
                shown[0] += 1
                where = StorageSpeed.location(root)
                old = before.get(where)
                was = "not measured" if old is None else "%s, %s" % fmt(old)
                if e is None:
                    tree.insert("", tk.END, values=(root.rstrip("\\") or root, kind, "", "", note, was))
                    continue
                slow = SPEED.is_slow(e)
                tree.insert("", tk.END, values=(root.rstrip("\\") or root, kind, *fmt(e), "slow" if slow else "fast", was))
            if not state["finished"]:
                label.config(text=f"Testing {state['now'] or ''} ...  ({len(rows)} of {len(drives)} drives done)")
                self.root.after(150, poll)
                return
            tested = sum(e is not None for _, _, e, _ in rows)
            label.config(text=f"Tested {tested} of {len(drives)} drive{'s' * (len(drives) != 1)}.")
            self.status.config(text=f"Drive speed tested: {tested} drive{'s' * (tested != 1)}")
            again.config(state=tk.NORMAL)
            if self.img is not None:
                self.redraw()               # (a drive found fast now: the sharper view is read now, not put off)
        threading.Thread(target=work, daemon=True).start()
        poll()

    def _prefetch_sig(self):
        """What a layer read ahead depends on: the image, the layer shown, and the view. Any change ends the reading."""
        return (id(self.img), self.z, self.scale, self.cx, self.cy, self.canvas_size())

    def _start_prefetch(self, level=_SAME):
        """A z-stack's sharp view has come in: read the same view of the other layers in the background, the nearest first (z-1, z+1,
        z-2, ...), and keep each as a region (see _stash_region), so that moving the z slider to it draws at once (see _use_region),
        for a "movie" of the layers. It ends when the layer or the view changes (the layers read so far stay, for the same view);
        it starts again once the new layer's view is in. A view that was read from a pyramid level is read from the other layers' levels."""
        img, cache = self.img, self.detail_cache
        e = img.entry if img is not None else None
        if (e is None or e.nz < 2 or self.loading or cache is None or cache["key"][0] != id(img) or self.z >= e.nz
                or cache["key"][1] != self.z or not self.settings.get("preload_layers", True)):
            return
        if level is _SAME:
            level = self.sharp_level
        sig = self._prefetch_sig()
        tail = cache["key"][2:]
        if self.prefetch is not None and self.prefetch["sig"] == sig and self.prefetch.get("tail") == tail:
            return
        if self.prefetch_full == (id(img), tail):
            return
        have = {r["key"][1] for r in self.regions if r["entry"] is e and r["key"][2:] == tail}
        files = (level.files if level is not None else e.files)
        order = [z for d in range(1, e.nz) for z in (self.z - d, self.z + d) if 0 <= z < e.nz and z not in have
                 and not any(f is None or is_online_only(f) for f in (files.get((z, c)) for c in range(len(e.channels))))]
        self.prefetch_token += 1
        if not order:
            self.prefetch = {"sig": sig, "token": self.prefetch_token, "state": "done", "tail": tail}
            self.status.config(text=f"{self._layer_words()}; all layers of this view are ready")
            return
        token = self.prefetch_token
        self.prefetch = {"sig": sig, "token": token, "state": "running", "order": order, "step": tail[4], "tail": tail}
        (i0, j0, i1, j1), step = tail[:4], tail[4]
        rows, cols = j1 - j0, i1 - i0
        n = len(e.channels)
        zs = len(order)

        def stale():
            return token != self.prefetch_token or self._prefetch_sig() != sig

        def read(z):
            arrays = []
            for c in range(n):
                if stale():
                    raise StaleRead()
                if level is not None:        # (this layer's file of the same pyramid level, as the sharp view was read: see redraw)
                    reader = img.level_reader(level, z, c, step)
                    if reader is None:
                        return None          # (not a plain file: this layer is left out)
                else:
                    reader = img.row_reader(z, c)
                if reader is not None:
                    try:
                        futures = [_READ_POOL.submit(reader.row, (j0 + k) * step, i0 * step, cols, step) for k in range(rows)]
                        a = np.empty((rows, cols), reader.out_dtype)
                        for k, f in enumerate(futures):
                            a[k] = f.result()
                    finally:
                        reader.close()
                    img.overview(z, c, stale=stale)         # (the layer's preview too: the slider needs it to move there at once)
                else:
                    p = img.plane(z, c, stale=stale, keep=False)
                    a = np.ascontiguousarray(p[j0 * step:j1 * step:step, i0 * step:i1 * step:step])
                    img.remember_overview(z, c, p)
                arrays.append(a)
            return arrays

        def work():
            try:
                for k, z in enumerate(order):
                    arrays = read(z)
                    if arrays is not None:
                        self.results.put(("prefetched", token, ((id(img), z) + tuple(tail), arrays, k + 1, zs)))
                self.results.put(("prefetch_done", token, None))
            except StaleRead:
                pass
            except Exception as ex:
                self.results.put(("prefetch_done", token, f"Reading the other layers stopped: {ex}"))

        self.status.config(text=self._prefetch_note(order, 0))
        threading.Thread(target=work, daemon=True).start()

    def _start_overview_prefetch(self):
        """A z-stack with a pyramid is shown: read the previews of its other layers from the pyramid in the background, the nearest first,
        so that the z slider moves to any of them at once, also with the whole image in view (nothing to zoom into: the sharp views
        read ahead by _start_prefetch only start once one is read). Small files; not for a stack without a pyramid (a preview of each of
        its layers is a whole decoded plane, seconds each: see xlef_pyramids for making one)."""
        img = self.img
        if (img is None or img.entry.nz < 2 or img.pyramid is None or self.loading or self.overview_prefetch == id(img)
                or not self.settings.get("preload_layers", True)):
            return
        self.overview_prefetch = id(img)
        e, level = img.entry, img.pyramid[0]
        n = len(e.channels)
        order = [z for d in range(1, e.nz) for z in (self.z - d, self.z + d) if 0 <= z < e.nz and not img.has_all(z)
                 and all(level.files.get((z, c)) for c in range(n)) and not needs_asking_all(level.files[(z, c)] for c in range(n))]
        if not order:
            return
        self.overview_token += 1
        token = self.overview_token

        def work():
            try:
                for k, z in enumerate(order):
                    for c in range(n):
                        if token != self.overview_token:
                            return
                        img.overview(z, c, stale=lambda: token != self.overview_token)
                    self.results.put(("overviews_read", token, (id(img), k + 1, len(order))))
            except StaleRead:
                pass
            except Exception:
                pass            # (a layer that cannot be read ahead is read when it is wanted)
        threading.Thread(target=work, daemon=True).start()

    def _overviews_read(self, token, data):
        """Another layer's preview was read ahead: say so on the status line (unless the sharp views are being read ahead: its note is
        the more useful one)."""
        img_id, k, total = data
        if token != self.overview_token or self.img is None or id(self.img) != img_id:
            return
        if self.prefetch is not None and self.prefetch.get("state") == "running":
            return
        what = "all layers can be scrolled through" if k == total else f"previews of the other layers read: {k} of {total}"
        self.status.config(text=f"{self._layer_words()}; {what}")

    def _prefetch_note(self, order, done):
        """The status line while layers are read ahead: the layer shown, the layer being read now (both numbered from 1), and how many
        of the layers still to be read, that one included, are unread."""
        return (f"{self._layer_words()}; reading layer {order[done] + 1} at "
                f"{_resolution_text(self.prefetch['step'])} ({len(order) - done} unread, nearest layers first)")

    def _prefetch_result(self, kind, token, data):
        """A layer read ahead (kept as a region, if it fits in the memory for kept views), or the end of the reading."""
        p = self.prefetch
        if self.img is None or p is None or p["token"] != token:
            return
        if kind == "prefetch_done":
            p["state"] = "done"
            self.status.config(text=data or f"{self._layer_words()}; all layers of this view are ready: the z slider "
                                    f"shows them at once")
            return
        key, arrays, k, total = data
        if key[0] != id(self.img):
            return
        size = sum(a.nbytes for a in arrays)
        room = self.kept_limit() - self.kept_bytes - sum(r["bytes"] for r in self.regions)
        if size > room:
            self.prefetch_token += 1
            p["state"] = "full"
            self.prefetch_full = (id(self.img), tuple(key[2:]))
            self.status.config(text=f"{self._layer_words()}; read {k - 1} of {total} other layers of this view, "
                                    f"then the memory for previews was full (Settings: raise it to keep more)")
            return
        self.regions.append({"entry": self.img.entry, "key": key, "arrays": arrays, "bytes": size})
        if k < total:
            self.status.config(text=self._prefetch_note(p["order"], k))

    def _sharp_sources(self, z, step, i0, i1):
        """For a sharp view about to be read (at `step`, columns i0..i1 of it): the sharp pixels kept from before that can give some of
        it, i.e. of this image and plane, at `step` or a finer step that divides it, and beside it left to right; the view on screen
        first, then the kept regions, newest first: [(step, i0, j0, arrays)] (see _fill_row). The arrays are not changed afterwards
        (a kept region is replaced, never written into), so the reading thread may use them."""
        out = []
        caches = [self.detail_cache] + [r for r in reversed(self.regions) if r["entry"] is self.img.entry]
        for k, cache in enumerate(caches):
            if cache is None or (k == 0 and cache["key"][0] != id(self.img)):
                continue
            _, cz, ri0, rj0, ri1, rj1, st, _ = cache["key"]
            if cz != z or step % st or ri1 * st <= i0 * step or ri0 * st >= i1 * step:
                continue
            out.append((st, ri0, rj0, cache["arrays"]))
        return out

    def _stash_partial(self):
        """A sharp view's reading being given up (the view moved on): the bands of it that are in are kept as a region (see
        _stash_region), so that coming back, or a view overlapping it, need not read them again."""
        p, self.detail_partial = getattr(self, "detail_partial", None), None
        if p is None or not p["rows"] or p["key"][0] != id(self.img):
            return
        k, rows = p["key"], p["rows"]
        self._stash_region({"key": k[:5] + (k[3] + rows,) + k[6:], "arrays": [a[:rows].copy() if a is not None else None
                                                                             for a in p["arrays"]]})

    def _partial_overlay(self, luts):
        """While a sharp view is read in bands: the bands that are in, mixed (only the new rows each time) and scaled to the view, as
        (images, x, y) to lay over the blurrier picture; or None."""
        p = getattr(self, "detail_partial", None)
        if p is None or p["key"][0] != id(self.img) or p["key"][1] != self.z:
            return None
        _, _, i0, j0, i1, j1, st, _ = p["key"]
        rows, arrays = p["rows"], p["arrays"]
        on = [c for c, lut in enumerate(luts) if lut is not None]
        if not on or any(arrays[c] is None for c in on):
            return None
        sig = self._mix_sig()
        if p.get("sig") != sig:
            p["rgb"], p["mixed"], p["sig"] = None, 0, sig
        if p["mixed"] < rows:
            new = self._mix([a[p["mixed"]:rows] if a is not None and luts[c] is not None else None for c, a in enumerate(arrays)], luts)
            p["rgb"] = new if p["rgb"] is None else [np.concatenate([old, part]) for old, part in zip(p["rgb"], new)]
            p["mixed"] = rows
        x0, y0 = self._origin(p["key"])
        geom = self._geom(x0, y0, st, p["rgb"][0].shape[1], rows)
        if geom is None:
            return None
        return [self._scaled(rgb, geom, self.scale * st < 1) for rgb in p["rgb"]], geom[0], geom[1]

    def _kept_covers(self, step, channels, cache=None):
        """The kept sharp pixels (detail_cache, or `cache`) cover all of the image that is in view, at `step` or finer, for these
        channels."""
        cache = self.detail_cache if cache is None else cache
        if cache is None or cache["key"][0] != id(self.img) or cache["key"][1] != self.z or cache["key"][6] > step:
            return False
        if any(cache["arrays"][c] is None for c in channels):
            return False
        _, _, i0, j0, i1, j1, st, _ = cache["key"]
        rows, cols = next(a.shape for a in cache["arrays"] if a is not None)
        e = self.img.entry
        vx0, vy0, vx1, vy1 = self._view_corners()
        vx0, vy0, vx1, vy1 = max(vx0, 0), max(vy0, 0), min(vx1, e.width), min(vy1, e.height)     # (the part of the image in view)
        x0, y0 = i0 * st, j0 * st
        return x0 <= vx0 and y0 <= vy0 and x0 + cols * st >= min(vx1, e.width - st) and y0 + rows * st >= min(vy1, e.height - st)

    def _show(self, rgbs, geom, smooth, overlay=None):
        """rgbs: one RGB array per canvas (see _mix), all of this view, placed by geom (see _geom). overlay: sharper pixels to lay on
        top, (images, x, y), or a list of such (or None), each over the ones before."""
        ims = []
        left, top = geom[0], geom[1]
        t0 = time.perf_counter()
        for k, rgb in enumerate(rgbs):
            im = self._scaled(rgb, geom, smooth)    # (smooth: shrinking; else zoomed in past the pixels: enlarged as chosen in Settings)
            t0 = self._tick("enlarge", t0)
            for ov in (overlay if isinstance(overlay, list) else [overlay]):
                if ov is not None and k < len(ov[0]):           # (sharper pixels on top, where there are some for this view)
                    sharp, ox, oy = ov[0][k], ov[1], ov[2]
                    im.paste(sharp, (ox - left, oy - top))
            t0 = self._tick("paste", t0)
            ims.append(im)
        self._put(ims, left, top)

    def _tick(self, stage, since):
        """Tracing (XLEF_TRACE): the time since `since` added to `stage` of the drawing being timed (written by _put); returns now."""
        now = time.perf_counter()
        if TRACE_PATH:
            st = self.__dict__.setdefault("stage_ms", {})
            st[stage] = st.get(stage, 0.0) + (now - since) * 1000
        return now

    def _put(self, ims, left, top):
        """The finished pictures of the view (PIL images, one per canvas), at (left, top) on each, with the pixel grid, the channel's
        name (separated), the annotations, scale bar and notes. Flip left-right: mirrored here, and placed mirrored. Kept unmirrored,
        with the view they are of, as the picture the zoom's glide is made from (base_view, see _draw_glide). A PhotoImage of the
        same size as the new picture is reused (pasted into: ~20 ms less at full screen than making a new one)."""
        self.base_view = {"ims": ims, "left": left, "top": top, "scale": self.scale, "cx": self.cx, "cy": self.cy,
                          "size": self.canvas_size(), "img": self.img, "z": self.z}
        if self._flipped() or self._quarter():      # (turned and mirrored as the view is: see _to_screen)
            left, top = self._orient_place(left, top, ims[0].width, ims[0].height)
            ims = [self._orient_picture(im) for im in ims]
        self.fast_shown, self.fast_now = self.fast_now, False
        self.last_view = (ims, left, top, self.screen_size(), self.panel_cols)
        self.last_view_rgb = ims[0]
        ims = self.analysis.call("paint", ims, left, top, True) or ims          # (what is blended into them: see cells_tab.paint)
        t0 = time.perf_counter()
        old = getattr(self, "photos", None) or []
        photos = []
        for k, im in enumerate(ims):
            if k < len(old) and (old[k].width(), old[k].height()) == im.size:
                old[k].paste(im)
                photos.append(old[k])
            else:
                photos.append(ImageTk.PhotoImage(im, master=self.root))
        self.photos = photos
        self.photo = self.photos[0]
        t0 = self._tick("photo", t0)

        def draw():
            c = self.canvas
            c.delete("all")
            if self.drawing_panel < len(self.photos):
                c.create_image(left, top, anchor=tk.NW, image=self.photos[self.drawing_panel])
            self._draw_pixel_grid()
            self._draw_panel_label()
            self._draw_annotations()
            self._draw_scale_bar()
            self._draw_load_note()
            self._draw_hires_note_here()      # (still waiting for the sharper view: the note stays over the new picture)
            self._draw_download_note_here()
        self._each_canvas(draw)
        self._update_status()
        self._tick("canvas", t0)
        if TRACE_PATH:
            st, self.stage_ms = getattr(self, "stage_ms", {}), {}
            trace(f"  drawn {ims[0].width}x{ims[0].height} x{len(ims)}, zoom {self.scale:.3f}, ms: "
                  + ", ".join(f"{k} {v:.0f}" for k, v in st.items()) + f" (total {sum(st.values()):.0f})")

    def _load_note(self):
        """While an image's channels are still arriving: "Loading channel 2 of 4..." (the picture is not complete yet); else ""."""
        img = self.img
        if img is None or not self.loading:
            return ""
        n = len(img.entry.channels)
        have = sum((self.z, c) in img.overviews for c in range(n))
        if have >= n:
            return ""
        return f"Loading channel {have + 1} of {n}..." if n > 1 else "Loading..."

    def _draw_load_note(self):
        self._each_canvas(self._draw_load_note_here)

    def _draw_load_note_here(self):
        """The note in the middle of the canvas; separated, on the panel of the channel being read (on the first panel if that channel
        is switched off), and "Pending..." on the panels of channels still to come (not empty: not read yet)."""
        c = self.canvas
        c.delete("loadnote")
        note = self._load_note()
        if not note:
            return
        if self.panel_channels != [None]:
            reading = next(k for k in range(len(self.img.entry.channels)) if (self.z, k) not in self.img.overviews)
            panel = self.panel_channels.index(reading) if reading in self.panel_channels else 0
            here = self.drawing_panel or 0
            if here != panel:
                if (self.z, self.panel_channels[here]) in self.img.overviews:
                    return
                note = "Pending..."
        self._draw_words(note, "loadnote")

    def _draw_words(self, text, tag):
        """Words in a box in the middle of the canvas, over the picture."""
        c = self.canvas
        cw, ch = self.screen_size()
        t = c.create_text(cw / 2, ch / 2, text=text, fill="#e0e0e0", font=("Segoe UI", 16), tags=tag)
        x0, y0, x1, y1 = c.bbox(t)
        c.tag_lower(c.create_rectangle(x0 - 14, y0 - 8, x1 + 14, y1 + 8, fill="#202020", outline="#606060", tags=tag), t)

    # --- annotations: showing and editing (saved into the image's .xlif only by the Save button)

    def on_annotations_toggle(self):
        self.settings["show_annotations"] = self.show_annotations.get()
        if not self.show_annotations.get():
            self.selected = None
            self.set_tool(None)
        self._draw_annotations()
        self.thumb_grid.refresh_overlays()          # (the thumbnails' annotations, on or off)

    def _update_annotations_check(self):
        n = sum(a.visible for a in self.img.entry.annotations) if self.img else 0
        self.annotations_check.configure(text=f"Show annotations ({n or 'none'})")
        if self.roi_manager is not None:
            self.roi_manager.refresh_soon()
        if getattr(self, "thumb_grid", None) is not None:
            self.thumb_grid.refresh_overlays()      # (only those whose annotations changed are drawn again)
        changed = any(o.unsaved for o in self._all_objects())
        for item in set(getattr(self, "unsaved_marks", {})) | set(self.projects):
            self._place_unsaved_mark(item)          # (gone after Save or Undo; a project's own, after its rename)
        self.save_button.configure(state=tk.NORMAL if changed and self.save_job is None else tk.DISABLED)
        self.unsaved_label.configure(text="unsaved changes" if changed else "")

    def _text_anchor(self):
        """The corner of a text annotation that is at its point: the one the image's top-left corner turns into (the text stays
        upright, and lies the side of its point it does in the image)."""
        (x0, y0), (x1, y1) = self._to_screen(0, 0), self._to_screen(1, 1)
        return ("n" if y1 > y0 else "s") + ("w" if x1 > x0 else "e")

    def m_to_screen(self, p):
        """Metres from the image centre (annotation coordinates) -> canvas pixels."""
        e = self.img.entry
        cw, ch = self.canvas_size()
        px, py = e.width / 2 + p[0] * 1e6 / e.ann_um, e.height / 2 + p[1] * 1e6 / e.ann_um
        return self._to_screen((px - self.cx) * self.scale + cw / 2, (py - self.cy) * self.scale + ch / 2)

    def screen_to_m(self, sx, sy):
        e = self.img.entry
        ix, iy = self.screen_to_image(sx, sy)
        return (ix - e.width / 2) * e.ann_um * 1e-6, (iy - e.height / 2) * e.ann_um * 1e-6

    def _handles(self, a):
        """The selected annotation's handles: [(name, screen point)]. Rectangle/ellipse: 4 corners and "rotate" (above the top edge);
        line: its 2 ends; others: none (they can be moved)."""
        if a.kind in ("rectangle", "ellipse"):
            ha, hb = a.half_size()
            out = [((sx, sy), self.m_to_screen(a.to_world(sx * ha, sy * hb))) for sx, sy in ((-1, -1), (1, -1), (1, 1), (-1, 1))]
            top = self.m_to_screen(a.to_world(0, -hb))
            centre = self.m_to_screen(a.center)
            d = np.hypot(top[0] - centre[0], top[1] - centre[1]) or 1
            out.append(("rotate", (top[0] + (top[0] - centre[0]) / d * 25, top[1] + (top[1] - centre[1]) / d * 25)))
            return out
        if a.kind in TWO_POINT and len(a.verts) == 2:
            return [(("end", i), self.m_to_screen(p)) for i, p in enumerate(a.points())]
        return []

    def _draw_annotations(self):
        self.roi_boxes = None               # (they may have changed: see _near)
        self._each_canvas(self._draw_annotations_here)
        if self.roi_manager is not None:
            self.roi_manager.refresh_soon()
        self._show_color()                  # (a text selected, or not: the color button shows text's color, or shapes')

    def _draw_annotations_here(self):
        """The image's annotations on top of it, in image coordinates (they move and zoom with it); text and line widths stay the same
        size on screen. The selected one gets its handles."""
        c = self.canvas
        self.analysis.call("draw", c)
        c.delete("ann")
        if not self.img or not self.show_annotations.get():
            return
        for k, a in enumerate(self.img.entry.annotations):
            if not a.visible:
                continue
            tags = ("ann", f"a{k}")
            pts = [self.m_to_screen(p) for p in a.points()]
            col = a.color
            if a.kind == "text":
                t = c.create_text(*pts[0], text=a.text, fill=col, font=a.font, anchor=self._text_anchor(), tags=tags)
                if a.attrs.get("showBorder") == "True":
                    c.create_rectangle(*c.bbox(t), outline=col, tags=tags)
            elif a.kind in CLOSED and len(pts) >= 3:
                c.create_polygon(*[v for p in pts for v in p], outline=col, fill="", width=2, tags=tags)
            elif len(pts) >= 2:
                c.create_line(*[v for p in pts for v in p], fill=col, width=2, tags=tags,
                              **({"arrow": tk.LAST, "arrowshape": (14, 16, 5)} if a.kind == "arrow" else {}))
                if a.kind == "measure" and len(pts) == 2:
                    (x0, y0), (x1, y1) = pts
                    length = max(np.hypot(x1 - x0, y1 - y0), 1e-9)
                    nx, ny = -(y1 - y0) / length * 6, (x1 - x0) / length * 6       # (6 px either side, across the line)
                    if a.attrs.get("showLineEnds") == "True":
                        for x, y in pts:
                            c.create_line(x - nx, y - ny, x + nx, y + ny, fill=col, width=2, tags=tags)
                    if a.length_label():
                        label, font, (lx, ly) = measure_label(a, pts[0], pts[1])
                        c.create_text(lx, ly, text=label, fill=col, font=font, anchor=tk.CENTER, tags=tags)
            if a.label and len(pts) >= 2:                # (an ImageJ outline's name, in its middle)
                xs, ys = [p[0] for p in pts], [p[1] for p in pts]
                c.create_text((min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2, text=a.label, fill=col, font=ROI_LABEL_FONT, tags=tags)
        a = self.selected
        if a is not None and a in self.img.entry.annotations:
            k = self.img.entry.annotations.index(a)
            box = c.bbox(f"a{k}")
            if box and a.kind in ("text", "other", "polygon", "polyline"):
                c.create_rectangle(box[0] - 3, box[1] - 3, box[2] + 3, box[3] + 3, outline="white", dash=(3, 3), tags="ann")
            for name, (x, y) in self._handles(a):
                if name == "rotate":
                    top = self.m_to_screen(a.to_world(0, -a.half_size()[1]))
                    c.create_line(*top, x, y, fill="white", tags="ann")
                    c.create_oval(x - 5, y - 5, x + 5, y + 5, fill="white", outline="black", tags="ann")
                else:
                    c.create_rectangle(x - 4, y - 4, x + 4, y + 4, fill="white", outline="black", tags="ann")
        for g in self.group:                         # (several selected: a dashed box around each)
            if g.visible and g in self.img.entry.annotations:
                box = c.bbox(f"a{self.img.entry.annotations.index(g)}")
                if box:
                    c.create_rectangle(box[0] - 4, box[1] - 4, box[2] + 4, box[3] + 4, outline="white", dash=(3, 3), tags="ann")
        self._draw_hover_handles()
        for s in self._selection():
            if s.kind in ("polygon", "polyline"):    # (it has no handles: its own outline, not only the box, says which one it is)
                self._draw_thick(s, 4, "ann")
        self._draw_roi_over()

    def _draw_hover_handles(self):
        """The handles of the shape or line under the mouse (see _hover_handles), on the canvas being drawn: only these are drawn anew as
        the mouse moves, not every annotation."""
        c, h = self.canvas, getattr(self, "hover_ann", None)
        c.delete("annhandle")
        if not self.img or not self.show_annotations.get():
            return
        if h is not None and h is not self.selected and h.visible and h in self.img.entry.annotations:
            b = Annotation(h.attrs, h.verts)
            self._normalize_rotation(b)              # (where its handles will be once it is grabbed: see _handle_at)
            for name, (x, y) in self._handles(b):
                if name != "rotate":                 # (hollow: not selected yet)
                    c.create_rectangle(x - 4, y - 4, x + 4, y + 4, fill="", outline="white", width=2, tags=("ann", "annhandle"))

    def _draw_thick(self, a, width, tags):
        """The annotation's outline again, thicker, on the canvas being drawn."""
        pts = [self.m_to_screen(p) for p in a.points()]
        if a.kind in CLOSED and len(pts) >= 3:
            self.canvas.create_polygon(*[v for p in pts for v in p], outline=a.color, fill="", width=width, tags=tags)
        elif len(pts) >= 2:
            self.canvas.create_line(*[v for p in pts for v in p], fill=a.color, width=width, tags=tags)

    def _draw_roi_over(self):
        """The outline the mouse is on (on the image, or in the ROI Manager's list), thicker, on the canvas being drawn."""
        self.canvas.delete("annover")
        a = self.roi_over
        if a is None or not a.visible or not self.img or a not in self.img.entry.annotations or not self.show_annotations.get():
            return
        if a.kind == "text":
            box = self.canvas.bbox(f"a{self.img.entry.annotations.index(a)}")
            if box:
                self.canvas.create_rectangle(box[0] - 3, box[1] - 3, box[2] + 3, box[3] + 3, outline=a.color, width=2, tags=("ann", "annover"))
        else:
            self._draw_thick(a, 5, ("ann", "annover"))

    # --- ROIs: the manager window, and the names shown under the mouse

    def open_roi_manager(self):
        """The ROI Manager (View menu; it also opens when ImageJ ROIs are loaded): the window listing the annotations of the image on show."""
        if self.roi_manager is None:
            self.roi_manager = RoiManager(self)
        else:
            self.roi_manager.show()

    def point_at_roi(self, a, in_list=False):
        """The mouse is on annotation `a` (None: on none), on the image or (in_list) in the ROI Manager's list: drawn thicker on the image,
        and its row colored in the list."""
        if a is not self.roi_over:
            self.roi_over = a
            self._each_canvas(self._draw_roi_over)
        if self.roi_manager is not None:
            self.roi_manager.mark(a, scroll=not in_list)

    def _show_roi_tip(self, x_root, y_root):
        """The name of the outline under the mouse, beside the pointer. Outlines without a name of their own get a note only while the ROI
        Manager is open (the name it lists them by); a text says what it is already."""
        a = self.roi_over
        if a is None or a.kind == "text" or not (a.label or self.roi_manager is not None):
            self._hide_roi_tip()
            return
        if self.roi_tip is None:
            self.roi_tip = PointerTip(self.root)
        self.roi_tip.show(roi_name(self.img.entry, a), x_root, y_root)

    def _hide_roi_tip(self):
        if self.roi_tip is not None:
            self.roi_tip.hide()
            self.roi_tip = None

    def _roi_box(self, a):
        """(left, top, right, bottom) of an annotation, in image pixels."""
        e = self.img.entry
        k = 1e6 / e.ann_um
        xs, ys = zip(*[(e.width / 2 + x * k, e.height / 2 + y * k) for x, y in a.points()])
        return min(xs), min(ys), max(xs), max(ys)

    def go_to_roi(self, a, zoom=False):
        """The view moved so that annotation `a` is in it: only if its middle is off the screen; with zoom, zoomed in (or out) on it."""
        if self.img is None or a not in self.img.entry.annotations:
            return
        x0, y0, x1, y1 = self._roi_box(a)
        x, y = (x0 + x1) / 2, (y0 + y1) / 2
        left, top, right, bottom = self._view_corners()
        if not zoom and left <= x <= right and top <= y <= bottom:
            return
        self._stop_glide()
        if zoom:
            cw, ch = self.canvas_size()
            self.scale = min(0.6 * cw / max(x1 - x0, 1), 0.6 * ch / max(y1 - y0, 1), 4.0)
            self.pixel_grid = False
        self.cx, self.cy = x, y
        self.clamp_view()
        self.schedule_redraw(0)

    def _handle_at(self, sx, sy):
        """What a press at canvas point (sx, sy) grabs, whatever the tool, as (name, annotation), or None: a handle within 7 px (the
        selected annotation's, rotate included, else a corner or line end of another visible one, the one drawn last, as its handles
        would be once it is selected); else ("move", annotation) for an outline within 6 px (a text: its box), the selected one's first."""
        grab = self._handle_point_at(sx, sy)
        if grab is not None or not self.img or not self.show_annotations.get():
            return grab
        anns = self.img.entry.annotations
        for a in ([self.selected] if self.selected in anns else []) + [a for _, a in reversed(self._near(sx, sy))]:
            if a.visible and self._on_outline(a, sx, sy):
                return "move", a
        return None

    def _on_outline(self, a, sx, sy):
        """Whether canvas point (sx, sy) is within 6 px of annotation a's outline (a rectangle's edges, an ellipse's circumference, a
        line), or on a text's box."""
        if a.kind == "text":
            box = self.canvas.bbox(f"a{self.img.entry.annotations.index(a)}")
            return bool(box) and box[0] - 3 <= sx <= box[2] + 3 and box[1] - 3 <= sy <= box[3] + 3
        tol = 6 / self.scale * self.img.entry.ann_um * 1e-6          # (6 screen px, in metres)
        p = self.screen_to_m(sx, sy)
        if a.kind in ("rectangle", "ellipse"):
            ha, hb = a.half_size()
            x, y = a.to_local(*p)
            if a.kind == "rectangle":
                ox, oy = abs(x) - ha, abs(y) - hb
                d = np.hypot(max(ox, 0), max(oy, 0)) if ox > 0 or oy > 0 else -max(ox, oy)
            else:                                    # (|g| / |grad g| for g = x²/a² + y²/b² - 1: close to the true distance near it)
                g = (x / (ha or 1e-12)) ** 2 + (y / (hb or 1e-12)) ** 2 - 1
                d = abs(g) / (2 * np.hypot(x / (ha or 1e-12) ** 2, y / (hb or 1e-12) ** 2) or 1e-30)
            return d <= tol
        pts = a.outline()
        for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
            dx, dy = x1 - x0, y1 - y0
            t = min(max(((p[0] - x0) * dx + (p[1] - y0) * dy) / (dx * dx + dy * dy or 1), 0), 1)
            if np.hypot(p[0] - x0 - t * dx, p[1] - y0 - t * dy) <= tol:
                return True
        return False

    def _handle_point_at(self, sx, sy):
        """The handle within 7 px of canvas point (sx, sy), as (name, annotation), or None (see _handle_at)."""
        if not self.img or not self.show_annotations.get():
            return None
        anns = self.img.entry.annotations
        a = self.selected
        if a is not None and a in anns:
            for name, (x, y) in self._handles(a):
                if np.hypot(sx - x, sy - y) <= 7:
                    return name, a
        for _, a in reversed(self._near(sx, sy)):
            if a is self.selected or not a.visible:
                continue
            b = Annotation(a.attrs, a.verts)
            self._normalize_rotation(b)              # (a copy: selecting it normalizes it, which renames its corners)
            for name, (x, y) in self._handles(b):
                if name != "rotate" and np.hypot(sx - x, sy - y) <= 7:
                    return name, a
        return None

    def _hover_target(self, sx, sy):
        """The unselected shape or line whose handles are shown while the mouse is over it (so that they can be found and grabbed, with
        any tool), or None: a shape whose box (an ellipse's too, as its corners are its handles) is within 10 px of (sx, sy), the
        smallest of several; else a line within 10 px."""
        tol = 10 / self.scale * self.img.entry.ann_um * 1e-6
        p = self.screen_to_m(sx, sy)
        best = None
        for k, a in self._near(sx, sy):
            if a is self.selected or not a.visible or not self._handles(a):
                continue
            if a.kind in ("rectangle", "ellipse"):
                ha, hb = a.half_size()
                x, y = a.to_local(*p)
                if abs(x) <= ha + tol and abs(y) <= hb + tol:
                    best = min(best or (np.inf, 0), (ha * hb, -k))
                continue
            (x0, y0), (x1, y1) = a.points()
            dx, dy = x1 - x0, y1 - y0
            t = min(max(((p[0] - x0) * dx + (p[1] - y0) * dy) / (dx * dx + dy * dy or 1), 0), 1)
            if np.hypot(p[0] - x0 - t * dx, p[1] - y0 - t * dy) <= tol:
                best = min(best or (np.inf, 0), (0.0, -k))
        return None if best is None else self.img.entry.annotations[-best[1]]

    def _near(self, sx, sy):
        """[(index, annotation)] of those that canvas point (sx, sy) may be on: in (or within 14 px of) the box around them and their
        handles; always the selected one (its rotate handle is farther out) and texts (as large as their letters on screen). The mouse
        moves over an image with a thousand ROIs, and only these few are then looked at closely."""
        anns = self.img.entry.annotations
        kept = getattr(self, "roi_boxes", None)
        if kept is None or kept[0] is not anns or len(kept[1]) != len(anns):
            boxes = np.empty((len(anns), 4))
            for k, a in enumerate(anns):
                if a.kind in ("rectangle", "ellipse"):
                    ha, hb = a.half_size()
                    pts = [a.to_world(x, y) for x, y in ((-ha, -hb), (ha, -hb), (ha, hb), (-ha, hb))]
                else:
                    pts = a.points() if a.kind != "text" else []
                boxes[k] = ((min(p[0] for p in pts), min(p[1] for p in pts), max(p[0] for p in pts), max(p[1] for p in pts)) if pts
                            else (-np.inf, -np.inf, np.inf, np.inf))
            kept = self.roi_boxes = (anns, boxes)
        b, tol = kept[1], 14 / self.scale * self.img.entry.ann_um * 1e-6
        x, y = self.screen_to_m(sx, sy)
        found = np.nonzero((b[:, 0] <= x + tol) & (b[:, 2] >= x - tol) & (b[:, 1] <= y + tol) & (b[:, 3] >= y - tol))[0].tolist()
        out = [(k, anns[k]) for k in found]
        sel = self.selected
        if sel is not None and sel in anns and not any(a is sel for _, a in out):
            out = sorted(out + [(anns.index(sel), sel)], key=lambda ka: ka[0])
        return out

    def _hit(self, sx, sy):
        """The visible annotation at canvas point (sx, sy), or None: the smallest one containing it (shapes count by their inside),
        a line within 6 px, a text by its box; of several, the one drawn last (on top)."""
        tol = 6 / self.scale * self.img.entry.ann_um * 1e-6          # (6 screen px, in metres)
        p = self.screen_to_m(sx, sy)
        best = None
        for k, a in self._near(sx, sy):
            if not a.visible:
                continue
            if a.kind == "text":
                box = self.canvas.bbox(f"a{k}")
                if box and box[0] - 3 <= sx <= box[2] + 3 and box[1] - 3 <= sy <= box[3] + 3:
                    best = min(best or (np.inf, None), (0.0, -k))
                continue
            if a.kind in ("rectangle", "ellipse"):
                ha, hb = a.half_size()
                x, y = a.to_local(*p)
                inside = ((abs(x) <= ha + tol and abs(y) <= hb + tol) if a.kind == "rectangle"
                          else (x / (ha + tol)) ** 2 + (y / (hb + tol)) ** 2 <= 1)
                if inside:
                    best = min(best or (np.inf, None), (ha * hb, -k))
                continue
            pts = a.outline()
            if a.kind == "polygon":
                inside, area = polygon_holds(pts, p)
                if inside:
                    best = min(best or (np.inf, None), (area / 4, -k))        # (a quarter, as the shapes' ha * hb)
                    continue
            for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
                dx, dy = x1 - x0, y1 - y0
                t = min(max(((p[0] - x0) * dx + (p[1] - y0) * dy) / (dx * dx + dy * dy or 1), 0), 1)
                if np.hypot(p[0] - x0 - t * dx, p[1] - y0 - t * dy) <= tol:
                    best = min(best or (np.inf, None), (0.0, -k))
                    break
        return None if best is None else self.img.entry.annotations[-best[1]]

    def _full_res_gone(self, need):
        """Zoomed in past the pyramid, and the full-resolution files of this plane's channels in `need` aren't there (only the
        metadata and pyramid were copied?): said in the status line. Asked of the disk once per plane while the image is open."""
        img = self.img
        gone = img.__dict__.setdefault("gone", {})
        key = (self.z, tuple(need))
        if key not in gone:
            gone[key] = any(not os.path.exists(f) for c in need for f in img.files_of(self.z, c)) or any(
                len(img.files_of(self.z, c)) < len(img.layers(self.z)) for c in need)
        if gone[key]:
            if not self._sharp_read_running():      # (one still being read keeps its hourglass: see not_now)
                self.detail_pending = False
            self._update_cursor()
            fin = img.usable_at_most(max(img.entry.width, img.entry.height) / 2 - 2)
            self.status.config(text=f"{img.entry.name}: its full-resolution image is missing; zoomed in, "
                                    + (f"the pyramid's sharpest copy ({_resolution_text(fin[1])}) is shown" if fin else "the preview is shown enlarged"))
        return gone[key]

    def _full_res_allowed(self):
        """Zoomed in past the pyramid: the full-resolution files are needed. If some are large and online-only (see needs_asking_all):
          - being downloaded already (or waiting to be): it goes to the front of the queue, and the sharp view is drawn when it is in;
          - else ask, once per image while the viewer runs (one question at a time: redraws while it is open don't ask again).
            Download (this section, or all) queues the download; Cancel is remembered: the view stays at the pyramid's sharpness
            (right-click on the section still downloads it)."""
        if self.full_res_ok is True:
            return True
        e = self.img.entry
        plane = {f for c in range(len(e.channels)) for f in self.img.files_of(self.z, c)}
        ask = [f for f in plane if is_online_only(f)] if needs_asking_all(plane) else []
        if not ask:
            return True
        item = next((i for i, x in self.entries.items() if x is e), None)

        def not_now(note):
            # (a sharper view read before, e.g. as the image opened, may still be on its way: it keeps its hourglass and "Loading a
            # sharper view..." until it is in)
            if not self._sharp_read_running():
                self.detail_pending = False
            self._update_cursor()
            self.status.config(text=note)
            return False
        if item in self.download_progress:
            if item in self.download_queue and self.download_queue[0] != item:
                self.download_queue.remove(item)
                self.download_queue.insert(0, item)             # (the one being looked at comes next)
            self._set_download_wait(True)
            return not_now(f"{e.name}: downloading its full resolution from OneDrive; the sharp view follows when it is in")
        if getattr(e, "full_res_declined", False) or self._no_ask(e):
            return not_now(f"{e.name}: full resolution not downloaded (online-only; right-click it to download)")
        if self.asking_download:
            return False
        if self.on_demand and item is not None:
            st = self.on_demand_step
            opt = next((o for o in self._download_options(item) if o["step"] == st), None)
            if opt is not None and opt["state"] in ("download", "auto"):
                self.download_full_res([item], st)
                self._set_download_wait(True)
                what = "full resolution" if st is None else f"1/{st} resolution copy"
                if st is not None:
                    e.full_res_declined = True      # (stops at that copy, as when it is picked in the question)
                return not_now(f"{e.name}: downloading its {what} from OneDrive (download on demand); the sharper view follows when it is in")
            if opt is not None and st is not None:  # (that copy is on this computer already: the view stops there)
                e.full_res_declined = True
                return not_now(f"{e.name}: its 1/{st} resolution copy is shown (download on demand); right-click it for full resolution")
            # (no copy at that resolution in this section's pyramid: asked as before)
        choice = self._ask_download(item, f"Sharper views of {e.name} need files that are online-only. Pick the resolution to download:")
        if choice in ("cancel", "never"):
            e.full_res_declined = True          # (until the section is opened again: see show_entry)
            return not_now(f"{e.name}: full resolution not downloaded (online-only; right-click it to download)")
        step = choice[1]
        if step is not None:
            e.full_res_declined = True          # (a pyramid copy chosen: full resolution is asked about again when it is next opened)
            return not_now(f"{e.name}: downloading its 1/{step} resolution copy from OneDrive; the sharper view follows when it is in")
        return not_now(f"{e.name}: downloading its full resolution from OneDrive; the sharp view follows when it is in")

    def _ask_download(self, item, message):
        """The download question for a section (see ask_download), and what was picked done: the download queued (this section first,
        then the others, for "all sections"), or "don't ask again" remembered. Returns ask_download's answer."""
        e = self.entries[item]
        self.asking_download = True
        try:
            options = self._download_options(item)
            all_cache = {}

            def all_info(step):
                if step not in all_cache:
                    items = self._download_candidates(self._project_of(item), step)
                    files = [f for i in items for f in self._download_files(i, step)]
                    all_cache[step] = (len(items), sum(_size_or_0(f) for f in files), len(files))
                return all_cache[step]
            choice = ask_download(self.root, "Download from OneDrive?", message, options, self._download_estimate, all_info)
        finally:
            self.asking_download = False
        if choice == "never":
            self._set_no_ask(e, True)
        elif choice != "cancel":
            scope, step = choice
            if scope == "demand":
                self.on_demand, self.on_demand_step = True, step
                self.status.config(text="Download on demand: zooming in on any section downloads its "
                                        + ("full resolution" if step is None else f"1/{step} resolution copy")
                                        + " without asking, until the viewer is closed (right-click a section to stop)")
            items = [item] if scope in ("this", "demand") else [item] + [i for i in self._download_candidates(self._project_of(item), step) if i != item]
            self.download_full_res(items, step)     # (this one first)
        return choice

    def download_higher_res(self, item):
        """Right-click on a section: Download higher resolution images: the download question, for any of its resolutions. Asked
        for, so its "don't ask again" (if it had one) is forgotten first; zooming in asks again unless Don't ask again this
        session is picked here."""
        e = self.entries.get(item)
        if e is None or self.asking_download:
            return
        self._set_no_ask(e, False)
        choice = self._ask_download(item, f"Pick the resolution of {e.name} to download from OneDrive:")
        if choice not in ("cancel", "never") and self.img is not None and self.img.entry is e and choice[1] is not None:
            e.full_res_declined = True          # (being looked at: a pyramid copy chosen, so zooming in doesn't ask about full resolution now)

    def _no_ask_key(self, entry):
        files = entry.all_files()
        return os.path.normcase(files[0]) if files else None

    def _no_ask(self, entry):
        """The user said not to ask again about downloading this section ("Don't ask again this session": until the viewer closes)."""
        return self._no_ask_key(entry) in self.no_download_ask

    def _set_no_ask(self, entry, on):
        key = self._no_ask_key(entry)
        self.no_download_ask.discard(key)
        if on and key:
            self.no_download_ask.add(key)

    def stop_on_demand(self):
        self.on_demand = False
        self.status.config(text="Download on demand is off: zooming in asks before downloading again")

    def _download_files(self, item, step):
        """The online-only files to download for a section: its full resolution's (step None), or its pyramid's 1/step copy's."""
        e = self.entries.get(item)
        if e is None:
            return []
        if step is None:
            return e.online_only_files()
        level = next((lv for st, lv in pyramid_levels(e) if st == step), None)
        return [] if level is None else [f for f in sorted(set(f for f in level.files.values() if f)) if is_online_only(f)]

    def _download_candidates(self, pid, step):
        """The project's sections with something to download at this resolution, not queued or downloading already."""
        return [i for i in self._entries_of(pid) if i not in self.download_progress and (step is not None or i in self.item_cloud)
                and self._download_files(i, step)]

    def _download_options(self, item):
        """The resolutions sharper than the preview that the download question lists (see ask_download): full resolution, then
        each pyramid copy sharper than the preview's."""
        e = self.entries[item]
        full = sorted(set(f for f in e.all_files() if f))
        state, nbytes, nfiles = files_state(full)           # (each file looked at once: see cloud_state)
        opts = [{"label": "Full resolution", "step": None, "bytes": nbytes, "files": nfiles, "state": state,
                 "total": sum(_size_or_0(f) for f in full) or e.full_bytes or 0}]
        img = self.img if self.img is not None and self.img.entry is e else OpenImage(e)        # (reads only small .xlif files)
        top = img.pyramid[1] if img.pyramid else None
        for st, level in pyramid_levels(e):
            if top is not None and st >= top:
                break
            files = sorted(set(f for f in level.files.values() if f))
            state, nbytes, nfiles = files_state(files)
            opts.append({"label": f"1/{st} resolution", "step": st, "bytes": nbytes, "files": nfiles or len(files), "state": state,
                         "total": sum(_size_or_0(f) for f in files)})
        return opts

    def _download_estimate(self, nbytes, nfiles):
        """(seconds, where the speed comes from) for downloading nbytes in nfiles files from OneDrive, or (None, None) if no speed
        has been measured (lately: SPEED_TEST_DAYS). From the OneDrive downloads timed lately (each file's wait before its first bytes,
        and the rate after: their middle values), else from the internet speed test (see measure_internet_speed)."""
        sp = self.settings.get("download_speed") or {}
        now = time.time()
        recent = [m for m in sp.get("onedrive", []) if now - m.get("when", 0) < SPEED_TEST_DAYS * 86400 and m.get("rate")]
        if recent:
            mid = lambda xs: sorted(xs)[len(xs) // 2]
            rate, wait, where = mid([m["rate"] for m in recent]), mid([m["latency"] for m in recent]), "from your recent OneDrive downloads"
        else:
            m = sp.get("internet")
            if not m or now - m.get("when", 0) >= SPEED_TEST_DAYS * 86400 or not m.get("rate"):
                return None, None
            rate, wait, where = m["rate"], m["latency"], f"from an internet speed test ({m['rate'] * 8 / 1e6:.0f} Mbit/s)"
        return max(1, nfiles) * wait + nbytes / rate, where

    def _maybe_test_speed(self):
        """Measure the download speed (see measure_internet_speed) in the background, if it hasn't been lately: the download
        question's first estimates (OneDrive downloads, once timed, are used instead)."""
        m = (self.settings.get("download_speed") or {}).get("internet")
        if self.speed_testing or (m and time.time() - m.get("when", 0) < SPEED_TEST_DAYS * 86400):
            return
        self.speed_testing = True

        def work():
            try:
                found = measure_internet_speed()
            except Exception:
                found = None            # (offline, blocked, ...: tried again when the next project with online-only files opens)
            self.results.put(("internet_speed", None, found))
        threading.Thread(target=work, daemon=True).start()

    def _speed_measured(self, kind, m):
        """A download speed measured: the internet speed test's, or a OneDrive download's (the latest SPEED_KEEP kept)."""
        sp = dict(self.settings.get("download_speed") or {})
        if kind == "internet":
            self.speed_testing = False
            if m is None:
                return
            sp["internet"] = m
        else:
            sp["onedrive"] = (list(sp.get("onedrive", [])) + [m])[-SPEED_KEEP:]
        self.settings["download_speed"] = sp
        self._save_settings()

    def _update_cursor(self):
        """The pointer over the image: an hourglass while an image loads or a sharper view of it is read, a hand over an annotation's
        handle and the move arrows over its outline (they can be grabbed, whatever the tool), else the tool's."""
        busy = self.loading or getattr(self, "detail_pending", False)
        tool = self.analysis.call("cursor") if hasattr(self, "analysis") else None
        for c in self.canvases:
            over = getattr(self, "over_handle", None)
            c.configure(cursor="watch" if busy else tool if tool else "hand2" if over == "handle" else "fleur" if over == "move" or self.tool is None
                        else "arrow" if self.tool == "select" else "crosshair")
        self._hires_note_timer()

    def _hires_note_timer(self):
        """While a sharper view is read (after the image itself has loaded): "Loading full resolution..." over the image once it
        has taken HIRES_NOTE_DELAY (a short wait needs no words: the hourglass says enough); gone when it is in."""
        waiting = getattr(self, "detail_pending", False) and not self.loading
        if not self.loading:
            # (the background loader and the thumbnails wait meanwhile, mid-file if need be: on a network drive they would share
            # the connection with it; see thumbs_go)
            if waiting:
                self.thumbs_go.clear()
            else:
                self.thumbs_go.set()
        job = getattr(self, "hires_job", None)
        if waiting and job is None and not getattr(self, "hires_note", False):
            self.hires_job = self.root.after(int(HIRES_NOTE_DELAY * 1000), self._show_hires_note)
        elif not waiting:
            if job is not None:
                self.root.after_cancel(job)
                self.hires_job = None
            if getattr(self, "hires_note", False):
                self.hires_note = False
                self._each_canvas(lambda: self.canvas.delete("hiresnote"))

    def _show_hires_note(self):
        self.hires_job = None
        if getattr(self, "detail_pending", False) and not self.loading and self.img is not None:
            self.hires_note = True
            self._each_canvas(self._draw_hires_note_here)

    def _download_note(self):
        """While the view shown needs the section's full resolution and that is still downloading from OneDrive (download on
        demand, or asked for): "Loading full resolution... downloading, 42%"; else ""."""
        if not getattr(self, "download_wait", False) or self.img is None:
            return ""
        item = self._item_of(self.img.entry)
        if item not in self.download_progress:
            return ""
        p = self.download_progress[item]
        step = (self.download_what.get(item) or (None, None))[1]
        what = "full resolution" if step is None else f"a 1/{step} resolution copy"
        return f"Loading {what}...\n" + ("waiting to download" if p == "waiting" else f"downloading from OneDrive, {p}%")

    def _set_download_wait(self, on):
        """The view shown waits (or no longer) on its section's download: the banner over it (see _download_note)."""
        if bool(getattr(self, "download_wait", False)) != on:
            self.download_wait = on
            self._each_canvas(self._draw_download_note_here)
            self._each_canvas(self._draw_hires_note_here)

    def _draw_download_note_here(self):
        """The banner in the middle of the canvas (of each panel, channels separated)."""
        c = self.canvas
        c.delete("dlnote")
        text = self._download_note()
        if not text:
            return
        cw, ch = self.screen_size()
        t = c.create_text(cw / 2, ch / 2, text=text, fill="#e0e0e0", font=("Segoe UI", 16), justify=tk.CENTER, tags="dlnote")
        x0, y0, x1, y1 = c.bbox(t)
        c.tag_lower(c.create_rectangle(x0 - 14, y0 - 8, x1 + 14, y1 + 8, fill="#202020", outline="#606060", tags="dlnote"), t)

    def _draw_hires_note_here(self):
        c = self.canvas
        c.delete("hiresnote")
        if not getattr(self, "hires_note", False) or self._download_note():
            return                                      # (waiting on a download: its banner says it, in the same place)
        if self.glide is not None and "view" in self.glide:
            return                                      # (on its way to another place, see travel_to: it would be in the way)
        cw, ch = self.screen_size()
        done = getattr(self, "hires_progress", None)
        text = getattr(self, "hires_label", "Loading full resolution...") + (f" {int(100 * done)}%" if done else "")
        t = c.create_text(cw / 2, ch / 2, text=text, fill="#e0e0e0", font=("Segoe UI", 16),
                          tags="hiresnote")
        x0, y0, x1, y1 = c.bbox(t)
        c.tag_lower(c.create_rectangle(x0 - 14, y0 - 8, x1 + 14, y1 + 8, fill="#202020", outline="#606060", tags="hiresnote"), t)

    @property
    def selected(self):
        """The one annotation selected (its handles shown), or None (none, or several: self.group). Setting it empties self.group."""
        return getattr(self, "_selected", None)

    @selected.setter
    def selected(self, a):
        self._selected, self.group = a, []

    def _selection(self):
        """The annotations selected on the image shown: the group, or the one."""
        anns = self.img.entry.annotations if self.img else []
        if self.group:
            return [a for a in self.group if a in anns]
        return [self.selected] if self.selected is not None and self.selected in anns else []

    def _set_selection(self, chosen):
        """Select these annotations: one gets its handles (self.selected), several are a group (self.group)."""
        anns = self.img.entry.annotations if self.img else []
        chosen = [a for a in dict.fromkeys(chosen) if a in anns]
        if len(chosen) == 1:
            if chosen[0] is not self.selected:
                self._normalize_rotation(chosen[0])
            self.selected = chosen[0]
        else:
            self.selected = None
            self.group = chosen

    def _in_box(self, c, x0, y0, x1, y1):
        """The visible annotations wholly inside the box (x0, y0)-(x1, y1) on canvas c: a shape's or line's outline, a text's box."""
        x0, x1, y0, y1 = min(x0, x1), max(x0, x1), min(y0, y1), max(y0, y1)
        out = []
        for k, a in enumerate(self.img.entry.annotations):
            if not a.visible:
                continue
            if a.kind == "text":
                box = c.bbox(f"a{k}")
                pts = [(box[0], box[1]), (box[2], box[3])] if box else []
            else:
                pts = [self.m_to_screen(p) for p in a.points()]
            if pts and all(x0 <= x <= x1 and y0 <= y <= y1 for x, y in pts):
                out.append(a)
        return out

    def set_tool(self, tool):
        """Choose a tool (None: none, dragging moves the view). It stays chosen for one annotation after another (its button again, or
        Escape, to go back to none). The Analysis panel's tool, if one was chosen, is put away."""
        self.analysis.call("tool_off", all=True)
        self.tool = tool
        for name, b in self.tool_buttons.items():
            on = name == tool
            style_toggle(b, on)
        self._update_cursor()
        self._show_color()
        if tool is not None and not self.show_annotations.get():
            self.show_annotations.set(True)
            self.on_annotations_toggle()

    def _did(self, kind, data):
        """A change was made (or is about to be), which Undo can take back: see self.history. What was undone before can't be redone now."""
        if self.step_group is not None:         # (one of several, undone together: see _one_step)
            self.step_group.append((kind, data))
            return
        self.history = self.history[-199:] + [(kind, data)]
        self.redone_before, self.redone = self.redone, []

    def _remember(self):
        """Keep the image's annotations as they are now, for Undo (which goes back through annotation and colour-map changes alike,
        the newest first: see undo_annotation)."""
        e = self.img.entry
        e.undo = getattr(e, "undo", [])[-49:] + [[Annotation(a.attrs, a.verts) for a in e.annotations]]
        self._did("ann", e)

    def _forget_remember(self, e):
        """A change that _remember() prepared for didn't happen after all."""
        e.undo.pop()
        if self.history and self.history[-1] == ("ann", e):
            self.history.pop()
            self.redone = self.redone_before

    def _changed(self):
        e = self.img.entry
        if not e.annotations_changed:
            e.annotations_changed = True
            self._label_item(next((i for i, x in self.entries.items() if x is e), None))
        self._update_annotations_check()
        self._draw_annotations()

    def _normalize_rotation(self, a):
        """LAS X stores upright shapes with a rotation of 90/180/270 and their sizes swapped. Before such a shape is resized, its rotation
        is folded into its vertices, so that its handles sit where they look like they should."""
        r = a.rotation % 360
        if a.kind in ("rectangle", "ellipse") and r and abs(r - round(r / 90) * 90) < 1e-6:
            world = [(x, y) for x, y in (a.to_world(*v) for v in a.local())]
            cx, cy = a.center
            a.set_pose(a.center, 0)
            a.set_local([(x - cx, y - cy) for x, y in world])
            ha, hb = a.half_size()
            a.set_half_size(ha, hb)

    def ann_press(self, event):
        """A press on the image, when annotations are shown: grabs a handle or outline under the mouse and starts moving it (with any
        tool: see _handle_at), else
        starts drawing (with a drawing tool), or selects an annotation and starts moving it (Select). True if it was taken (else the
        press pans the view)."""
        if not self.img or not self.img.entry.ann_um or not self.show_annotations.get():
            return False
        if self.tool == "measure" and not self.img.entry.pixel_um:
            self.status.config(text=f"{self.img.entry.name} has no pixel size, so nothing can be measured on it (in ImageJ: Image > Properties)")
            return True
        p = self.screen_to_m(event.x, event.y)
        shift = bool(event.state & 0x0001) and self.tool in (None, "select")
        grab = self._handle_at(event.x, event.y)
        if grab is not None and shift:               # (Shift+click on one: added to the selection, or taken out of it)
            sel = self._selection()
            self._set_selection([x for x in sel if x is not grab[1]] if grab[1] in sel else sel + [grab[1]])
            self._draw_annotations()
            return True
        if grab is not None and grab[0] == "move" and grab[1] in self.group:
            return self._start_group_move(p)
        if grab is not None:                         # (whatever the tool: a handle is grabbed, not drawn from)
            name, a = grab
            if a is not self.selected:
                self._normalize_rotation(a)
                self.selected = a
            self._remember()
            self.ann_drag = (name, p, Annotation(a.attrs, a.verts), a)
            self._draw_annotations()
            return True
        if self.tool == "text":
            answer = ask_text(self.root, "New text", "", color=self.text_color)
            text, color = answer or ("", None)
            if text:
                self.text_color = color                 # (the next text's color too)
                self._remember()
                a = Annotation.new("text", color, p, [], text=text)
                self.img.entry.annotations.append(a)
                self.selected = a
                self._changed()
            return True
        if self.tool in ("rectangle", "ellipse") + TWO_POINT:
            self._remember()
            verts = [(0.0, 0.0), (0.0, 0.0)] if self.tool in TWO_POINT else []
            a = Annotation.new(self.tool, self.ann_color, p, verts)
            if self.tool not in TWO_POINT:
                a.set_half_size(0, 0)
            self.img.entry.annotations.append(a)
            self.selected = a
            self.ann_drag = ("draw", p, a)
            return True
        if self.tool is None:                    # (no tool: the view moves, unless an outline or handle was grabbed above)
            return False
        hit = self._hit(event.x, event.y)
        if shift and hit is not None:
            sel = self._selection()
            self._set_selection([x for x in sel if x is not hit] if hit in sel else sel + [hit])
            self._draw_annotations()
            return True
        if hit is not None and hit in self.group:
            return self._start_group_move(p)
        if hit is None:                          # (Select on nothing: a box is dragged, to select what is inside it)
            self.ann_drag = ("box", (event.x, event.y), event.widget, self._selection() if shift else [])
            if not shift:
                self.selected = None
                self._draw_annotations()
            return True
        if hit is not self.selected:
            self._normalize_rotation(hit)        # (same shape on screen; its handles then sit on its own corners and top)
        self.selected = hit
        self._draw_annotations()
        self._remember()
        self.ann_drag = ("move", p, Annotation(hit.attrs, hit.verts), hit)
        return True

    def _start_group_move(self, p):
        """Start moving the selected group (a press on one of them at p, in metres)."""
        self._remember()
        self.ann_drag = ("group", p, [Annotation(a.attrs, a.verts) for a in self.group], list(self.group))
        return True

    def ann_motion(self, event):
        mode, p0 = self.ann_drag[0], self.ann_drag[1]
        if mode == "box":
            (x0, y0), c = p0, self.ann_drag[2]
            c.delete("selbox")
            c.create_rectangle(x0, y0, event.x, event.y, outline="white", dash=(4, 4), tags="selbox")
            return
        p = self.screen_to_m(event.x, event.y)
        if mode == "group":
            for orig, a in zip(self.ann_drag[2], self.ann_drag[3]):
                a.set_pose((orig.center[0] + p[0] - p0[0], orig.center[1] + p[1] - p0[1]))
        elif mode == "draw":
            a = self.ann_drag[2]
            if a.kind in TWO_POINT:
                a.set_pose(((p0[0] + p[0]) / 2, (p0[1] + p[1]) / 2), 0)
                a.set_local([((p0[0] - p[0]) / 2, (p0[1] - p[1]) / 2), ((p[0] - p0[0]) / 2, (p[1] - p0[1]) / 2)])
            else:
                a.set_pose(((p0[0] + p[0]) / 2, (p0[1] + p[1]) / 2), 0)
                a.set_half_size(abs(p[0] - p0[0]) / 2, abs(p[1] - p0[1]) / 2)
        else:
            orig, a = self.ann_drag[2], self.ann_drag[3]
            if mode == "move":
                a.set_pose((orig.center[0] + p[0] - p0[0], orig.center[1] + p[1] - p0[1]))
            elif mode == "rotate":                  # the handle points the shape's top edge at the mouse
                dx, dy = p[0] - orig.center[0], p[1] - orig.center[1]
                a.set_pose(orig.center, np.degrees(np.arctan2(dx, -dy)))
            elif mode[0] == "end":                  # a line's end: the other end stays
                i = mode[1]
                ends = orig.points()
                ends[i] = p
                (x0, y0), (x1, y1) = ends
                a.set_pose(((x0 + x1) / 2, (y0 + y1) / 2), 0)
                a.set_local([((x0 - x1) / 2, (y0 - y1) / 2), ((x1 - x0) / 2, (y1 - y0) / 2)])
            else:                                   # a corner of a rectangle/ellipse: the opposite corner stays
                sx, sy = mode
                ha, hb = orig.half_size()
                ox, oy = -sx * ha, -sy * hb
                lx, ly = orig.to_local(*p)
                a.set_pose(orig.to_world((lx + ox) / 2, (ly + oy) / 2))
                a.set_half_size(abs(lx - ox) / 2, abs(ly - oy) / 2)
        self._draw_annotations()

    def ann_release(self, event):
        mode = self.ann_drag[0]
        if mode == "box":
            _, (x0, y0), c, before = self.ann_drag
            self.ann_drag = None
            c.delete("selbox")
            inside = [] if abs(event.x - x0) < 4 and abs(event.y - y0) < 4 else self._in_box(c, x0, y0, event.x, event.y)
            self._set_selection(before + [a for a in inside if a not in before])
            self._draw_annotations()
            return
        if mode == "group":
            origs, anns = self.ann_drag[2], self.ann_drag[3]
            self.ann_drag = None
            if all(o.attrs == a.attrs and o.verts == a.verts for o, a in zip(origs, anns)):
                self._forget_remember(self.img.entry)       # (nothing moved)
            else:
                self._changed()
            return
        a = self.ann_drag[2] if mode == "draw" else self.ann_drag[3]
        self.ann_drag = None
        e = self.img.entry
        if mode == "draw":
            tiny = (np.hypot(*np.subtract(*a.points())) if a.kind in TWO_POINT else 2 * min(a.half_size())) * 1e6 / e.ann_um * self.scale < 4
            if tiny:                                # a click without a drag: no shape
                e.annotations.remove(a)
                self._forget_remember(e)
                self.selected = None
                self._draw_annotations()
            else:
                self._changed()
            return
        before = e.undo[-1][e.annotations.index(a)] if a in e.annotations else None
        if before is not None and before.attrs == a.attrs and before.verts == a.verts:
            self._forget_remember(e)                # (nothing moved)
        else:
            self._changed()

    def ann_double(self, event):
        """Double-click: edit a text's words; elsewhere, fit the image to the window."""
        if self.analysis.call("cursor") is not None:             # (its tool: two quick clicks are two clicks)
            self.on_press(event)
            return
        a = self._hit(event.x, event.y) if self.img and self.show_annotations.get() else None
        if a is not None and a.kind == "text":
            answer = ask_text(self.root, "Edit text", a.text, color=a.color)
            if answer is not None and answer != (a.text, a.color):
                if answer[1] != a.color:
                    self.text_color = answer[1]         # (the color picked last is the next text's)
                self._remember()
                a.text, a.color = answer
                self._changed()
            return
        self.fit()

    def delete_annotation(self, event=None):
        sel = self._selection()
        if sel:
            self._remember()
            for a in sel:
                self.img.entry.annotations.remove(a)
            self.selected = None
            self._changed()

    def undo_annotation(self, event=None):
        """Undo (Ctrl+Z): the last change, whichever image it was on: annotations, contrast, or colour maps (one section's, or all
        sections' at once). What is undone is still unsaved (Save writes the result)."""
        self._go_back(self.history, self.redone, False)

    def redo_annotation(self, event=None):
        """Redo (Ctrl+Y): the change last undone, made again; Undo then takes it back once more."""
        self._go_back(self.redone, self.history, True)

    def _go_back(self, steps, others, redo):
        """Undo (redo True: redo) the last of `steps` that still can be, and put what takes that back in turn on `others`."""
        done = "Redone" if redo else "Undone"
        while steps:
            kind, data = steps.pop()
            if kind in self.STRUCTURAL and self._save_running():
                steps.append((kind, data))
                return
            if kind == "ann":
                if redo:
                    e, annotations = data
                    e.undo = getattr(e, "undo", [])[-49:] + [e.annotations]
                    e.annotations = annotations
                    others.append(("ann", e))
                else:
                    e = data
                    if not getattr(e, "undo", None):
                        continue
                    others.append(("ann", (e, e.annotations)))
                    e.annotations = e.undo.pop()
                e.annotations_changed = True
                if self.img is not None and self.img.entry is e:
                    self.selected = None
                    self._changed()
                else:
                    self._label_item(self._item_of(e))
                    self._update_annotations_check()
                self.status.config(text=f"{done}: an annotation change on {e.name}")
                return
            if kind == "analysis":                               # (the Analysis panel's: what, and how to undo and redo it)
                e, what, back, again = data
                if not (again if redo else back)():
                    continue
                others.append((kind, data))
                self.status.config(text=f"{done}: {what} on {e.name}")
                return
            if kind == "move":
                item, parent, index, names = data            # (names: [before, after], when it was given another there)
                obj = self.entries.get(item) or self.folders.get(item)
                if not (self.tree.exists(item) and self.tree.exists(parent)) or obj is None:
                    continue
                crossed = self._project_of(item) != self._project_of(parent)
                others.append((kind, (item, self.tree.parent(item), self.tree.index(item), names and names[::-1])))
                self._place(item, parent, index)
                if names and obj.name == names[1]:
                    obj.name = names[0]
                    self._label_item(item)
                self._structure_changed(members=crossed)
                self.tree.see(item)
                self.status.config(text=f"{done}: moving {(self.entries.get(item) or self.folders.get(item)).name}")
                return
            if kind == "several":                                # (sections dragged, or deleted, together)
                kinds = {k for k, _ in data}
                back, data = [], list(data)
                self.structure_held = []
                try:
                    while data:
                        self._go_back(data, back, redo)
                finally:
                    held, self.structure_held = self.structure_held, None
                if not back:
                    continue
                self._structure_changed(members=any(held))
                others.append((kind, back))
                here = [d[0] for k, d in back if k == "delete" and self.tree.exists(d[0]) and d[0] in self.entries]
                if here:                        # (deleted, and back again: selected as they were)
                    self.tree.selection_set(*here)
                what = "deleting" if "delete" in kinds else "dragging" if "move" in kinds else "the change to"
                n = sum(k != "range" for k, _ in back)          # (levels: equalized as they were dragged in)
                self.status.config(text=f"{done}: {what} {n} section{'s' * (n != 1)}")
                return
            if kind == "copied":                                 # (a copy not saved yet: put in the list, or deleted from it)
                item, e, parent, index = data
                if self.entries.get(item) is e:
                    others.append((kind, self._remove_copy(item)))
                    self.status.config(text=f"{done}: the copy of {e.saved_name} is out of the list again")
                    return
                if not (self.tree.exists(item) and self.tree.exists(parent)):
                    continue
                self._put_copy(item, e, parent, index)
                others.append((kind, data))
                self.tree.see(item)
                self.status.config(text=f"{done}: {e.name} is in the list again")
                return
            if kind == "delete":
                item, e, parent, index = data
                if redo:
                    if self.entries.get(item) is not e:
                        continue
                    others.append((kind, self._take_out(item)))
                    self.status.config(text=f"Redone: deleting {e.name}: not saved yet (Save moves its files to the Recycle Bin)")
                    return
                if item not in self.deleted or not self.tree.exists(parent):
                    continue
                others.append((kind, data))
                del self.deleted[item]
                self.entries[item] = e
                self._place(item, parent, index)
                self._structure_changed(members=True)
                self.tree.selection_set(item)
                self.tree.see(item)
                self.status.config(text=f"Undone: deleting {e.name}")
                return
            if kind == "range":
                others.append((kind, [(e, i, e.channels[i].black, e.channels[i].white) for e, i, _, _ in data]))
                for e, i, lo, hi in reversed(data):
                    e.channels[i].black, e.channels[i].white = lo, hi
                    if self.img is not None and self.img.entry is e and i < len(self.ch_widgets):
                        self.ch_widgets[i][1].set(lo, hi)
                        self.ch_settings[i]["lo"], self.ch_settings[i]["hi"] = lo, hi
                self.contrast_step = None
                self.schedule_redraw()
                self._contrast_settled({e for e, _, _, _ in data})
                self.status.config(text=f"{done}: contrast change on {data[0][0].name}")
                return
            if kind == "chname":
                now = [(e, i, e.channels[i].name) for e, i, _ in data]
                others.append((kind, now))
                for e, i, old in data:
                    e.channels[i].name = old
                self._channel_names_changed({e for e, _, _ in data})
                self.status.config(text=f"{done}: renaming channel {(now if redo else data)[0][2]!r} in {len({e for e, _, _ in data})} section(s)")
                return
            if kind == "lut":
                others.append((kind, [(e, i, e.channels[i].lut) for e, i, _ in data]))
                for e, i, old in data:
                    e.channels[i].lut = old
                self._luts_changed({e for e, _, _ in data})
                names = sorted({e.name for e, _, _ in data})
                self.status.config(text=f"{done}: color map change on {names[0]}" + (f" and {len(names) - 1} more" if len(names) > 1 else ""))
                return
        self.status.config(text=f"Nothing to {'redo' if redo else 'undo'}")

    def _item_of(self, entry):
        return next((i for i, x in self.entries.items() if x is entry), None)

    def _luts_changed(self, changed):
        """After colour maps of these images changed (picked, or undone): the image on screen and its channel controls, the list's
        "unsaved" marks, Save, and their thumbnails."""
        if self.img is not None and self.img.entry in changed:
            self._build_channel_controls()         # (their colors, and names: above the swatches, in the tips)
            self.redraw()
        items = [self._item_of(e) for e in changed]
        for item in items:
            self._label_item(item)
        self._update_annotations_check()
        self._refresh_thumbnails(items)

    def _refresh_thumbnails(self, items):
        """Make these images' thumbnails again (their colour maps or contrast changed), in the background; the slide's picture above
        the list too, if it is one of them."""
        ov = getattr(self, "slide_entry", None)
        if ov is not None and self.slide.winfo_manager() and any(self.entries.get(i) is ov for i in items):
            self.slide_gen += 1                 # (a picture still being made with the old contrast is dropped)
            self._make_slide_picture()
        if self.thumbs_started:
            gen, mask = self.thumb_gen, self.thumb_mask

            def work():
                for item in items:
                    if item is not None and gen == self.thumb_gen:
                        entry = self.entries.get(item)
                        if entry is None or self._thumb_shown(entry) != self._thumb_shown(entry, mask):
                            continue            # (its channels were switched since: a newer refresh makes it)
                        try:
                            image, state = make_thumbnail(entry, preview=self._preview_arrays(entry), shown=self._thumb_shown(entry, mask))
                        except Exception:
                            image, state = None, "none"
                        self.results.put(("thumb", gen, (item, image, state)))
            threading.Thread(target=work, daemon=True).start()

    def _color_is_text(self):
        """The color button stands for text's color (with Text chosen, or a text selected), else for shapes' and lines'."""
        group = getattr(self, "group", None)
        if group:
            return all(a.kind == "text" for a in group)
        a = getattr(self, "selected", None)
        return self.tool == "text" or (self.tool in (None, "select") and a is not None and a.kind == "text")

    def _show_color(self):
        color = self.text_color if self._color_is_text() else self.ann_color
        if self.color_button.cget("bg") != color:
            self.color_button.configure(bg=color, activebackground=color)

    def choose_color(self):
        from tkinter import colorchooser
        text = self._color_is_text()
        _, color = colorchooser.askcolor(color=self.text_color if text else self.ann_color, parent=self.root,
                                         title="Text color" if text else "Annotation color")
        if not color:
            return
        if text:
            self.text_color = color
        else:
            self.ann_color = color
        self._show_color()
        if self.group and self._selection():         # (several selected: all of them take it)
            self._remember()
            for a in self._selection():
                a.color = color
            self._changed()
            return
        a = self.selected
        if self.img and a in self.img.entry.annotations and (a.kind == "text") == text:
            self._remember()
            a.color = color
            self._changed()

    def _mark_saved(self, e):
        """Everything of this image as it is now is what its file (or a .vsi's sidecar) has."""
        e.annotations_changed = False
        e.saved_name = e.name
        e.saved_flipped, e.saved_rotated = e.flipped, e.rotated
        self._set_flip_note(e, None)
        self._set_flip_note(e, None, "rotated")
        for c in e.channels:
            c.saved_lut, c.saved_name = c.lut, c.name
            c.saved_black, c.saved_white = c.black, c.white

    def _linked_projects(self, pids):
        """`pids` and every project linked to them by an image dragged between projects (both ends are saved together: each one's
        list refers to it)."""
        only = set(pids)
        while True:
            more = {p for i, home in self.home.items() if self.tree.exists(i) and (pid := self._project_of(i)) != home
                    and {pid, home} & only for p in (pid, home) if p in self.projects} - only
            if not more:
                return only
            only |= more

    def _busy_file_jobs(self):
        """The background jobs that may hold image files open for a long while (minutes): [(what, how to stop it)]."""
        jobs = []
        if self.download_thread is not None or self.download_queue:
            jobs.append(("a download of full resolution from OneDrive (the file being downloaded finishes first)", self.stop_downloads))
        if getattr(self, "export_job", None) is not None:
            jobs.append(("an export (what it has written is deleted)", self.export_job.set))
        if self.pyramid_job is not None:
            jobs.append(("making pyramids (what it has written is taken back)", self.pyramid_job.cancel.set))
        if self.check_job not in (None, True):
            jobs.append(("checking pyramids", self.check_job.cancel.set))
        if self.subtract_job is not None:
            jobs.append(("adding a channel (the sections finished so far keep it)" if isinstance(self.subtract_job, channel_subtract.Job) else
                         "freeing disk space from added channels (those done so far stay so)", self.subtract_job.cancel.set))
        return jobs + [(what, stop) for what, stop, reads in self.analysis.jobs() if reads]

    def _files_free_for_moving(self):
        """Before Save moves or renames files on disk (a rename with "Also rename the files and folders on disk", dragged images,
        deleted ones): a file another job is reading can't be renamed on Windows. The quick readers (the image on screen, previews,
        thumbnails) are stopped by Save itself, and a rename that finds a file still in use waits a little (see carry_out); these
        longer jobs are asked about: True once none is left (stopped, and waited for), False to save nothing for now."""
        jobs = self._busy_file_jobs()
        if not jobs:
            return True
        what = "\n".join(f"• {w[0].upper()}{w[1:]}" for w, _ in jobs)
        if ask_choice(self.root, "Files in use",
                      f"Saving renames or moves files on disk, which can't be done while they are being read by:\n\n{what}\n\n"
                      "Stop that, then save? (Nothing is saved until it has stopped.)",
                      [("Stop it, then save", "stop"), ("Cancel", None)]) != "stop":
            self.status.config(text="Not saved: files are in use (try again when the download, export or pyramids are done)")
            return False
        for _, stop in jobs:
            stop()
        dlg = tk.Toplevel(self.root)
        dlg.title("Waiting")
        dlg.transient(self.root)
        dlg.resizable(False, False)
        body = ttk.Frame(dlg, padding=14)
        body.pack(fill=tk.BOTH, expand=True)
        label = ttk.Label(body, text="Waiting for it to stop ...", width=56)
        label.pack(anchor=tk.W)
        outcome = tk.StringVar(dlg, "")
        ttk.Button(body, text="Cancel (save nothing)", command=lambda: outcome.set("cancel")).pack(side=tk.RIGHT, pady=(10, 0))
        dlg.protocol("WM_DELETE_WINDOW", lambda: outcome.set("cancel"))
        dlg.geometry(f"+{self.root.winfo_rootx() + 220}+{self.root.winfo_rooty() + 160}")
        self.files_wait_dialog = dlg            # (for tests)
        started = time.monotonic()

        def poll():
            if outcome.get():
                return
            left = self._busy_file_jobs()
            if not left:
                outcome.set("done")
                return
            seconds = int(time.monotonic() - started)
            label.configure(text=f"Waiting for {left[0][0].split(' (')[0]} to stop ...   ({seconds // 60}:{seconds % 60:02d})")
            dlg.after(200, poll)
        poll()
        if not outcome.get():
            dlg.wait_variable(outcome)
        result = outcome.get()
        dlg.destroy()
        self.files_wait_dialog = None
        if result != "done":
            self.status.config(text="Not saved: files are in use")
        return result == "done"

    def save_annotations(self, pids=None, closing=(), confirmed=False, behind=False):
        """The Save all button (or, with `pids`, "Save project" in a project's right-click menu, or closing a project: just those
        projects, and any linked to them, see _linked_projects): write every change not saved yet into LAS X's files (only ever when it
        is clicked): edited annotations, color
        maps, contrast and flips (into each image's .xlif) and renames (the Name in the .xlif / .xlcf; with "Also rename the files and folders on disk" in Settings,
        the files and folders too, see plan_disk_rename), the list's order (dragged, deleted: see _save_structure). Each changed file is
        backed up first (BACKUP_SUFFIX). Projects whose files changed are read again, except those in `closing` (just closed).
        confirmed: what is written need not be confirmed but for images moved to another project.
        behind: files to copy are copied while the viewer goes on being used (see _copy_behind); else this returns when all is done."""
        if self._save_running("Save changes"):
            return
        only = self._linked_projects(self.projects if pids is None else pids)
        items = [(i, o) for i, o in list(self.entries.items()) + list(self.folders.items())
                 + [(pid, p.get("root")) for pid, p in self.projects.items()]
                 if o is not None and o.unsaved and (i if i in self.projects else self._project_of(i)) in only]
        deleted = {i: e for i, e in self.deleted.items() if self.home.get(i) in only}
        if not items and not deleted:
            return
        everything = items                              # (cells are written apart, into files of their own: see _save_cells)
        items = [(i, o) for i, o in items if not isinstance(o, ImageEntry) or o.unsaved_edits]
        if not items and not deleted:
            self._save_cells(only)
            for item, _ in everything:
                self._label_item(item)
            self._update_annotations_check()
            return
        # A .vsi's sections: all their edits go into its sidecar at once (see write_vsi_edits); everything else into LAS X's files.
        side = [(i, o) for i, o in items if isinstance(o, ImageEntry) and o.sidecar is not None]
        items_lasx = [(i, o) for i, o in items if not (isinstance(o, ImageEntry) and o.sidecar is not None)]
        items_all, items = items, items_lasx
        names = [(i, o) for i, o in items if isinstance(o, ImageEntry) and o.channel_names_changed]
        notes = [(i, o) for i, o in items if o.annotations_changed]
        maps = [(i, o) for i, o in items if isinstance(o, ImageEntry) and o.luts_changed]
        ranges = [(i, o) for i, o in items if isinstance(o, ImageEntry) and o.contrast_changed]
        flips = [(i, o) for i, o in items if isinstance(o, ImageEntry) and o.flip_changed]
        renames = [(i, o) for i, o in items if o.name != o.saved_name]
        on_disk = bool(renames) and self.settings.get("rename_files", False)
        dragged = [i for i in self.entries if self.home.get(i) not in (None, self._project_of(i)) and self.home[i] in only]
        away = [self.entries[i] for i in dragged]
        to_copy = [i for i, o in self.entries.items() if o.copy_of and self._project_of(i) in only]
        came = {self.entries[i]: (self.projects[self.home[i]]["path"], self.projects[self._project_of(i)]["path"]) for i in dragged}
        came.update({self.entries[i]: (self.entries[i].copy_of[0], self.projects[self._project_of(i)]["path"]) for i in to_copy})
        reordered = any(getattr(o, "order_changed", False) for _, o in items)
        structure = reordered or bool(deleted)
        if (not self.save_warned and not confirmed) or deleted or away:
            n_del, n_away = len(deleted), len(away)
            what = ([f"the annotations of {len(notes)} image{'s' * (len(notes) != 1)}"] if notes else []) + \
                   ([f"the color maps of {len(maps)} image{'s' * (len(maps) != 1)}"] if maps else []) + \
                   ([f"the contrast of {len(ranges)} image{'s' * (len(ranges) != 1)}"] if ranges else []) + \
                   ([f"the flip or rotation of {len(flips)} image{'s' * (len(flips) != 1)}"] if flips else []) + \
                   ([f"the channel names of {len(names)} image{'s' * (len(names) != 1)}"] if names else []) + \
                   ([f"{len(renames)} rename{'s' * (len(renames) != 1)}" + (" (files and folders on disk too)" if on_disk else "")]
                    if renames else []) + (["the new order of the list"] if reordered else [])
            extra = ((f"\n\n{n_away} image{'s' * (n_away != 1)} dragged into another project move{'s' * (n_away == 1)} there, files "
                      "and all." if away else "")
                     + (f"\n\nThe files of {len(to_copy)} image{'s' * (len(to_copy) != 1)} dragged from another project are copied into this one."
                        if to_copy else "")
                     + (f"\n\nDeleted: {', '.join(e.name for e in list(deleted.values())[:5])}"
                        f"{f' and {n_del - 5} more' if n_del > 5 else ''}. Their files go to the Recycle Bin (on a network drive, which has "
                        f"none: into a \"Deleted by XLEF viewer\" folder in the experiment's folder)." if n_del else ""))
            kinds = " and ".join(k for k, there in (("TIFF", any(e.tiff for _, e in side)), ("Olympus .vsi", any(e.whole_blocks for _, e in side)),
                                                   ("Zeiss .czi", any(e.czi for _, e in side)), (".jpx", any(e.jpx for _, e in side)))
                                 if there)
            vsi_note = (f"The edits of {len(side)} image{'s' * (len(side) != 1)} in {kinds} files go into a small file next to each "
                        f"(named like it, ending in {VSI_EDITS_SUFFIX}); the image file itself is never changed." if side else "")
            changed = [o for _, o in everything if getattr(o, "cells_changed", False)]
            marked = len(changed)
            if marked:
                vsi_note += ("\n\n" if vsi_note else "") + (
                    f"The detected cells of {marked} image{'s' * (marked != 1)} go into a file of their own next to {'it' if marked == 1 else 'each'} "
                    f"(named like it, ending in {cells.SUFFIX}):\n"
                    + "\n".join(f"• {o.name}: {o.cells_note() or 'changed'}" for o in changed[:6])
                    + (f"\n• and {marked - 6} more" if marked > 6 else ""))
            if not what and side:
                text = vsi_note
            else:
                text = (f"This writes {' and '.join(what)} into LAS X's files. An adjacent backup file will be kept (ending in "
                        f"{BACKUP_SUFFIX}).{extra}" + (f"\n\n{vsi_note}" if vsi_note else "") + "\n\nMake sure this experiment is "
                        "not also open in LAS X, which may otherwise overwrite these changes with its own copy.")
            if not messagebox.askokcancel("Save changes", text, parent=self.root):
                return
            self.save_warned = True
        if (structure or (renames and on_disk)) and not self._files_free_for_moving():
            return                      # (nothing written yet: the jobs that hold files open weren't stopped)
        # Images to copy, or to move to another drive (a copy too): their files first, so that all that is written below of them goes there
        todo = types.SimpleNamespace(only=only, closing=closing, names=names, notes=notes, maps=maps, ranges=ranges, flips=flips, renames=renames,
                                     items_all=items_all, items_lasx=items_lasx, everything=everything, side=side, away=away, to_copy=to_copy, came=came,
                                     structure=structure, was_at={e: e.xlif_path for e in away}, failed=[], jobs=[])
        moving = [i for i in dragged if not _same_drive(self.entries[i].xlif_path, self.projects[self._project_of(i)]["path"])]
        if to_copy or moving:
            planned = self._plan_copies(to_copy, moving, todo.failed)
            if planned is None:
                return
            todo.jobs, copies = planned
            if copies:
                n = len(todo.jobs)
                if behind:
                    self._copy_behind(copies, todo, n)
                    return
                if not self._run_copy(copies, "Copying sections", f"Copying {n} section{'s' * (n != 1)} into the project"):
                    return
        self._finish_save(todo)

    def _finish_save(self, todo, later=None):
        """The rest of save_annotations, once the files to copy are copied: write the changes, move and delete files, and read again the
        projects whose files changed. later: {image: (changes made to it while the files were copied, what is saved now)}: they are put
        back after it, unsaved."""
        only, closing, side, away, came, was_at, failed, items_lasx, structure = (
            todo.only, todo.closing, todo.side, todo.away, todo.came, todo.was_at, todo.failed, todo.items_lasx, todo.structure)
        shown = self.img.entry if self.img is not None else None
        copied, apart = self._use_copies(todo.jobs)
        out = [i for i in todo.to_copy if i not in self.entries]            # (could not be copied: nothing of them is written)
        names, notes, maps, ranges, flips, renames, items_all, everything = (
            [x for x in part if x[0] not in out] for part in (todo.names, todo.notes, todo.maps, todo.ranges, todo.flips, todo.renames,
                                                              todo.items_all, todo.everything))
        on_disk = bool(renames) and self.settings.get("rename_files", False)
        # (first, as moving files ends with reading the projects again; and only now, as a search stopped just above gives its cells)
        if not self._save_cells(only) and (structure or (renames and on_disk)):
            self._update_annotations_check()
            self._put_later(later, shown, {})
            return
        by_vsi = {}
        for item, e in side:
            by_vsi.setdefault(os.path.normcase(e.side_source[0]), []).append(e)
        for key, mine in by_vsi.items():
            vsi = mine[0].side_source[0]
            together = [x for x in self.entries.values() if x.side_source and os.path.normcase(x.side_source[0]) == key]   # (every open
            # scene of it)
            try:
                write_vsi_edits(vsi, together)
                for e in together:
                    self._mark_saved(e)
            except Exception as err:
                failed.append(f"edits of {os.path.basename(vsi)} (into {os.path.basename(vsi_edits_path(vsi))}): {err}")
        # (Channels made in this viewer aren't in LAS X's lists: they are written apart, and first, all that changed of them at once)
        for e in {id(e): e for _, e in names + maps + ranges}.values():
            made = [c for c in e.channels if c.derived is not None]
            if all((c.name, c.lut, c.black, c.white) == (c.saved_name, c.saved_lut, c.saved_black, c.saved_white) for c in made):
                continue
            try:
                write_derived_channels(e.xlif_path, made)
                for c in made:
                    c.saved_name, c.saved_lut, c.saved_black, c.saved_white = c.name, c.lut, c.black, c.white
            except Exception as err:
                failed.append(f"added channels of {e.name}: {err}")
        for item, e in names:
            try:
                if any(c.name != c.saved_name for c in e.own_channels):
                    write_channel_names(e.xlif_path, [c.name for c in e.own_channels])
                for c in e.own_channels:
                    c.saved_name = c.name
            except Exception as err:
                failed.append(f"channel names of {e.name}: {err}")
        for item, e in notes:
            try:
                write_annotations(e.xlif_path, e.annotations)
                e.annotations_changed = False
            except Exception as err:
                failed.append(f"annotations of {e.name}: {err}")
        for item, e in maps:
            try:
                if any(c.lut != c.saved_lut for c in e.own_channels):
                    write_luts(e.xlif_path, [c.lut for c in e.own_channels])
                for c in e.own_channels:
                    c.saved_lut = c.lut
            except Exception as err:
                failed.append(f"color maps of {e.name}: {err}")
        for item, e in ranges:
            try:
                own = e.own_channels
                if any((c.black, c.white) != (c.saved_black, c.saved_white) for c in own):
                    write_contrast(e.xlif_path, [(c.black, c.white) for c in own], [c.max_value for c in own])
                for c in own:
                    c.saved_black, c.saved_white = c.black, c.white
            except Exception as err:
                failed.append(f"contrast of {e.name}: {err}")
        for item, e in flips:
            try:
                write_flip(e.xlif_path, e.flipped, e.rotated)
                e.saved_flipped, e.saved_rotated = e.flipped, e.rotated
                self._set_flip_note(e, None)
                self._set_flip_note(e, None, "rotated")
            except Exception as err:
                failed.append(f"flip of {e.name}: {err}")
        touched, binned, aside = set(), 0, 0
        if structure or (renames and on_disk):
            # (nothing may hold the files open while they are moved or renamed: the image on screen, kept images, background readers)
            self._close_image()
            self.forget_kept_images()
            self.thumb_gen += 1
            self.slide_gen += 1
            time.sleep(0.3)
        if structure:
            touched, binned, aside = self._save_structure(failed, only, apart)
            for e in away + copied:
                if e not in copied and e.xlif_path == was_at[e]:
                    continue                    # (it did not go)
                try:
                    self._bring_3d_settings(e, e.saved_name, *came[e])
                except (OSError, ValueError) as err:
                    failed.append(f"the 3D view's settings of {e.name}: {err}")
                self._write_slide_of(e, failed)
            for ov in [e for e in away if is_overview(e) and e.xlif_path != was_at[e]]:
                for e in self.entries.values():             # (the sections it left behind: they still know it if it comes back)
                    if e.slide_of == ov.slide_of and not e.slide_mark and not e.copy_of and not e.read_only and not is_overview(e) and e not in away:
                        self._write_slide_of(e, failed)
        renames = [r for r in renames if r[1].name != r[1].saved_name]
        if renames and on_disk:
            ordered = ([r for r in renames if isinstance(r[1], ImageEntry)] +          # (images first, then folders, deepest first)
                       sorted([r for r in renames if isinstance(r[1], FolderEntry)], key=lambda r: -self._tree_depth(r[0])))
            for item, o in ordered:
                try:
                    if isinstance(o, ImageEntry) and os.path.basename(_real_case(o.xlif_path)) == o.name + ".xlif":
                        write_element_name(o.path, o.name)          # (its files are called that already)
                    else:
                        carry_out(plan_disk_rename(o, o.name))
                    o.saved_name = o.name
                except Exception as err:
                    failed.append(f"{o.saved_name} -> {o.name}: {err}")
        else:
            for item, o in renames:
                try:
                    if o.path is None:
                        raise ValueError("its folder file is unreadable")
                    write_element_name(o.path, o.name)
                    o.saved_name = o.name
                except Exception as err:
                    failed.append(f"{o.saved_name} -> {o.name}: {err}")
        items = items_all
        for item, _ in items + everything:
            self._label_item(item)
        self._update_annotations_check()
        if self.img is not None and self.img.entry in {o for _, o in side}:
            self._build_channel_controls()          # (its channels' names, as saved)
        done = max(len(items) + binned + aside - len(failed), 0)
        where = "into LAS X's files" if not side else "into the image's edits file" if not items_lasx else "into LAS X's files and the images' edits files"
        self.status.config(text=f"Saved {done} change{'s' * (done != 1)} {where}" + (f"; {len(failed)} failed" if failed else "")
                                + (f". {binned} deleted image{'s' * (binned != 1)} moved to the Recycle Bin" if binned else "")
                                + (f". {aside} deleted image{'s' * (aside != 1)} moved to the \"Deleted by XLEF viewer\" folder "
                                   "(this drive has no Recycle Bin)" if aside else ""))
        if failed:
            messagebox.showerror("Some changes not saved", "These could not be saved (their files were left as they were):\n\n"
                                 + "\n".join(failed), parent=self.root)
        reread = set(touched)
        if renames and on_disk:
            for _, o in renames:          # (anything that failed is dropped: those projects are read again from the files)
                o.name = o.saved_name
            for _, e in notes:
                e.annotations_changed = False
            reread |= {self._project_of(i) for i, _ in renames} - {None}
        if reread:
            gone = {id(e) for i, e in self.entries.items() if self._project_of(i) in reread}
            self.history, self.redone = ([h for h in steps if h[0] in ("ann", "lut", "range", "chname")
                                          or (h[0] == "analysis" and id(h[1][0]) not in gone)] for steps in (self.history, self.redone))
        after = {}                      # (project read again -> its images' places in the list go, their ids stay)
        for i, e in self.entries.items():
            pid = self._project_of(i)
            if pid in reread and pid not in closing:
                after[e] = (self.projects[pid]["path"], self._entry_key(e))
        self._put_later(later, shown, after)
        for pid in [p for p in self.projects if p in reread]:      # (paths or contents changed: read those experiments again)
            path = self.projects[pid]["path"]
            self.close_project(pid, ask=False)
            if pid not in closing:
                self.open_xlef(path, offer_pyramids=False)

    @staticmethod
    def _entry_key(e):
        return (getattr(e, "ref_uuid", "") or e.xlif_path).lower()

    def _put_later(self, later, shown, after):
        """The end of a save: the changes made while it copied files are put back on their images, unsaved, and the image that was on show comes back.
        after: {image: (path of its project, its key)} for those whose project is read again: done once it is (see _experiment_read)."""
        for e, (now, was) in (later or {}).items():
            if e in after:
                self._after_read(after[e][0]).later[after[e][1]] = (now, was)
            elif e in self.entries.values():
                self._set_edits(e, now, since=was)
                self._label_item(self._item_of(e))
        for path in {p for p, _ in after.values()}:
            self._after_read(path)
        if shown in after:
            self._after_read(after[shown][0]).shown = (after[shown][1], shown.view)
        elif shown is not None and self.img is None and shown in self.entries.values():
            item = self._item_of(shown)
            self.tree.selection_set(item)
            self.on_select()
        self._update_annotations_check()

    def _after_read(self, path):
        return self.after_read.setdefault(os.path.normcase(path), types.SimpleNamespace(later={}, shown=None))

    def _write_slide_of(self, e, failed):
        """Which overview image `e` is on, into its file (it, or its overview, was dragged into another project)."""
        try:
            write_slide(e.xlif_path, e.slide_of, e.scanned_in if is_overview(e) else None)
            e.slide_mark = e.slide_of or NO_SLIDE
        except Exception as err:
            failed.append(f"the slide of {e.name}: {err}")

    def _save_cells(self, only):
        """Write the cells changed in the projects `only`, each image's into a file beside it (see cells.cells_path); LAS X's files are not
        touched. False if any could not be written (said so; they stay unsaved)."""
        failed, saved, notes = [], [], []
        for item, e in self.entries.items():
            if not e.cells_changed or self._project_of(item) not in only:
                continue
            path = cells.cells_path(e)
            try:
                if e.cells_error:
                    raise ValueError(e.cells_error)
                notes.append(e.cells_note())
                cells.write(path, e.cells, (e.width, e.height), [c.name for c in e.channels])
                e.cells_changed, e.cells_saved = False, e.cells
                saved.append(path)
            except Exception as err:
                failed.append(f"{e.name}: {err}")
        if saved:
            self.status.config(text=f"Saved the cells of {len(saved)} image{'s' * (len(saved) != 1)}"
                                    f"{f': {notes[0]}' if len(saved) == 1 and notes[0] else ''}, next to "
                                    f"{'it' if len(saved) == 1 else 'them'} ({os.path.basename(saved[0])}{', ...' * (len(saved) > 1)})")
        if failed:
            messagebox.showerror("Some cells not saved", "The cells of these could not be saved:\n\n" + "\n".join(failed), parent=self.root)
        return not failed

    # --- the cloud after a name: what it means, and downloading full resolution

    def _cloud_tip_text(self, entry):
        return f"Full resolution image of {entry.name} is in cloud. Zoom in or right-click to download"

    def _tree_motion(self, event):
        """The pointer on an image's name (or its cloud): a note with its name, size and resolution, unsaved changes, and what the cloud
        means (see _section_tip_text). On a project's name: its full path, and whether it has unsaved changes."""
        if self.rename_box is not None:                          # (no notes while a name is being edited: on Windows a new note takes the
            self._hide_tree_tip()                                 # focus for a moment, and the edit box ends when it loses the focus)
            return
        item = self.tree.identify_row(event.y)
        if self._unsaved_tip(item, event):
            return
        if item in self.projects and self.tree.bbox(item):
            x, y, w, h = self.tree.bbox(item)
            start = x + 20                                       # (after the open mark)
            if not start - 8 <= event.x <= start + tkfont.nametofont("TkDefaultFont").measure(self.tree.item(item, "text")) + 8:
                self._hide_tree_tip()
                return
            if self.tree_tip is None:
                self.tree_tip = PointerTip(self.tree)
            self.tree_tip.show(self._project_tip_text(item), event.x_root, event.y_root)
            return
        if item not in self.entries or not self.tree.bbox(item):
            self._hide_tree_tip()
            return
        x, y, w, h = self.tree.bbox(item)
        font = tkfont.nametofont("TkDefaultFont")
        start = x + 20 * (self._tree_depth(item) + 1)            # (where the name starts: the tree's indent per level, the open mark)
        state = self._orientation_words(self.entries[item])
        end = (start + font.measure(self.entries[item].name) + (font.measure(f"  ({state})") if state else 0)
               + (font.measure("  ☁") if item in self.item_cloud else 0))
        if not start - 8 <= event.x <= end + 8:                  # (anywhere on the name, its flip or rotation, or its cloud)
            self._hide_tree_tip()
            return
        if self.tree_tip is None:
            self.tree_tip = PointerTip(self.tree)
        self.tree_tip.show(self._section_tip_text(item), event.x_root, event.y_root)

    def _size_note(self, item):
        """The size column of an image, folder or project (its full resolution, as _show_sizes put it there), as a line of a note."""
        size = self.tree.set(item, "size")
        return None if size == "missing" else f"{size} at full resolution" if size else None

    def _project_tip_text(self, pid):
        """The note on a project's name: its full path, how many images and how big, unsaved changes, how fast its drive is."""
        path = self.projects[pid]["path"]
        n = len(self._entries_of(pid))
        changed = self._unsaved_names(pid)
        facts = self.projects[pid].get("storage")
        if facts is None:
            try:
                facts = storage_notes(list(self._entries_of(pid).values()), path)
            except Exception:
                facts = []
            self.projects[pid]["storage"] = facts
        lines = [os.path.normpath(path), ", ".join(filter(None, [f"{n} image{'s' * (n != 1)}", self._size_note(pid)])), *facts,
                 f"Unsaved changes: {', '.join(changed[:5])}{' and more' if len(changed) > 5 else ''}" if changed else "No unsaved changes",
                 self._speed_note(path)]
        return "\n".join(line for line in lines if line)

    def _grid_tip_text(self, item):
        """The thumbnail grid's note on an image, or on a project's or folder's heading: the list's (whose size column it doesn't show)."""
        if item in self.entries:
            return self._section_tip_text(item)
        if item in self.projects:
            return self._project_tip_text(item)
        if self.tree.exists(item):
            n = sum(1 for _ in self._images_under(item))
            return self.tree.item(item, "text") + "\n" + ", ".join(filter(None, [f"{n} image{'s' * (n != 1)}", self._size_note(item)]))
        return None

    def _images_under(self, node):
        for child in self.tree.get_children(node):
            if child in self.entries:
                yield child
            else:
                yield from self._images_under(child)

    def _section_tip_text(self, item):
        """The note on an image's name in the list: its name, its size and resolution (and layers, for a z-stack), whether it has unsaved
        changes, and (online-only) what its cloud means."""
        e = self.entries[item]
        state = self._orientation_words(e, long=True)
        lines = [e.name] + ([f"Shown {state}"] if state else []) + [""]         # (a blank line after the name)
        if e.problem:
            lines.append(e.problem)
        elif e.width:
            lines.append(f"{e.width} x {e.height} px" + (f", {e.pixel_um:.3f} µm/px" if e.pixel_um else ""))
            if self._size_note(item):
                lines.append(self._size_note(item))
            if e.nz > 1:
                lines.append(f"z-stack of {e.nz} layers, shown one at a time: the \"Z plane\" slider (left of the channels) picks which\n"
                             f"(it opens on the first, or on the layer last shown of another z-stack)")
        if item in self.item_missing:
            lines.append(self._missing_files_note(item))
        what = self._unsaved_what(item)
        lines.append("Unsaved changes: " + ", ".join(what) if what else "No unsaved changes")
        if item in self.item_cloud:
            lines.append(self._cloud_tip_text(e))
        return "\n".join(lines)

    def _hide_tree_tip(self):
        if self.tree_tip is not None:
            self.tree_tip.hide()
            self.tree_tip = None

    def _cloud_bytes(self, items):
        return sum(os.path.getsize(f) for i in items for f in self.entries[i].online_only_files())

    def download_full_res(self, items, step=None):
        """Download these sections' full-resolution files (or, given a step, their pyramid's 1/step copies) from OneDrive in the
        background, one section after another (progress after the name in the list; the cloud goes when a section's full resolution
        is done). OneDrive downloads a whole file as soon as any byte of it is read, so the first byte of each file is read."""
        queued = []
        for i in items:
            if i in self.download_queue or i in self.download_progress:
                continue
            files = self._download_files(i, step)
            if not files:
                continue
            self.download_what[i] = (files, step)
            self.download_queue.append(i)
            self.download_progress[i] = "waiting"
            self._label_item(i)
            queued.append(i)
        self._start_download_thread()
        if queued:
            what = "full resolution" if step is None else f"the 1/{step} resolution copy"
            self.status.config(text=f"Downloading {what} of {len(queued)} section{'s' * (len(queued) != 1)} from OneDrive ...")

    def _download_first(self, item):
        """The section on screen goes first: to the front of the download queue if it is waiting there, and (see
        _download_queue_work) the section being downloaded steps aside for it after the file it is on."""
        self.download_shown = item
        if item in self.download_queue and self.download_queue[0] != item:
            self.download_queue.remove(item)
            self.download_queue.insert(0, item)

    def _start_download_thread(self):
        if self.download_queue and self.download_thread is None:
            gen, stop = self.download_gen, threading.Event()
            self.download_stop = stop
            self.download_thread = threading.Thread(target=self._download_work, args=(gen, stop), daemon=True)
            self.download_thread.start()

    def _download_work(self, gen, stop):
        try:
            from keep_awake import keep_awake               # (a closed laptop lid would pause OneDrive's download: see keep_awake.py)
        except Exception:
            from contextlib import nullcontext as keep_awake
        with keep_awake("downloading sections from OneDrive"):
            self._download_queue_work(gen, stop)

    def _download_queue_work(self, gen, stop):
        try:
            while self.download_queue and not stop.is_set() and gen == self.download_gen:
                item = self.download_queue.pop(0)
                entry = self.entries.get(item)
                files = (self.download_what.get(item) or (None,))[0]
                if files is None:
                    files = entry.online_only_files() if entry is not None else []
                left = [f for f in files if is_online_only(f)]           # (downloaded meanwhile, or before it stepped aside: done)
                total = max(sum(_size_or_0(f) for f in files), 1)        # (the percentage carries on where it was after stepping aside)
                done = total - sum(_size_or_0(f) for f in left) if len(left) < len(files) else 0
                files, sizes = left, [os.path.getsize(f) for f in left]
                last, fetched = -1, 0
                stepped_aside = False
                for f, size in zip(files, sizes):
                    if stop.is_set() or gen != self.download_gen:
                        break
                    shown = getattr(self, "download_shown", None)
                    if fetched and shown != item and self.download_queue and self.download_queue[0] == shown:
                        # (the section on screen is waiting: it goes now, this one right after it, with the files it has left)
                        self.download_queue.insert(1, item)
                        stepped_aside = True
                        break
                    # The read (in a thread of its own) returns only when OneDrive has downloaded the whole file; meanwhile, how much
                    # of it is on this computer already is asked 4 times a second, for the percentage.
                    failed = []

                    def fetch(f=f):
                        try:
                            with open(f, "rb") as fh:
                                fh.read(1)
                        except OSError as e:
                            failed.append(e)
                    reader = threading.Thread(target=fetch, daemon=True)
                    opened, first, first_here = time.monotonic(), None, 0
                    reader.start()
                    while True:
                        here = min(stored_bytes(f) or 0, size)
                        now = time.monotonic()
                        if first is None and here > 0:
                            first, first_here = now, here        # (OneDrive's wait before the first bytes: the rest is the rate)
                        eta = None
                        if first is not None and now - first > 1 and here > first_here:
                            eta = (total - done - here) / ((here - first_here) / (now - first))
                        pct = int(100 * (done + here) / total)
                        if pct != last or eta is not None:
                            last = pct
                            self.results.put(("download", gen, (item, pct, eta)))
                        reader.join(0.25)
                        if not reader.is_alive():
                            break
                    if failed:
                        self.results.put(("download_error", gen, f"Couldn't download {os.path.basename(f)}: {failed[0]}"))
                        break
                    end = time.monotonic()
                    if first is not None and size >= 5e6 and end - first > 0.5:          # (timed: for the download question's estimates)
                        self.results.put(("download_speed", gen, {"rate": (size - first_here) / (end - first),
                                                                  "latency": first - opened, "when": time.time()}))
                    done += size
                    fetched += 1
                if not stepped_aside:
                    self.results.put(("downloaded", gen, item))
        finally:
            self.results.put(("download_idle", gen, None))

    def stop_downloads(self):
        if self.download_stop is not None:
            self.download_stop.set()
        for i in self.download_queue:
            self.download_progress.pop(i, None)
        if getattr(self, "download_wait", False):
            self.root.after_idle(lambda: self._each_canvas(self._draw_download_note_here))
            self.download_eta.pop(i, None)
            self.download_what.pop(i, None)
            self._label_item(i)
        self.download_queue.clear()
        self.status.config(text="Downloads stopped (the file being downloaded finishes first)")

    def _downloaded(self, item):
        self.download_progress.pop(item, None)
        if getattr(self, "download_wait", False):
            self._each_canvas(self._draw_download_note_here)     # (its banner gone; the sharp view's read has its own note)
        self.download_eta.pop(item, None)
        what = self.download_what.pop(item, None)
        entry = self.entries.get(item)
        if what is not None and what[1] is not None and self.img is not None and self.img.entry is entry:
            self.schedule_redraw(0)              # (a pyramid copy: the sharper view can be read from it now)
        if entry is not None and not entry.online_only_files():
            self.item_cloud.discard(item)
            self.thumb_grid.rows = self._grid_rows_all()          # (its thumbnail's name: no longer blue, no cloud)
            self.thumb_grid.layout()
            if self.img is not None and self.img.entry is entry:
                self.schedule_redraw(0)          # (zoomed in, waiting for it: the sharp view can be read now)
        self._label_item(item)
        if not self.download_queue:
            stopped = self.download_stop is not None and self.download_stop.is_set()
            self.status.config(text="Downloads stopped" if stopped else "Full-resolution downloads finished")

    def _tree_menu(self, event):
        """Right-click in the list: the menu for that row, its top at the middle of the row (so it is plain which row it is for)."""
        item = self.tree.identify_row(event.y)
        if item and item not in self.loading_rows.values():
            box = self.tree.bbox(item)
            y = self.tree.winfo_rooty() + box[1] + box[3] // 2 if box else event.y_root
            self._item_menu(item, event.x_root, y)

    def _project_menu(self, menu, pid):
        """The right-click menu's commands for the whole project (without its name, which is in the list and the window's title)."""
        if pid in self.projects:
            if "root" in self.projects[pid] and self.pyramid_job is None and self._pyramid_candidates(pid)[0]:
                menu.add_command(label="Make pyramids...", command=lambda: self.make_pyramids(pid))
            if self.check_job is None and self._checkable(pid):
                menu.add_command(label="Check pyramids...", command=lambda: self.check_pyramids(pid))
            if self.subtract_job is None and self._written_channels(pid):
                menu.add_command(label="Free disk space from added channels...", command=lambda: self.convert_channels(pid))
            if self._is_xlef_project(pid) and self.xlef_job is None:
                menu.add_command(label="Save as...", command=lambda: self.save_project_as(pid))
            add_menu_entry(menu, "Save", lambda: self.save_annotations([pid], behind=True),
                           bool(self._unsaved_names(pid)))
            menu.add_command(label="Close project", command=lambda: self.close_project(pid))
            if len(self.projects) > 1:
                menu.add_command(label=f"Close all {len(self.projects)} projects", command=self.close_all)

    def _item_menu(self, item, x_root, y_root):
        """Right-click on a section (list or thumbnail): download higher resolution images of it (or of every section: the
        download question has both)."""
        self._hide_tree_tip()
        menu = tk.Menu(self.root, tearoff=0)
        if item in self.entries:
            # (Every resolution of it on this computer: greyed. Looks at the files (os.stat) and its pyramid's small .xlif files.)
            here = item not in self.download_progress and all(o["state"] == "here" for o in self._download_options(item))
            if item in self.download_progress or here:
                add_menu_entry(menu, "Download higher resolution images" + (" (downloading)" if item in self.download_progress
                                                                              else " (all on this computer)"), None, usable=False)
            else:
                menu.add_command(label="Download higher resolution images...", command=lambda: self.download_higher_res(item))
            if self.entries[item].nz > 1 and not self.entries[item].problem:
                menu.add_command(label="Z-stack view (side views, 3D)...", command=lambda: self.open_stack_view(self.entries[item]))
            if self.entries[item].side_source and not self.entries[item].problem:
                menu.add_command(label="Load ImageJ ROIs...", command=lambda: self.ask_rois(self.entries[item]))
            if self.entries[item].ann_um and self.entries[item].annotations:
                menu.add_command(label="Save annotations as ImageJ ROIs...", command=lambda: self.save_rois(self.entries[item]))
            pyramid = self._section_pyramid_label(self.entries[item])
            if pyramid is not None:
                add_menu_entry(menu, pyramid[0], lambda: self.make_section_pyramid(item), pyramid[1])
            if self.check_job is None and item in self._checkable(self._project_of(item)):
                menu.add_command(label="Check this section's pyramid...", command=lambda: self.check_pyramids(self._project_of(item), [item]))
            entry = self.entries[item]
            reason = "a channel is being added" if self.subtract_job is not None else "a .jpx is being written" if self.jpx_job is not None else channel_subtract.why_not(entry)
            add_menu_entry(menu, "Subtract channels (new channel)" + (f" ({reason})" if reason else "..."),
                           lambda: self.subtract_channels(entry), reason is None)
        pid = self._project_of(item)
        if item in self.projects:                   # (a project's name: closing it, ...)
            self._project_menu(menu, pid)
        if self.download_queue or self.download_thread is not None or self.on_demand:
            menu.add_separator()
        if self.download_queue or self.download_thread is not None:
            menu.add_command(label="Stop downloading", command=self.stop_downloads)
        if self.on_demand:
            menu.add_command(label="Stop downloading on demand", command=self.stop_on_demand)
        if item not in self.projects and pid is not None:
            menu.add_separator()
            self._project_menu(menu, pid)
        menu.add_separator()
        if item in self.entries:
            chosen = self._dragged_with(item)           # (all those selected, if it is one of them)
            menu.add_command(label="Delete section" if len(chosen) == 1 else f"Delete {len(chosen)} sections",
                             command=lambda: self.delete_sections(chosen))
        target = self._disk_location(item)
        if target is not None:
            menu.add_command(label=REVEAL_LABEL, command=lambda: reveal_in_file_manager(*target))
        path = self._copy_path_of(item)
        if path:
            menu.add_command(label="Copy path", command=lambda: self.copy_path(path))
        menu.add_command(label="Properties", command=lambda: self.show_properties(item))
        if pid in self.projects and self._xlef_source(pid) and self.xlef_job is None:       # (last: seldom needed, now that a .czi or .jpx can
            menu.add_separator()                                                            # get new channels without it)
            menu.add_command(label=SAVE_XLEF_LABELS[self._xlef_source(pid)], command=lambda: self.save_as_xlef(pid))
        try:
            menu.tk_popup(int(x_root), int(y_root))
        finally:
            menu.grab_release()

    def _disk_location(self, item):
        """Where a list row is on disk, for "Open folder in Windows Explorer": (path, select it). An image: its first TIFF (in the
        folder with its channels); a folder: the folder itself (its .xlcf is in its Metadata folder); a project: its .xlef."""
        if item in self.entries:
            e = self.entries[item]
            files = e.all_files()
            path = files[0] if files else e.xlif_path
            return (path, True) if path and os.path.exists(path) else None
        if item in self.projects:
            path = self.projects[item]["path"]
            return (path, True) if os.path.exists(path) else None
        folder = self.folders.get(item)
        path = getattr(folder, "path", None)
        if not path:
            return None
        here = os.path.dirname(path)
        if os.path.basename(here).lower() == "metadata":
            here = os.path.dirname(here)
        return (here, False) if os.path.isdir(here) else None

    def _copy_path_of(self, item):
        """What Copy path puts on the clipboard for a list row: a project's .xlef (or .lif); a section's folder, the one with its channels'
        image files (other sections' can be there too), or its .lif for an image inside one; a folder's own folder. None: no path known.
        (Online-only files too: the path is useful before they are downloaded.)"""
        if item in self.entries:
            files = self.entries[item].all_files()
            if not files:
                return None
            return files[0] if files[0].lower().endswith(".lif") or self.entries[item].tiff else os.path.dirname(files[0])
        if item in self.projects:
            return self.projects[item]["path"]
        target = self._disk_location(item)
        return target[0] if target else None

    def copy_path(self, path):
        path = os.path.normpath(path)
        self.root.clipboard_clear()
        self.root.clipboard_append(path)
        self.status.config(text=f"Copied: {path}")

    def show_properties(self, item):
        """Right-click > Properties: what LAS X's Properties window shows for an image (see image_properties), or for a folder or a
        project its file and how many images it holds. Read-only text that can be selected and copied."""
        obj = self.entries.get(item) or self.folders.get(item)
        pid = self._project_of(item)
        experiment = self.projects[pid]["path"] if pid else None
        try:
            if isinstance(obj, ImageEntry) and not obj.problem:
                props = image_properties(obj, experiment)
            else:
                name = self.projects[item]["name"] if item in self.projects else obj.name if obj is not None else "?"
                count = []

                def walk(node):
                    for child in self.tree.get_children(node):
                        count.append(child in self.entries)
                        walk(child)
                walk(item)
                path = experiment if item in self.projects else getattr(obj, "path", None) or getattr(obj, "xlif_path", None)
                props = {"header": [("Name", name), ("File", path or "(none)"), ("Images", str(sum(count))),
                                    ("Folders", str(len(count) - sum(count)))] + ([("Problem", obj.problem)] if getattr(obj, "problem", None) else []),
                         "sections": [], "stamps": []}
        except Exception as e:
            messagebox.showerror("Properties", f"The metadata could not be read:\n{e}", parent=self.root)
            return
        win = tk.Toplevel(self.root)
        win.title(f"Properties - {props['header'][0][1]}")
        win.geometry(f"640x760+{self.root.winfo_rootx() + 120}+{self.root.winfo_rooty() + 60}")
        frame = ttk.Frame(win)
        frame.pack(fill=tk.BOTH, expand=True)
        text = tk.Text(frame, wrap=tk.WORD, font=("Segoe UI", 9), padx=12, pady=10, relief=tk.FLAT, borderwidth=0)
        bar = ttk.Scrollbar(frame, orient=tk.VERTICAL, command=text.yview)
        text.configure(yscrollcommand=bar.set)
        bar.pack(side=tk.RIGHT, fill=tk.Y)
        text.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        text.tag_configure("label", font=("Segoe UI", 9))
        text.tag_configure("value", font=("Segoe UI", 9, "bold"))
        text.tag_configure("title", font=("Segoe UI", 9, "bold underline"), spacing1=10)
        text.tag_configure("rule", font=("Segoe UI", 2), background=PAL["muted"])
        text.tag_configure("table", font=("Consolas", 9))
        text.configure(tabs=("150p",))
        for label, value in props["header"]:
            text.insert(tk.END, f"{label}:\t", "label")
            text.insert(tk.END, f"{value}\n", "value")
        if props["sections"] or props["stamps"]:
            text.insert(tk.END, " \n", "rule")
        for title, lines in props["sections"]:
            text.insert(tk.END, f"{title}\n", "title")
            text.insert(tk.END, "\n".join(lines) + "\n")
        if props["stamps"]:
            text.insert(tk.END, "Time Stamps\n", "title")
            rows = [("Frame", "Relative Time (s)", "Absolute Time (h:m:s.ms)", "Date")] + props["stamps"]
            for r in rows:
                text.insert(tk.END, f"{str(r[0]):<7}{r[1]:<19}{r[2]:<26}{r[3]}\n", "table")
        text.configure(state=tk.DISABLED)
        ttk.Button(win, text="Close", command=win.destroy).pack(anchor=tk.E, padx=10, pady=8)
        win.bind("<Escape>", lambda e: win.destroy())
        return text

    def _tree_depth(self, item):
        depth = 0
        while self.tree.parent(item):
            item = self.tree.parent(item)
            depth += 1
        return depth

    # --- renaming in the list: click a name that is already selected (as in Windows Explorer)

    def _cancel_rename_job(self):
        if self.rename_job is not None:
            self.root.after_cancel(self.rename_job)
            self.rename_job = None

    def _tree_press(self, event):
        """A click in the list (Ctrl or Shift: selects several, which are then dragged together): on the name of an image or folder that is already selected, start renaming it (after a moment, so that
        a double-click, which opens or closes a folder, doesn't)."""
        self._cancel_rename_job()
        item = self.tree.identify_row(event.y)
        self.drag_item = (item, event.y, False) if item in self.entries or item in self.folders else None
        self.select_only = None
        if event.state & (0x0001 | 0x0004 | (0x0008 if sys.platform == "darwin" else 0)):         # (Shift, Ctrl, Command: selecting several)
            return
        if (item in self.entries and len(self._dragged_with(item)) > 1
                and "indicator" not in self.tree.identify_element(event.x, event.y)):
            self.select_only = item             # (one of several selected: they stay so while the button is down, to be dragged; if they
            self.tree.focus_set()               # are not, letting go selects this one alone: see _tree_drop)
            return "break"
        if (item and item in self.tree.selection() and (item in self.entries or item in self.folders)
                and "text" in self.tree.identify_element(event.x, event.y)):
            self.rename_job = self.root.after(600, lambda: self.start_rename(item))

    def start_rename(self, item):
        """An edit box over the item's name: Enter or clicking elsewhere keeps the new name (shown at once, written by Save), Escape
        keeps the old one."""
        self.rename_job = None
        if self._save_running():
            return
        obj = self.entries.get(item) or self.folders.get(item)
        if obj is not None and obj.read_only and getattr(obj, "sidecar", None) is None:
            self.status.config(text=f"{obj.name} is in a .lif file, which this viewer only reads: it can't be renamed here "
                                    "(right-click > Save as .xlef makes a copy that can be edited)")
            return
        box = self.tree.bbox(item)
        if obj is None or not box:
            return
        if self.rename_box is not None:
            self.rename_box.destroy()
        self._hide_tree_tip()
        x, y, w, h = box
        indent = 20 * (self._tree_depth(item) + 1)          # (the tree's indent per level, and the open/close mark)
        e = self.rename_box = ttk.Entry(self.tree)
        e.insert(0, obj.name)
        e.select_range(0, tk.END)
        e.place(x=x + indent - 4, y=y, width=max(w - indent + 4, 80), height=h)
        e.focus_set()
        done = []

        def finish(keep):
            if done:
                return
            done.append(1)
            new = e.get().strip()
            e.destroy()
            self.rename_box = None
            self.tree.focus_set()
            if keep and new and new != obj.name:
                self.rename(item, new)
        e.bind("<Return>", lambda ev: finish(True))
        e.bind("<KP_Enter>", lambda ev: finish(True))
        e.bind("<Escape>", lambda ev: (finish(False), "break")[1])
        e.bind("<FocusOut>", lambda ev: finish(True))

    def rename(self, item, new):
        """Give an image or folder a new name: shown at once (marked "unsaved"), written into LAS X's files by Save."""
        obj = self.entries.get(item) or self.folders.get(item)
        bad = [c for c in BAD_NAME_CHARS if c in new]
        if bad:
            messagebox.showerror("Can't rename", f"A name can't contain {' '.join(bad)}.", parent=self.root)
            return
        if isinstance(obj, FolderEntry) and obj.path is None:
            messagebox.showerror("Can't rename", "This folder's own file is unreadable, so it can't be renamed here.", parent=self.root)
            return
        obj.name = new
        self._label_item(item)
        self.thumb_grid.rows = self._grid_rows_all()       # (the thumbnails stay; only their names and headings change)
        self.thumb_grid.layout()
        self._update_annotations_check()
        if self.img is not None and self.img.entry is obj:
            self._update_status()
        self.status.config(text=f"Renamed to {new}: not saved yet (Save writes it into LAS X's files)")

    # --- the list's order: dragging names (or thumbnails), deleting images. Shown at once, written by Save (see _save_structure).

    def _all_objects(self):
        """Everything that can have unsaved changes: the images, the folders, and the projects (their order of contents)."""
        return (list(self.entries.values()) + list(self.folders.values())
                + [p["root"] for p in self.projects.values() if p.get("root") is not None])

    def _container(self, item):
        """The FolderEntry a list item that holds others (a project or a folder) stands for, or None."""
        return self.projects[item].get("root") if item in self.projects else self.folders.get(item)

    def _shown_children(self, item):
        return [self.entries.get(k) or self.folders.get(k) for k in self.tree.get_children(item)]

    def _place(self, item, parent, index):
        """Put `item` in the list under `parent`, at position `index` among parent's other children."""
        self.tree.detach(item)              # (first: whether `move` counts the item itself, where it was, depends on Tk's version)
        self.tree.move(item, parent, index)

    def _structure_changed(self, members=False):
        """After images were dragged or deleted (or that was undone): the folders and projects that now list something other than
        their files do ("unsaved" after the name; Save), the thumbnails' order, and (members: images came or went) the slide."""
        if self.structure_held is not None:     # (once, after the last of several: see _one_step)
            self.structure_held.append(members)
            return
        for item, obj in list(self.folders.items()) + [(pid, p.get("root")) for pid, p in self.projects.items()]:
            if obj is None:
                continue
            for k in self.tree.get_children(item):              # (a copy not saved yet belongs where it is now)
                if getattr(self.entries.get(k), "copy_of", None):
                    self.home[k] = self._project_of(item)
            obj.order_changed = self._shown_children(item) != obj.children
            if item in self.projects:
                self.tree.item(item, text=self._project_label(item))
                self._place_unsaved_mark(item)
            else:
                self._label_item(item)
        self._update_annotations_check()
        self.thumb_grid.rows = self._grid_rows_all()
        self.thumb_grid.layout()
        bare = [i for i, e in self.entries.items() if e.copy_of and i not in self.thumb_grid.thumbs]
        if bare:
            self._refresh_thumbnails(bare)
        self.root.after_idle(self._place_list_bars)         # (rows moved: their progress bars with them)
        self._show_sizes()                                  # (the folders' and projects' totals)
        if members and self.slide_project in self.projects:
            self._start_slide(self.slide_project)

    def delete_sections(self, items):
        """Right-click > Delete section(s), for all those selected: one step of Undo (see delete_section)."""
        if self._save_running("Delete"):
            return
        items = [i for i in items if i in self.entries]

        def can(item):
            e, container = self.entries[item], self._container(self.tree.parent(item))
            return not (e.vsi or e.tiff or e.read_only or container is None or container.path is None)
        able = [i for i in items if can(i)]
        if len(items) == 1 or not able:         # (none can be: said why, once)
            if items:
                self.delete_section(items[0])
            return
        with self._one_step():
            for item in able:
                self.delete_section(item)
        left = len(items) - len(able)
        self.status.config(text=f"Deleted {len(able)} section{'s' * (len(able) != 1)}: not saved yet (Save moves their files to the Recycle Bin; Ctrl+Z undoes it)"
                                + (f". {left} can't be deleted here (read only)" if left else ""))

    def delete_section(self, item):
        """Right-click > Delete section: out of the list at once; Save takes it out of LAS X's files and moves its files (its .xlif,
        channel TIFFs and reduced copies) to the Recycle Bin. Undo (Ctrl+Z) brings it back until then."""
        entry = self.entries.get(item)
        parent = self.tree.parent(item)
        container = self._container(parent)
        if entry is not None and entry.vsi:
            messagebox.showinfo("Can't delete", f"This is a {'section' if entry.jpx else 'scanned region'} of {'an' if entry.whole_blocks else 'a'} {entry.slide_kind} file, which this "
                                                "viewer never changes."
                                                + ("\n\nRight-click it in the list > Save as .xlef makes a copy that can be edited." if entry.czi or entry.jpx else ""),
                                parent=self.root)
            return
        if entry is not None and entry.tiff:
            messagebox.showinfo("Can't delete", "This is a TIFF opened by itself, not part of an experiment: right-click its project to "
                                                "close it, or delete the file in Windows Explorer.", parent=self.root)
            return
        if entry is not None and entry.read_only:
            messagebox.showinfo("Can't delete", "This image is in a .lif file, which this viewer only reads.\n\n"
                                                "Right-click it in the list > Save as .xlef makes a copy that can be edited.", parent=self.root)
            return
        if entry is None or container is None or container.path is None:
            messagebox.showerror("Can't delete", "The file that lists this image is unreadable, so it can't be deleted here.",
                                 parent=self.root)
            return
        if entry.copy_of:
            self._did("copied", self._remove_copy(item))
            self.status.config(text=f"Removed {entry.name}, a copy that was not saved yet (Ctrl+Z puts it back)")
            return
        self._did("delete", self._take_out(item))
        self.status.config(text=f"Deleted {entry.name}: not saved yet (Save moves its files to the Recycle Bin; Ctrl+Z undoes it)")

    def _take_out(self, item):
        """A section out of the list, until Save deletes it or Undo brings it back. Returns what Undo needs: see _go_back."""
        entry, parent, index = self.entries[item], self.tree.parent(item), self.tree.index(item)
        if self.img is not None and self.img.entry is entry:
            self._close_image()
            self.show_message("Select an image")
        kept = self.kept_images.pop(entry, None)
        if kept is not None:
            kept.close()
            self._kept_changed()
        if item in self.download_queue:
            self.download_queue.remove(item)
        self.tree.detach(item)
        self.entries.pop(item)
        self.deleted[item] = entry
        self._structure_changed(members=True)
        return item, entry, parent, index

    def _drop_ok(self, item, parent):
        """Can `item` go under `parent`? Not a folder into itself (or into what it holds), nor into another project (only images move
        between projects), nor anything to or from a folder whose own file is unreadable."""
        p = parent
        while p:
            if p == item:
                return False
            p = self.tree.parent(p)
        if item in self.folders and self._project_of(parent) != self._project_of(item):
            return False
        target, source = self._container(parent), self._container(self.tree.parent(item))
        return not (target is None or target.path is None or source is None or source.path is None)

    def _dragged_with(self, item):
        """What dragging `item` takes along, in the list's order: all the images selected, if it is one of them; else itself."""
        if item in self.entries and item in self.tree.selection():
            return [i for i in self.tree.selection() if i in self.entries]
        return [item]

    def _drop_target(self, items, y):
        """Where dropping `items` at height y of the list puts them: (parent, index among the parent's other children), or None. On the
        upper or lower half of a name: before or after it; on the middle of a folder's name, or on a project's: into it, at the end."""
        row = self.tree.identify_row(y)
        box = self.tree.bbox(row) if row and row not in items else None
        if not box:
            return None
        rel = (y - box[1]) / max(box[3], 1)
        if row in self.projects or (row in self.folders and 0.25 <= rel <= 0.75):
            parent, index = row, len([k for k in self.tree.get_children(row) if k not in items])
        else:
            parent = self.tree.parent(row)
            others = [k for k in self.tree.get_children(parent) if k not in items]
            index = others.index(row) + (rel >= 0.5)
        return (parent, index) if parent and all(self._drop_ok(i, parent) for i in items) else None

    def _show_drop(self, target):
        """A line in the list where a dragged name would go (None: no line)."""
        if target is None:
            if self.drop_line is not None:
                self.drop_line.place_forget()
            return
        parent, index = target
        others = [k for k in self.tree.get_children(parent) if k not in self.drag_items]
        if index < len(others):
            box, edge = self.tree.bbox(others[index]), 0
        else:
            last = others[-1] if others else parent
            while others and self.tree.item(last, "open") and self.tree.get_children(last):
                last = self.tree.get_children(last)[-1]
            box, edge = self.tree.bbox(last), 1
        if not box:
            self._show_drop(None)
            return
        if self.drop_line is None:
            self.drop_line = tk.Frame(self.tree, height=3, background=PAL["selected"])
        x = 20 * (self._tree_depth(parent) + 1) if parent else 0
        self.drop_line.place(x=x, y=box[1] + edge * box[3] - 1, width=max(self.tree.winfo_width() - x, 20))

    def _tree_drag(self, event):
        """Dragging a name in the list (after a few pixels: a short wobble is still a click): a line shows where it would go."""
        if self.drag_item is None:
            return
        item, y0, started = self.drag_item
        if not started:
            if abs(event.y - y0) < 6:
                return
            self._cancel_rename_job()
            self._hide_tree_tip()
            self.drag_item, self.drag_items = (item, y0, True), self._dragged_with(item)
            self.tree.configure(cursor="fleur")
        if event.y < 12:
            self.tree.yview_scroll(-1, "units")
        elif event.y > self.tree.winfo_height() - 12:
            self.tree.yview_scroll(1, "units")
        self._show_drop(self._drop_target(self.drag_items, event.y))
        return "break"

    def _tree_drop(self, event):
        drag, self.drag_item = self.drag_item, None
        only, self.select_only = self.select_only, None
        if drag is None or not drag[2]:
            if only is not None and self.tree.exists(only):
                self.tree.selection_set(only)
                self.tree.focus(only)
            return
        self._show_drop(None)
        self.tree.configure(cursor="")
        items = [i for i in self.drag_items if self.tree.exists(i)]
        target = self._drop_target(items, event.y) if items else None
        if target is not None:
            self.move_items(items, *target)
        return "break"

    def _grid_drop(self, item, target, after):
        """A thumbnail (and those selected with it) dropped before (or after) another: it goes there in the list too."""
        parent, items = self.tree.parent(target), self._dragged_with(item)
        others = [k for k in self.tree.get_children(parent) if k not in items]
        if target in others and all(self._drop_ok(i, parent) for i in items):
            self.move_items(items, parent, others.index(target) + after)

    def move_item(self, item, parent, index):
        self.move_items([item], parent, index)

    def move_items(self, items, parent, index):
        """Move images (or a folder, within its project) to `parent`, one after another, at `index` among the others there: shown at once,
        written by Save. Into another project: asked whether to copy or move them (once, or each time: see drag_answer), and given a name
        of their own if one there has theirs; Save copies or moves their files. One step of Undo."""
        if self._save_running("Move sections"):
            return
        others = [k for k in self.tree.get_children(parent) if k not in items]
        if others[:index] + list(items) + others[index:] == list(self.tree.get_children(parent)):          # (they are there already)
            return
        before = others[index] if index < len(others) else None             # (the one they go before)
        target = self._project_of(parent)
        # (those to ask about: not a copy, or one moved already, that goes elsewhere or back)
        new = [i for i in items if i in self.entries and not self.entries[i].copy_of and self._project_of(i) == self.home[i] != target]
        answer = self.drag_answer
        if new and not answer:
            answer = self._ask_copy_or_move(new, parent)
            if answer is None:
                return
        copied = moved = 0
        came = []
        with self._one_step():
            for item in items:
                rest = [k for k in self.tree.get_children(parent) if k != item]
                at = rest.index(before) if before is not None else len(rest)
                if item in new and answer == "copy":
                    last = self._insert_copy(item, parent, at, self._free_name(self.entries[item], parent))
                    copied += 1
                    came.append(last)
                elif self._move_one(item, parent, at):
                    last = item
                    moved += 1
                    if item in new:
                        came.append(item)
            self._equalize_new(target, came)
        if not copied + moved:
            return
        self.tree.see(last)
        obj = self.entries.get(last) or self.folders.get(last)
        what = obj.name if copied + moved == 1 else f"{copied + moved} sections"
        where = f" into {self.projects[target]['name']}" if new else ""
        self.status.config(text=f"{'Moved' if moved else 'Copied'} {what}{where}: not saved yet (Save "
                                + ("copies the files" if copied and not moved else "writes the new order" + (", and moves the files" if new else ""))
                                + "; Ctrl+Z undoes it)")

    def _move_one(self, item, parent, index):
        """Move one item (see move_items); False if it is there already."""
        old = (self.tree.parent(item), self.tree.index(item))
        if old == (parent, index):
            return False
        crossed, named, entry = self._project_of(item) != self._project_of(parent), None, self.entries.get(item)
        if crossed and entry is not None:
            names = self._free_name(entry, parent, item)
            named = (entry.name, names[1]) if names[1] != entry.name else None
            self._name_dragged(entry, names)
        self._place(item, parent, index)
        self._did("move", (item,) + old + (named,))
        if named:
            self._label_item(item)
        self._structure_changed(members=crossed)
        return True

    @contextlib.contextmanager
    def _one_step(self):
        """Changes of the list made in here are one step of Undo, and what follows from them (_structure_changed) is done once, at the end."""
        self.step_group, self.structure_held = [], []
        try:
            yield
        finally:
            steps, held = self.step_group, self.structure_held
            self.step_group = self.structure_held = None
            if steps:
                self._did(*(steps[0] if len(steps) == 1 else ("several", steps)))
            if held:
                self._structure_changed(members=any(held))

    def _ask_copy_or_move(self, items, parent):
        """Sections were dropped into another project: "copy", "move" or None (cancelled). Ticked, the answer is kept for the session."""
        n, entries = len(items), [self.entries[i] for i in items]
        source = " and ".join(f"\"{self.projects[p]['name']}\"" for p in dict.fromkeys(self._project_of(i) for i in items))
        target, taken, changed = self.projects[self._project_of(parent)]["name"], set(), []
        for e in entries:
            name, there = self._free_name(e, parent, taken=taken)
            taken.add(there.lower())
            if there != e.name:
                changed.append(f"\"{e.name}\" is called \"{there}\" there")
        message = ((f"\"{entries[0].name}\" was" if n == 1 else f"{n} sections were") + f" dragged from {source} into \"{target}\".\n\n"
                   f"Copy: {source} keep{'s' * (' and ' not in source)} {'it' if n == 1 else 'them'} too.\n"
                   f"Move: {'it leaves' if n == 1 else 'they leave'} {source}, files and all."
                   + (f"\n\n\"{target}\" has {'that name' if len(changed) == 1 else 'these names'} already, so:\n"
                      + "\n".join("• " + c for c in changed[:6]) + (f"\n• and {len(changed) - 6} more" if len(changed) > 6 else "") if changed else "")
                   + "\n\nNo files change until you save. Until then, Undo (Ctrl+Z) takes this back.")
        answer, always = ask_choice(self.root, f"Copy or move the section{'s' * (n != 1)}?", message, [("Copy", "copy"), ("Move", "move"), ("Cancel", None)],
                                    check="Do the same for other sections I drag, until the viewer is closed")
        if answer and always:
            self.drag_answer = answer
        return answer

    def _save_structure(self, failed, only=None, apart=None):
        """Save, for the list's order: images dragged into another project move there, files and all (see plan_move_image); each
        folder and project whose contents or their order changed gets its list of references rewritten (see children_text); deleted
        images go to the Recycle Bin (on a drive that has none, a network drive, into a "Deleted by XLEF viewer" folder of their
        experiment instead). Only in the projects `only` (None: all; it must include both ends of any image dragged between projects,
        see _linked_projects). apart: images moved to another drive, copied there already (see _use_copies): their originals are deleted, once
        both lists are written. Returns the projects to read again, and how many images were deleted where (bin, folder)."""
        only = set(self.projects) if only is None else only
        touched, binned, kept_aside = set(), 0, 0
        old_path = {}           # ImageEntry -> its .xlif's path before it moved (how the list it left still refers to it)
        for item, (home, old, _) in (apart or {}).items():
            pid = self._project_of(item)
            touched |= {pid, home}
            old_path[self.entries[item]] = old
            self.home[item] = pid
        # 1. images into another project: their files first (a container then refers only to what is really there)
        for item, entry in list(self.entries.items()):
            pid, home = self._project_of(item), self.home.get(item)
            if pid is None or home is None or pid == home or pid not in only:
                continue
            touched |= {pid, home}
            ids = self._taken_uuid(item)
            try:
                plan, moved = plan_move_image(entry, os.path.dirname(self.projects[home]["path"]), self._container(
                    self.tree.parent(item)).path, os.path.dirname(self.projects[pid]["path"]), new_uuid=ids)
                carry_out(plan)
            except Exception as err:
                own, given = getattr(entry, "dragged_name", None) or (None, None)
                entry.name = own if entry.name == given and own else entry.name
                failed.append(f"moving {entry.name}: {err}")
                self._put_back(item)
                continue
            old_path[entry] = entry.xlif_path
            point_at(entry, lambda p: moved.get(os.path.normcase(p), p))        # noqa: B023
            self.home[item] = pid
            if ids:
                entry.ref_uuid = ids[1]
        # 2. the lists of references
        written = set()
        for item, obj in list(self.folders.items()) + [(pid, p.get("root")) for pid, p in self.projects.items()]:
            if obj is None or (item if item in self.projects else self._project_of(item)) not in only:
                continue
            shown = self._shown_children(item)
            if shown == obj.children:
                continue
            touched.add(self._project_of(item) if item not in self.projects else item)
            try:
                text = children_text(obj.path, [old_path.get(c, c.path) for c in obj.children],
                                     [(c.path, getattr(c, "ref_uuid", "") or str(uuid.uuid1())) for c in shown])
                _write_text(obj.path, text, _read_text(obj.path)[1])
                written.add(item)
                obj.children = shown
                obj.order_changed = False
                for c in shown:
                    c.parent_file = obj.path
            except Exception as err:
                failed.append(f"the list of {obj.name}: {err}")
        for item, (home, _, files) in (apart or {}).items():
            entry, target = self.entries[item], self._container(self.tree.parent(item))
            left = [o for k, o in [(home, self._container(home))] + list(self.folders.items()) if o is not None and (k == home or self._project_of(k) == home)]
            if entry not in target.children or any(entry in o.children for o in left):
                failed.append(f"moving {entry.name}: a list was not written, so its files are now in both projects")
                continue
            for f in files:
                try:
                    _delete(f)
                except OSError as err:
                    failed.append(f"moving {entry.name}: it was copied, but {os.path.basename(f)} could not be deleted from where it was ({err.strerror or err})")
                    break
        # 3. deleted images, once nothing refers to them
        for item, entry in [(i, e) for i, e in self.deleted.items() if self.home.get(i) in only]:
            parent = next((k for k, o in [(p, self._container(p)) for p in self.projects] + list(self.folders.items())
                           if o is not None and entry.xlif_path in (getattr(c, "xlif_path", None) for c in o.children)), None)
            if parent is not None:          # (its list was not rewritten: it stays)
                failed.append(f"deleting {entry.name}: the file that lists it was not changed")
                continue
            touched.add(self.home.get(item))
            try:
                files = [_real_case(f) for f in owned_files(entry.xlif_path) if os.path.exists(f)]
                root = os.path.dirname(self.projects[self.home[item]]["path"])
                if has_recycle_bin(entry.xlif_path):
                    send_to_recycle_bin(files)
                    binned += 1
                else:
                    aside = os.path.join(root, "Deleted by XLEF viewer")
                    carry_out([("mkdir", os.path.dirname(os.path.join(aside, os.path.relpath(f, root))), None) for f in files]
                              + [("move", f, os.path.join(aside, os.path.relpath(f, root))) for f in files])
                    kept_aside += 1
                del self.deleted[item]
            except Exception as err:
                failed.append(f"deleting {entry.name}: {err}")
        return touched - {None}, binned, kept_aside

    def _all_unsaved_names(self):
        return [o.name for o in self._all_objects() if o.unsaved] + [e.name + " (deleted)" for e in self.deleted.values()]

    def _unsaved_summary(self, pids=None, limit=8):
        """What isn't saved yet, for the questions on closing a project or the viewer: one line per image, folder or project (of `pids`,
        or of every open project), e.g. "• Section 3: annotations, contrast", the same words as the note on its red * (_unsaved_what);
        deleted images too. At most `limit` lines, then "• and N more". Named with their project when several are open."""
        pids = [p for p in self.projects if pids is None or p in pids]
        several = len(self.projects) > 1
        lines = []
        for pid in pids:
            for item in [pid] + list(self._project_items(pid)):
                if item == pid or item in self.entries or item in self.folders:
                    if not self._is_unsaved(item):
                        continue
                    obj = self.projects[pid]["root"] if item == pid else (self.entries.get(item) or self.folders.get(item))
                    what = self._unsaved_what(item) or ["changed"]
                    where = f" ({self.projects[pid]['name']})" if several and item != pid else ""
                    lines.append(f"• {obj.name}{where}: {', '.join(what)}")
            lines += [f"• {e.name}: deleted" for i, e in self.deleted.items() if self.home.get(i) == pid]
        if len(lines) > limit:
            lines = lines[:limit - 1] + [f"• and {len(lines) - limit + 1} more"]
        return lines

    def saved_or_discarded(self, closing=False):
        """Before closing the viewer (or, closing, all its projects: those saved are then not read again): True if there are no unsaved changes (renames, annotations, ...), or the user chose Save (and
        everything was saved: see save_annotations) or Don't save. False for Cancel, or if Save left something unsaved (its own
        confirmation cancelled, or a file that could not be written: the viewer stays open to show what)."""
        if self.save_job is not None:
            if ask_choice(self.root, "Saving", "Sections are still being copied into a project (a save is running).\n\nStopping that now saves nothing, "
                          "and what was copied so far is taken back.", [("Keep saving", None), ("Stop saving", "stop")]) != "stop":
                return False
            if self.save_job is not None:           # (else it ended while this was asked)
                self._stop_saving()
        changed = self._all_unsaved_names()
        if not changed:
            return True
        lines = self._unsaved_summary()
        answer = ask_choice(self.root, "Unsaved changes",
                            "These have unsaved changes:\n\n" + "\n".join(lines) + "\n\nSave them before closing?",
                            [("Save", "save"), ("Don't save", "discard"), ("Cancel", None)])
        if answer == "save":
            self.save_annotations(closing=set(self.projects) if closing else ())
            return not self._all_unsaved_names()
        return answer == "discard"

    def _draw_scale_bar(self):
        self._each_canvas(self._draw_scale_bar_here)

    def _draw_scale_bar_here(self):
        """At the bottom left of the canvas; separated, on the first panel only (top left: the panels share the view's scale)."""
        e = self.img.entry
        if not e.pixel_um or (self.drawing_panel or 0) != 0:
            return
        cw, ch = self.screen_size()
        um = nice_length(cw / 5 / self.scale * e.pixel_um)
        px = um / e.pixel_um * self.scale
        x, y = 16, ch - 20
        self.canvas.create_rectangle(x, y, x + px, y + 5, fill="white", outline="black")
        label = f"{um / 1000:g} mm" if um >= 1000 else f"{um:g} µm"
        self.canvas.create_text(x + px / 2, y - 3, text=label, fill="white", anchor=tk.S)

    def _update_status(self):
        e = self.img.entry
        size = f"{e.width} x {e.height} px"
        if e.pixel_um:
            size += f", {e.pixel_um:.3f} µm/px"
        z = self._z_label(self.img, self.z) + (f"/{e.nz}" if self._z_kind() == "plane" and e.nz > 1 else "")
        if not self.loading:
            self.status.config(text=f"{e.name}   {size}{z}   zoom {self.scale * 100:.1f}%" + ("      " + self._preload_full_text()
                                                                                          if self.preload_full else ""))

    def _preload_full_text(self):
        n = sum(1 for e in self.preload_full if e not in self.kept_images and not (self.img is not None and self.img.entry is e))
        return (f"⚠ The memory for previews ({ram_text(self.kept_limit())}) is full: {n} more section"
                f"{'s were' if n != 1 else ' was'} not preloaded. It can be increased in {SETTINGS_NAME}.")

    def _preload_full_note(self):
        """The background loader stopped with the memory for previews full: say so (and again after each image's own line)."""
        if self.img is None or not self.loading:
            self.status.config(text=self._preload_full_text() if self.img is None else self.status.cget("text").split("      ⚠")[0]
                               + "      " + self._preload_full_text())

    def kept_limit(self):
        """Memory (bytes) for the pictures of recently viewed and preloaded images: the share of the computer's memory set in Settings."""
        total = total_memory()
        return self.settings.get("preview_memory_percent", KEPT_IMAGES_PERCENT) / 100 * total if total else 500e6

    def _poll_results(self):
        try:
            while True:
                kind, gen, data = self.results.get_nowait()
                if TRACE_PATH and kind not in ("thumb", "progress", "preload_progress", "open_progress", "prefetched", "detail_band"):
                    trace(f"result {kind}: generation {gen}, current {self.generation}{'' if gen == self.generation else '  (STALE: ignored)'}")
                if kind == "thumb":
                    if gen == self.thumb_gen:
                        self.thumb_grid.set_thumb(*data)
                    continue
                if kind in ("prefetched", "prefetch_done"):
                    self._prefetch_result(kind, gen, data)
                    continue
                if kind == "overviews_read":
                    self._overviews_read(gen, data)
                    continue
                if kind == "preload_done":
                    if self.preloading == gen:
                        self.preloading = None
                    continue
                if kind == "preload_full":
                    if gen == self.thumb_gen:
                        self.preload_full = data
                        self._preload_full_note()
                    continue
                if kind in ("preload_progress", "preloaded"):
                    if gen == self.thumb_gen:
                        if kind == "preloaded":
                            self._preloaded(*data)
                        else:
                            item, pct = data
                            if pct is None:
                                self.preload_progress.pop(item, None)
                            else:
                                self.preload_progress[item] = pct
                            self._label_item(item)
                    continue
                if kind == "internet_speed":
                    self._speed_measured("internet", data)
                    continue
                if kind == "download_speed":
                    self._speed_measured("onedrive", data)
                    continue
                if kind in ("download", "downloaded", "download_error", "download_idle"):
                    if kind == "download_idle":
                        self.download_thread = None
                        if gen == self.download_gen and not (self.download_stop and self.download_stop.is_set()):
                            self._start_download_thread()             # (sections queued while the thread was finishing)
                    elif gen != self.download_gen:
                        pass
                    elif kind == "download":
                        self.download_progress[data[0]] = data[1]
                        self.download_eta[data[0]] = data[2]
                        self._label_item(data[0])
                        if getattr(self, "download_wait", False) and self.img is not None and self.img.entry is self.entries.get(data[0]):
                            self._each_canvas(self._draw_download_note_here)
                    elif kind == "downloaded":
                        self._downloaded(data)
                    else:
                        self.status.config(text=data)
                    continue
                if kind == "experiment":
                    self._experiment_read(gen, *data)          # (gen: the project's tree item)
                    continue
                if kind == "sizes":
                    self._show_sizes()
                    continue
                if kind in ("loaded", "error") and gen == self.generation:
                    self.thumbs_go.set()                # (the chosen image is in: the thumbnails go on)
                if kind == "slide":
                    if gen == self.slide_gen and data is not None and self.slide_entry is not None:
                        self.slide_pictures[self.slide_entry] = data
                        self.slide.set_picture(data)
                    continue
                if kind in ("progress", "error", "loaded", "overview", "quick", "sharp") and self.img is None:
                    continue
                if kind == "progress":
                    self.status.config(text=data)
                elif kind == "overview" and gen == self.generation:
                    self.redraw(preview_only=True)
                elif kind in ("quick", "sharp") and gen == self.generation:
                    # (the overview's arrays and its step change together, so that every channel shown is at one step)
                    if kind == "quick":
                        z, c, a, step = data
                        self.img.use_step(step)
                        self.img.overviews[(z, c)] = a
                    else:
                        z, arrays, step = data
                        before, coarser = self.img.overviews, self.img.ov_step
                        self.img.use_step(step)
                        self.img.overviews.update({(z, c): a for c, a in enumerate(arrays)})
                        self._compare_read(z, 0, 0, step, arrays, before, coarser)
                    self.shrunk.clear()
                    self.redraw(preview_only=True)
                elif kind == "open_progress" and gen == self.generation:
                    self._set_open_progress(data)
                elif kind == "pyramid_damaged":
                    self._damage_seen(*data)
                elif kind == "image_damaged":
                    self._image_damage_seen(*data)
                elif kind == "gamma_checked":
                    self._gamma_checked(*data)
                elif kind == "loaded" and gen == self.generation:
                    self._set_open_progress(None)
                    self.loading = False
                    self.redraw()
                    self._update_cursor()
                    self._start_overview_prefetch()
                    self._check_pyramid_gamma()
                    self._look_for_damage()
                    if self._smooth_zoom():
                        self._backdrop()        # (for the first zoom out: made in the background)
                elif kind == "detail_band" and gen == self.generation and not self.drag:
                    key, arrays, rows = data
                    self.detail_partial = {"key": key, "arrays": arrays, "rows": rows}
                    self.hires_progress = rows / (key[5] - key[3])
                    if self._held_back():
                        pass
                    elif time.monotonic() - getattr(self, "band_drawn", 0) >= getattr(self, "band_gap", BAND_DRAW_INTERVAL):
                        # (the bands that are in, over the blurrier picture: enlarged the fast way, the finished view as chosen; and
                        # at most a quarter of the time spent drawing them, so that a wheel click isn't kept waiting: at full
                        # screen a drawing takes ~100 ms)
                        t = time.monotonic()
                        self.drawing_bands = True
                        try:
                            self.redraw(preview_only=True)
                        finally:
                            self.drawing_bands = False
                        self.band_drawn = time.monotonic()
                        self.band_gap = max(BAND_DRAW_INTERVAL, 3 * (self.band_drawn - t))
                elif kind == "detail" and gen == self.generation and not self.drag:
                    # (kept for this view, joined to what was kept of it before, and mixed with the sliders as they are NOW)
                    key, arrays, place, smooth, *flag = data
                    interim = bool(flag and flag[0])          # (a quick look from the pyramid: the full-resolution read is still to come)
                    self.detail_partial, self.hires_progress = None, None
                    if self.detail_cache is not None and self.detail_cache["key"] == key:
                        arrays = [a if a is not None else old for a, old in zip(arrays, self.detail_cache["arrays"])]
                    else:
                        self._stash_region(self.detail_cache)      # (the sharp view before: kept, for coming back to it)
                    luts = make_luts(self.img.entry.channels, self.ch_settings)
                    rgb = self._mix([a if lut is not None else None for a, lut in zip(arrays, luts)], luts)
                    self._compare_read(key[1], key[2], key[3], key[6], arrays, self.img.overviews, self.img.ov_step)
                    self.detail_cache = {"key": key, "arrays": arrays, "rgb": rgb,          # (mixed once: reused while zooming)
                                         "sig": self._mix_sig()}
                    if self._prefetch_sig() != getattr(self, "read_sig", None):
                        # (the view moved on while this was read, to one that needs no read of its own, e.g. zoomed out to the fit
                        # view: drawn where it falls in the view on show now, not where it was for (a "bounce" back in))
                        if not self._held_back():
                            self.redraw(preview_only=True)
                        self.detail_pending = False
                        self._update_cursor()
                        continue
                    geom = self._key_geom(key, arrays)
                    if geom is not None:
                        self._show(rgb, geom, smooth)
                    if interim:
                        self.status.config(text=self.interim_status)
                        self._start_prefetch(self.interim_level)           # (the same quick look of the other layers, nearest first)
                        continue
                    self.detail_pending = False
                    self._update_cursor()
                    self._start_prefetch()
                elif kind == "error":
                    self._set_open_progress(None)
                    self.loading = False
                    self.detail_pending = False
                    self._update_cursor()
                    self.status.config(text=data)
                    if self.photo is None:
                        self.show_message(data)         # (in the picture's place too: else "Loading channel 1 of 4..." stays on a black screen)
        except queue.Empty:
            pass
        if SPEED.measured != getattr(self, "speed_seen", 0):
            self.speed_seen = SPEED.measured
            self.root.after(0, self._ask_about_slow_drives)       # (not from inside this loop: the question waits for an answer)
        self.root.after(30, self._poll_results)

    # --- exporting a picture (see image_export)

    EXPORT_FORMATS = (("png", "PNG"), ("jpeg", "JPEG"), ("tiff", "TIFF"), ("svg", "SVG"))
    EXPORT_NOTES = {"png": "lossless", "jpeg": "smaller file", "tiff": "lossless, any size", "svg": "editable vectors"}   # (after the
                                                                                     # name in the dialog: the file dialog has the name only)
    JPEG_QUALITY = 95        # (at first; then as last used)

    def _export_area(self, area):
        """The part of the image to export, in its pixels (x0, y0, x1, y1): all of it, or what the view shows (as unturned)."""
        e = self.img.entry
        if area == "whole":
            return 0, 0, e.width, e.height
        ix0, iy0, ix1, iy1 = self._view_corners()
        x0, y0 = max(0, int(np.floor(ix0))), max(0, int(np.floor(iy0)))
        x1, y1 = min(e.width, int(np.ceil(ix1))), min(e.height, int(np.ceil(iy1)))
        return x0, y0, max(x1, x0 + 1), max(y1, y0 + 1)

    def _exportable_annotations(self):
        """The image's annotations an export can include: the visible ones (it needs the pixel size to place them)."""
        e = self.img.entry if self.img else None
        return [a for a in e.annotations if a.visible] if e is not None and e.ann_um else []

    def _export_shapes(self, step, x0, y0, w, h):
        """The visible annotations as image_export's shapes, in the exported picture's pixels (the part from (x0, y0), w x h at `step`,
        turned and mirrored as on screen). Sizes as on screen relative to the picture: lines, arrowheads and text are drawn at a fixed
        size on screen whatever the zoom, so in the picture they are that size times its pixels per screen pixel (1 / (step * zoom))."""
        e = self.img.entry
        q, flipped = self._quarter(), self._flipped()
        k = 1 / (step * self.scale) if self.scale else 1 / step
        try:
            pt = self.root.winfo_fpixels("1p")              # (screen pixels per point: Tk's text sizes are points)
        except tk.TclError:
            pt = 96 / 72
        anchor = self._text_anchor()

        def place(p):
            px, py = e.width / 2 + p[0] * 1e6 / e.ann_um, e.height / 2 + p[1] * 1e6 / e.ann_um
            return image_export.orient_point((px - x0) / step, (py - y0) / step, w, h, q, flipped)

        shapes = []
        for a in self._exportable_annotations():
            pts = [place(p) for p in a.points()]
            col = a.color
            name, size, weight = a.font
            text = {"kind": "text", "color": col, "size": max(1.0, abs(size) * (pt if size > 0 else 1) * k), "bold": weight == "bold"}
            if a.kind == "text":
                shapes.append(dict(text, x=pts[0][0], y=pts[0][1], text=a.text, anchor=anchor,
                                   border=a.attrs.get("showBorder") == "True"))
            elif a.kind in CLOSED and len(pts) >= 3:
                shapes.append({"kind": "polygon", "points": pts, "color": col, "width": 2 * k})
            elif len(pts) >= 2:
                shapes.append({"kind": "line", "points": pts, "color": col, "width": 2 * k})
                if a.kind == "arrow":                       # (as Tk's arrowshape (14, 16, 5) on a 2 px line)
                    (xa, ya), (xb, yb) = pts[-2], pts[-1]
                    d = max(np.hypot(xb - xa, yb - ya), 1e-9)
                    ux, uy = (xb - xa) / d, (yb - ya) / d
                    bx, by, half = xb - ux * 16 * k, yb - uy * 16 * k, 6 * k
                    shapes.append({"kind": "head", "color": col,
                                   "points": [(xb, yb), (bx - uy * half, by + ux * half), (bx + uy * half, by - ux * half)]})
                if a.kind == "measure" and len(pts) == 2:
                    (xa, ya), (xb, yb) = pts
                    d = max(np.hypot(xb - xa, yb - ya), 1e-9)
                    nx, ny = -(yb - ya) / d * 6 * k, (xb - xa) / d * 6 * k
                    if a.attrs.get("showLineEnds") == "True":
                        for x, y in pts:
                            shapes.append({"kind": "line", "points": [(x - nx, y - ny), (x + nx, y + ny)], "color": col, "width": 2 * k})
                    if a.length_label():
                        label, _, (lx, ly) = measure_label(a, (xa, ya), (xb, yb), k)
                        shapes.append(dict(text, x=lx, y=ly, text=label, anchor="center", size=text["size"] * MEASURE_FONT_SCALE))
            if a.label and len(pts) >= 2:
                xs, ys = [p[0] for p in pts], [p[1] for p in pts]
                shapes.append(dict(text, x=(min(xs) + max(xs)) / 2, y=(min(ys) + max(ys)) / 2, text=a.label, anchor="c",
                                   size=max(1.0, ROI_LABEL_FONT[1] * pt * k), bold=True))
        return shapes

    def _export_steps(self, area):
        """[(step, x0, y0, width, height)] for the resolutions offered: full resolution, 1/2, 1/4, ... (powers of 2: a .vsi's pyramid
        reads them as they are) down to a few hundred pixels across; x0, y0 the area's corner, a multiple of the step."""
        x0, y0, x1, y1 = self._export_area(area)
        out, step = [], 1
        while True:
            ax0, ay0 = x0 // step * step, y0 // step * step
            w, h = -(-(x1 - ax0) // step), -(-(y1 - ay0) // step)
            out.append((step, ax0, ay0, w, h))
            if max(w, h) <= 400:
                return out
            step *= 2

    def export_image(self):
        """Export: a dialog for what to save (the whole image or the view, the resolution, a scale bar, the format), then a file name,
        then it is written in the background (see _run_export)."""
        if self.img is None or not self.img.entry.width:
            messagebox.showinfo("Export", "Show an image first.", parent=self.root)
            return
        if not any(st["on"] for st in self.ch_settings):
            messagebox.showinfo("Export", "Switch on at least one channel: the picture is of the channels switched on.", parent=self.root)
            return
        if getattr(self, "export_job", None) is not None:
            messagebox.showinfo("Export", "A picture is being exported already.", parent=self.root)
            return
        e = self.img.entry
        dlg = tk.Toplevel(self.root)
        dlg.title(f"Export {e.name}")
        dlg.transient(self.root)
        dlg.resizable(False, False)
        body = ttk.Frame(dlg, padding=14)
        body.pack(fill=tk.BOTH, expand=True)
        area = tk.StringVar(dlg, self.settings.get("export_area", "view"))
        bar = tk.BooleanVar(dlg, bool(e.pixel_um) and self.settings.get("export_scale_bar", True))
        fmt = tk.StringVar(dlg, self.settings.get("export_format", "png"))
        if fmt.get() not in dict(self.EXPORT_FORMATS):
            fmt.set("png")
        shown = [f"{c + 1} {ch.name}" for c, (ch, st) in enumerate(zip(e.channels, self.ch_settings)) if st["on"]]
        what = self._layer_words() if e.nz > 1 or self._z_kind() != "plane" else ""
        ttk.Label(body, text=f"Channels switched on, in their colors and contrast: {', '.join(shown)}" + (f".  {what}." if what else "."),
                  wraplength=420, justify=tk.LEFT, style="Muted.TLabel").grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 10))
        ttk.Label(body, text="Area").grid(row=1, column=0, sticky="nw", padx=(0, 12))
        area_box = ttk.Frame(body)
        area_box.grid(row=1, column=1, sticky="w")
        ttk.Radiobutton(area_box, text="The view on screen", variable=area, value="view").pack(anchor="w")
        ttk.Radiobutton(area_box, text="The whole image", variable=area, value="whole").pack(anchor="w")
        ttk.Label(body, text="Resolution").grid(row=2, column=0, sticky="w", padx=(0, 12), pady=(8, 0))
        res = ttk.Combobox(body, state="readonly", width=44)
        res.grid(row=2, column=1, sticky="w", pady=(8, 0))
        extras = ttk.Frame(body)
        extras.grid(row=3, column=1, sticky="w", pady=(8, 0))
        bar_check = ttk.Checkbutton(extras, text="Scale bar (bottom left)", variable=bar)
        bar_check.pack(side=tk.LEFT)
        if not e.pixel_um:
            bar_check.configure(state=tk.DISABLED)
            Tooltip(bar_check, "This image's pixel size isn't known, so it can't have a scale bar.")
        n_ann = len(self._exportable_annotations())
        anns = tk.BooleanVar(dlg, n_ann > 0 and self.settings.get("export_annotations", self.show_annotations.get()))
        ann_check = ttk.Checkbutton(extras, text=f"Annotations ({n_ann})" if n_ann else "Annotations", variable=anns)
        ann_check.pack(side=tk.LEFT, padx=(16, 0))
        if n_ann:
            Tooltip(ann_check, "The image's annotations (shapes, lines, arrows, measurements, text), drawn as on screen: their lines "
                               "and text the same size relative to the picture as they look now. In an SVG they stay vector shapes "
                               "and text, editable e.g. in Illustrator or Inkscape.")
        else:
            ann_check.configure(state=tk.DISABLED)
            Tooltip(ann_check, "This image has no annotations shown." if e.ann_um else
                               "This image's pixel size isn't known, so its annotations can't be placed.")
        ttk.Label(body, text="Format").grid(row=4, column=0, sticky="nw", padx=(0, 12), pady=(8, 0))
        fmt_box = ttk.Frame(body)
        fmt_box.grid(row=4, column=1, sticky="w", pady=(8, 0))
        fmt_buttons = {}
        try:
            q0 = min(100, max(1, int(self.settings.get("export_jpeg_quality", self.JPEG_QUALITY))))
        except (TypeError, ValueError):
            q0 = self.JPEG_QUALITY
        quality = tk.StringVar(dlg, str(q0))
        for key, label in self.EXPORT_FORMATS:
            row = ttk.Frame(fmt_box)
            row.pack(anchor="w", fill=tk.X)
            b = ttk.Radiobutton(row, text=f"{label} ({self.EXPORT_NOTES[key]})", variable=fmt, value=key)
            b.pack(side=tk.LEFT)
            fmt_buttons[key] = b
            if key == "jpeg":           # (its quality: shown only while JPEG is chosen, see update)
                q_box = ttk.Frame(row)
                ttk.Label(q_box, text="Quality").pack(side=tk.LEFT, padx=(12, 4))
                q_spin = ttk.Spinbox(q_box, from_=1, to=100, increment=1, width=5, textvariable=quality)
                q_spin.pack(side=tk.LEFT)
                ttk.Label(q_box, text="(1-100)", style="Muted.TLabel").pack(side=tk.LEFT, padx=(4, 0))
                Tooltip(q_spin, "JPEG quality, 1 to 100: higher keeps more detail and makes a larger file. 95 (at first) is hard to "
                                "tell from lossless; 75-85 gives a much smaller file with little visible loss.")
        Tooltip(fmt_buttons["png"], "Lossless (every pixel exactly as mixed), and widely readable. Large pictures make large files.")
        Tooltip(fmt_buttons["jpeg"], "Lossy compression: a much smaller file, with slight loss of detail (set by Quality).")
        Tooltip(fmt_buttons["svg"], "The picture with the scale bar and the annotations as vector graphics (lines, shapes and text that "
                                    "stay sharp and can be edited, e.g. in Illustrator or Inkscape). Needs Scale bar or Annotations "
                                    "ticked.")
        Tooltip(fmt_buttons["tiff"], "Uncompressed, with the pixel size in it; any size (written straight into the file: a whole "
                                     "slide at full resolution too).")
        note = ttk.Label(body, text="", wraplength=420, justify=tk.LEFT)
        note.grid(row=5, column=0, columnspan=2, sticky="w", pady=(10, 0))
        buttons = ttk.Frame(body)
        buttons.grid(row=6, column=0, columnspan=2, sticky="e", pady=(12, 0))
        state = {"steps": [], "area": None}

        def choices():
            """The resolution list for the area (again when it changes): each step's size, the one nearest the screen's marked."""
            steps = self._export_steps(area.get())
            screen = max(1, 1 / self.scale) if self.scale else 1
            near = min(range(len(steps)), key=lambda i: abs(np.log2(steps[i][0] / screen)))
            labels = []
            for i, (step, _, _, w, h) in enumerate(steps):
                name = "Full resolution" if step == 1 else f"1/{step}"
                um = f", {e.pixel_um * step:.3g} µm/px" if e.pixel_um else ""
                labels.append(f"{name}: {w:,} x {h:,} px{um}" + ("  (about as on screen)" if area.get() == "view" and i == near else ""))
            res.configure(values=labels)
            if area.get() == "view":
                pick = near
            else:
                pick = next((i for i, s in enumerate(steps) if max(s[3], s[4]) <= 8000), len(steps) - 1)
            state["steps"] = steps
            res.current(pick)

        def jpeg_quality():
            """The Quality box's value, 1-100, or None if it isn't one."""
            try:
                v = int(quality.get().strip())
            except ValueError:
                return None
            return v if 1 <= v <= 100 else None

        def update(*_):
            if state["area"] != area.get():
                state["area"] = area.get()
                choices()
            vectors = (bar.get() and bool(e.pixel_um)) or (anns.get() and n_ann > 0)     # (what an SVG has as vectors)
            if not vectors and fmt.get() == "svg":
                fmt.set("png")
            fmt_buttons["svg"].configure(state=tk.NORMAL if vectors else tk.DISABLED)
            if fmt.get() == "jpeg":
                if not q_box.winfo_manager():
                    q_box.pack(side=tk.LEFT)
            elif q_box.winfo_manager():
                q_box.pack_forget()
            step, _, _, w, h = state["steps"][res.current()]
            q = self._quarter()
            fw, fh = (h, w) if q % 2 else (w, h)
            why = image_export.fits(fmt.get(), fw, fh)
            if not why and fmt.get() == "jpeg" and jpeg_quality() is None:
                why = "JPEG quality must be a whole number from 1 to 100"
            mb = fw * fh * 3 / 1e6
            size = f"{mb / 1000:.1f} GB" if mb >= 1000 else f"{mb:.0f} MB"
            text = f"{fw:,} x {fh:,} pixels ({size} uncompressed), turned and flipped as on screen."
            note.configure(text=text + (f"\n⚠ {why}." if why else ""), style="Warn.TLabel" if why else "TLabel")
            export_button.configure(state=tk.DISABLED if why else tk.NORMAL)

        def go():
            step, x0, y0, w, h = state["steps"][res.current()]
            ext = image_export.FORMATS[fmt.get()]
            suffix = "" if area.get() == "whole" else "_view"
            if e.tiff and not suffix:
                suffix = "_export"                  # (never the TIFF's own name)
            folder = self.settings.get("export_folder") or os.path.dirname(getattr(e, "xlif_path", "") or "") or None
            path = filedialog.asksaveasfilename(parent=dlg, title="Export as", defaultextension=ext, initialdir=folder,
                                                initialfile=f"{file_stem(e.name)}{suffix}{ext}",
                                                filetypes=[(dict(self.EXPORT_FORMATS)[fmt.get()], "*" + ext)])
            if not path or self._is_open_file(path, dlg):
                return
            q = jpeg_quality() or self.JPEG_QUALITY
            self.settings.update(export_area=area.get(), export_scale_bar=bar.get(), export_format=fmt.get(),
                                 export_folder=os.path.dirname(path))
            if fmt.get() == "jpeg":
                self.settings["export_jpeg_quality"] = q
            if n_ann:
                self.settings["export_annotations"] = anns.get()
            self._save_settings()
            shapes = self._export_shapes(step, x0, y0, w, h) if anns.get() and n_ann else []
            dlg.destroy()
            self._run_export(path, fmt.get(), step, x0, y0, w, h, bar.get() and bool(e.pixel_um), quality=q, shapes=shapes)

        export_button = ttk.Button(buttons, text="Export...", command=go)
        export_button.pack(side=tk.RIGHT)
        ttk.Button(buttons, text="Cancel", command=dlg.destroy).pack(side=tk.RIGHT, padx=(0, 6))
        area.trace_add("write", update)
        bar.trace_add("write", update)
        anns.trace_add("write", update)
        fmt.trace_add("write", update)
        quality.trace_add("write", update)
        res.bind("<<ComboboxSelected>>", update)
        update()
        dlg.bind("<Escape>", lambda ev: dlg.destroy())
        dlg.geometry(f"+{self.root.winfo_rootx() + 200}+{self.root.winfo_rooty() + 120}")
        self._keep_on_screen(dlg)
        self.export_dialog = dlg                # (for tests)
        return dlg

    def _is_open_file(self, path, parent):
        """True (and says so) if `path` is a file of an image or experiment open here: an export is a picture (8-bit color, contrast
        applied), and written over the original it would destroy its data."""
        name = os.path.basename(path).lower()
        mine = {f for e in self.entries.values() for f in e.all_files()} | {p["path"] for p in self.projects.values()}
        for f in mine:
            if os.path.basename(f).lower() != name:
                continue
            try:
                same = os.path.samefile(f, path)        # (also by another route to it: a drive letter, or the server's name)
            except OSError:
                same = os.path.normcase(os.path.abspath(f)) == os.path.normcase(os.path.abspath(path))
            if same:
                messagebox.showerror("Export", f"{os.path.basename(path)} is the original image, open in the viewer.\n\nAn export is an 8-bit "
                                               "color picture, so writing it there would destroy the original data. Choose another name.",
                                     parent=parent)
                return True
        return False

    def _run_export(self, path, fmt, step, x0, y0, w, h, scale_bar, quality=JPEG_QUALITY, shapes=()):
        """Write the export in a thread, with a window showing how far it has got and a Cancel button: the channels switched on read a
        band of rows at a time at `step` (each from the shown plane, max projection or extended focus: see OpenImage.row_reader), mixed
        in their colors and contrast, turned and mirrored as on screen (see image_export.export). quality: a JPEG's, 1-100. shapes:
        the annotations to include (see _export_shapes)."""
        img, z, e = self.img, self.z, self.img.entry
        on = [c for c, st in enumerate(self.ch_settings) if st["on"]]
        luts = make_luts(e.channels, self.ch_settings)
        quarter, flipped = self._quarter(), self._flipped()
        stop = threading.Event()
        state = {"done": 0, "total": h, "error": None, "finished": False, "result": None}
        readers = {}

        def read_band(r0, r1):
            arrays = [None] * len(e.channels)
            for c in on:
                if c not in readers:
                    readers[c] = img.row_reader(z, c)
                reader = readers[c]
                if reader is not None:
                    futures = [_READ_POOL.submit(reader.row, y0 + k * step, x0, w, step) for k in range(r0, r1)]
                    a = np.empty((r1 - r0, w), reader.out_dtype)
                    for i, f in enumerate(futures):
                        a[i] = f.result()
                else:                               # (a compressed plane: decoded whole, see OpenImage.plane)
                    p = img.plane(z, c, keep=False)
                    if p is None:
                        raise OSError(f"channel {c + 1} can't be read")
                    a = np.ascontiguousarray(p[y0 + r0 * step:y0 + r1 * step:step, x0:x0 + w * step:step])
                arrays[c] = a
            return composite(arrays, luts)

        def work():
            try:
                state["result"] = image_export.export(path, fmt, w, h, read_band, quarter, flipped,
                                                      e.pixel_um * step if e.pixel_um else None, scale_bar,
                                                      progress=lambda d, t: state.update(done=d, total=t), cancel=stop.is_set,
                                                      quality=quality, shapes=shapes)
            except image_export.Cancelled:
                pass
            except Exception as ex:
                state["error"] = ex
            finally:
                for r in readers.values():
                    if r is not None:
                        r.close()
                state["finished"] = True

        self.export_job = stop
        dlg = tk.Toplevel(self.root)
        dlg.title("Exporting")
        dlg.transient(self.root)
        dlg.resizable(False, False)
        body = ttk.Frame(dlg, padding=14)
        body.pack(fill=tk.BOTH, expand=True)
        label = ttk.Label(body, text=f"Exporting {os.path.basename(path)} ...", width=60)
        label.pack(anchor=tk.W)
        progress = ttk.Progressbar(body, length=420, maximum=1000)
        progress.pack(fill=tk.X, pady=(8, 8))
        ttk.Button(body, text="Cancel", command=stop.set).pack(side=tk.RIGHT)
        dlg.protocol("WM_DELETE_WINDOW", stop.set)
        dlg.geometry(f"+{self.root.winfo_rootx() + 220}+{self.root.winfo_rooty() + 160}")
        self._keep_on_screen(dlg)
        started = time.monotonic()
        threading.Thread(target=work, daemon=True).start()

        def poll():
            if not state["finished"]:
                progress["value"] = 1000 * state["done"] / max(1, state["total"])
                if stop.is_set():
                    label.configure(text="Stopping ...")
                self.root.after(150, poll)
                return
            dlg.destroy()
            self.export_job = None
            if state["error"] is not None:
                self.status.config(text="Export failed")
                messagebox.showerror("Export", f"The picture could not be exported:\n\n{state['error']}", parent=self.root)
                return
            if state["result"] is None:
                self.status.config(text="Export stopped; nothing was kept")
                return
            self.status.config(text=f"Exported {path} ({time.monotonic() - started:.0f} s)")
            if ask_choice(self.root, "Exported", f"Saved:\n\n{path}", [(REVEAL_LABEL, "show"), ("Close", None)]) == "show":
                reveal_in_file_manager(path)
        poll()

    def save_view(self):
        if self.last_view_rgb is None:
            return
        ims, left, top, (cw, ch), cols = self.last_view
        if len(ims) > 1:                    # (channels separated: the panels as they are on screen, side by side)
            rows = -(-len(ims) // cols)
            tiled = Image.new("RGB", (cols * cw + (cols - 1) * 2, rows * ch + (rows - 1) * 2), (58, 58, 58))
            for k, im in enumerate(ims):
                panel = Image.new("RGB", (cw, ch))
                panel.paste(im, (left, top))
                tiled.paste(panel, ((k % cols) * (cw + 2), (k // cols) * (ch + 2)))
            self.last_view_rgb = tiled
        path = filedialog.asksaveasfilename(parent=self.root, defaultextension=".png", filetypes=[("PNG", "*.png")],
                                            initialfile=f"{self.img.entry.name}.png")
        if path and not self._is_open_file(path, self.root):
            self.last_view_rgb.save(path)

    def run(self):
        self.root.mainloop()


class RoiManager:
    """A floating window listing the annotations (ImageJ ROIs, and the others) of the image on show by name, like ImageJ's ROI Manager. A
    click selects one on the image (several with Ctrl or Shift), moving the view there if it is off screen; a double-click zooms to it.
    What is selected, or under the mouse, on the image is so in the list too, and the other way round. The box on top keeps only the rows
    whose name has all the words typed. A click on a column's heading sorts by it, another the other way round, a third puts the list back
    in the image's order (kept in the settings)."""

    TYPES = {"rectangle": "Rectangle", "ellipse": "Oval", "line": "Line", "measure": "Measured line", "arrow": "Arrow", "text": "Text",
             "polygon": "Polygon", "polyline": "Open line", "other": "Other"}
    MARKED = {"dark": ("#6b5a1e", "#ffffff"), "light": ("#ffe08a", "#000000")}         # (the row under the mouse: background, text)

    def __init__(self, viewer):
        self.viewer = viewer
        root = viewer.root
        self.rows = {}              # the list's rows -> annotations
        self.row_of = {}            # id(annotation) -> row
        self.shown = self.marked = self.job = None
        self.ours = ()              # the rows selected by refresh, not by the user
        win = self.win = tk.Toplevel(root)
        win.title("ROI Manager")
        win.transient(root)                 # (kept above the viewer)
        win.configure(background=PAL["bg"])
        win.minsize(200, 200)
        win.geometry(on_screen_geometry(root, viewer.settings.get("roi_manager_geometry") or
                                        f"280x420+{root.winfo_rootx() + max(root.winfo_width() - 320, 0)}+{root.winfo_rooty() + 90}"))
        top = ttk.Frame(win)
        top.pack(fill=tk.X, padx=6, pady=(6, 4))
        ttk.Label(top, text="Search").pack(side=tk.LEFT)
        self.search = tk.StringVar(win)
        self.box = ttk.Entry(top, textvariable=self.search)
        self.box.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=4)
        self.clear = ttk.Button(top, text="✕", width=3, command=lambda: self.search.set(""))
        self.clear.pack(side=tk.LEFT)
        self.count = ttk.Label(win, style="Muted.TLabel", anchor=tk.W)
        self.count.pack(fill=tk.X, padx=6)
        bar = ttk.Frame(win)
        bar.pack(side=tk.BOTTOM, fill=tk.X, padx=6, pady=6)
        self.rename_button = ttk.Button(bar, text="Rename...", command=self.rename)
        self.rename_button.pack(side=tk.LEFT)
        self.delete_button = ttk.Button(bar, text="Delete", command=self.delete)
        self.delete_button.pack(side=tk.LEFT, padx=(6, 0))
        middle = ttk.Frame(win)
        middle.pack(fill=tk.BOTH, expand=True, padx=6, pady=(2, 0))
        t = self.tree = ttk.Treeview(middle, columns=("type",), selectmode="extended")
        self._headings()
        t.column("#0", width=170, minwidth=80)
        t.column("type", width=80, minwidth=40, stretch=False)
        scroll = ttk.Scrollbar(middle, command=t.yview)
        t.configure(yscrollcommand=scroll.set)
        scroll.pack(side=tk.RIGHT, fill=tk.Y)
        t.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        self.search.trace_add("write", lambda *_: self.refresh())
        t.bind("<<TreeviewSelect>>", self._picked)
        t.bind("<ButtonRelease-1>", self._clicked)
        t.bind("<Double-Button-1>", self._double)
        t.bind("<Motion>", lambda e: viewer.point_at_roi(self.rows.get(t.identify_row(e.y)), in_list=True))
        t.bind("<Leave>", lambda e: viewer.point_at_roi(None, in_list=True))
        t.bind("<Delete>", lambda e: self.delete())
        t.bind("<F2>", lambda e: self.rename())
        self.box.bind("<Escape>", lambda e: (self.search.set(""), "break")[1])
        self.box.bind("<Return>", lambda e: self._first())
        self.box.bind("<Down>", lambda e: self._first())
        win.bind(f"<{SHORTCUT}-z>", lambda e: viewer.undo_annotation())
        for key in ("y", "Shift-Z"):
            win.bind(f"<{SHORTCUT}-{key}>", lambda e: viewer.redo_annotation())
        win.bind(f"<{SHORTCUT}-f>", lambda e: self.box.focus_set())
        win.bind("<Configure>", self._moved)
        win.protocol("WM_DELETE_WINDOW", self.close)
        if viewer.dnd_files:
            win.drop_target_register(viewer.dnd_files)
            win.dnd_bind("<<Drop>>", viewer.on_drop)
        self.colors()
        self.refresh()

    def show(self):
        if self.win.state() == "iconic":
            self.win.deiconify()
        self.win.lift()
        self.refresh_soon()

    def close(self):
        if self.job is not None:
            self.win.after_cancel(self.job)
        self.viewer.roi_manager = None
        self.viewer.point_at_roi(None)
        self.viewer._save_settings()
        self.win.destroy()

    def _moved(self, event):
        if event.widget is self.win and self.win.state() == "normal":
            self.viewer.settings["roi_manager_geometry"] = self.win.geometry()         # (written with the other settings)

    def colors(self):
        back, text = self.MARKED[self.viewer.theme]
        self.tree.tag_configure("marked", background=back, foreground=text)

    # --- the list

    HEADINGS = {"#0": "Name", "type": "Type"}

    def _order(self):
        """(the column sorted by: a key of HEADINGS, or None for the image's order; whether the other way round)"""
        order = self.viewer.settings.get("roi_manager_sort")
        if isinstance(order, (list, tuple)) and len(order) == 2 and order[0] in self.HEADINGS:
            return order[0], bool(order[1])
        return None, False

    def _headings(self):
        """The columns' headings, with an arrow on the one sorted by."""
        by, down = self._order()
        for c, text in self.HEADINGS.items():
            self.tree.heading(c, text=text + ((" ▼" if down else " ▲") if c == by else ""), anchor=tk.W,
                              command=lambda c=c: self.sort_by(c))

    def sort_by(self, column):
        """A heading was clicked: sorted by it; by it already, the other way round; then in the image's order again."""
        by, down = self._order()
        self.viewer.settings["roi_manager_sort"] = ([column, False] if by != column else [column, True] if not down else None)
        self._headings()
        self.shown = None                           # (listed anew, from the top)
        self.refresh()

    def _sorted(self, rows):
        """[(annotation, name)] in the order chosen: names by the numbers in them ("cell 9" before "cell 10"), types then by name."""
        by, down = self._order()
        if by is None:
            return rows

        def name_key(row):
            return [int(p) if k % 2 else p for k, p in enumerate(re.split(r"(\d+)", row[1].casefold()))]
        rows = sorted(rows, key=name_key, reverse=down and by == "#0")
        if by == "type":
            rows.sort(key=lambda row: self.TYPES.get(row[0].kind, row[0].kind).casefold(), reverse=down)
        return rows

    def _annotations(self):
        img = self.viewer.img
        return img.entry.annotations if img is not None and img.entry.ann_um else []

    def refresh_soon(self):
        """refresh, once things have settled (asked for with every drawing of the annotations: while panning, dragging...)."""
        if self.job is None:
            self.job = self.win.after(40, self.refresh)

    def refresh(self):
        """The list and its selection as the image on show has them now."""
        if self.job is not None:
            self.win.after_cancel(self.job)
            self.job = None
        viewer, t = self.viewer, self.tree
        if viewer.ann_drag:                         # (being moved or drawn: once it is let go of)
            self.refresh_soon()
            return
        anns = self._annotations()
        entry = viewer.img.entry if viewer.img is not None else None
        words = self.search.get().casefold().split()
        rows = [(a, roi_name(entry, a)) for a in anns]
        shown = self._sorted([(a, name) for a, name in rows if all(w in name.casefold() for w in words)])
        now = (id(entry), [(id(a), name, a.kind) for a, name in shown])
        if now != self.shown:
            top = t.yview()[0] if self.shown is not None and self.shown[0] == now[0] else 0
            self.shown = now
            t.delete(*t.get_children())
            self.rows = {t.insert("", tk.END, text=name, values=(self.TYPES.get(a.kind, a.kind),)): a for a, name in shown}
            self.row_of = {id(a): i for i, a in self.rows.items()}
            self.marked = None
            self.ours = ()                          # (emptied here, not by the user: what is selected on the image stays so)
            t.yview_moveto(top)
            self.mark(viewer.roi_over, scroll=False)
        self.count.configure(text="No image open" if entry is None else f"{entry.name}: " + (
            f"{len(shown)} of {len(rows)}" if words else f"{len(rows) or 'no'} ROI{'s' * (len(rows) != 1)}"))
        chosen = viewer._selection() if entry is not None else []
        ids = tuple(self.row_of[id(a)] for a in chosen if id(a) in self.row_of)
        if set(ids) != set(t.selection()):
            self.ours = ids
            t.selection_set(ids)
            if ids:
                t.see(ids[0])
        self._buttons(chosen)

    def _buttons(self, chosen):
        self.delete_button.configure(state=tk.NORMAL if chosen else tk.DISABLED)
        self.rename_button.configure(state=tk.NORMAL if self._nameable(chosen) else tk.DISABLED)

    def _nameable(self, chosen):
        """One that can be given a name: not a text (it is its own), nor a LAS X image's (LAS X's files have no place for names)."""
        return len(chosen) == 1 and chosen[0].kind != "text" and self.viewer.img.entry.side_source is not None

    def mark(self, a, scroll=True):
        """Color the row of the annotation under the mouse (None: no row)."""
        row = self.row_of.get(id(a)) if a is not None else None
        if row == self.marked:
            return
        if self.marked is not None and self.tree.exists(self.marked):
            self.tree.item(self.marked, tags=())
        self.marked = row
        if row is not None:
            self.tree.item(row, tags=("marked",))
            if scroll:
                self.tree.see(row)

    # --- what the user does in it

    def _picked(self, event=None):
        """The selection in the list changed: the same on the image (unless it came from there: see refresh)."""
        ids = self.tree.selection()
        if set(ids) == set(self.ours):
            return
        self.ours = ids
        viewer = self.viewer
        if viewer.img is None:
            return
        if not viewer.show_annotations.get():
            viewer.show_annotations.set(True)
            viewer.on_annotations_toggle()
        chosen = [self.rows[i] for i in ids if i in self.rows]
        viewer._set_selection(chosen)
        viewer._draw_annotations()
        self._buttons(chosen)
        if len(chosen) == 1:
            viewer.go_to_roi(chosen[0])

    def _clicked(self, event):
        """A click on the row selected already: its outline in view again."""
        a = self.rows.get(self.tree.identify_row(event.y))
        if a is not None and self.viewer._selection() == [a]:
            self.viewer.go_to_roi(a)

    def _double(self, event):
        a = self.rows.get(self.tree.identify_row(event.y))
        if a is not None:
            self.viewer.go_to_roi(a, zoom=True)

    def _first(self):
        """Enter or Down in the search box: the first ROI found."""
        rows = self.tree.get_children()
        if rows:
            self.tree.focus_set()
            self.tree.focus(rows[0])
            self.tree.selection_set(rows[0])
        return "break"

    def delete(self):
        if self.viewer.img is not None:
            self.viewer.delete_annotation()

    def rename(self):
        viewer = self.viewer
        chosen = viewer._selection()
        if not self._nameable(chosen):
            return
        a, entry = chosen[0], viewer.img.entry
        name = simpledialog.askstring("Rename ROI", "Name:", initialvalue=roi_name(entry, a), parent=self.win)
        if name is None or viewer.img is None or viewer.img.entry is not entry or a not in entry.annotations:
            return
        name = name.strip()
        if name == a.label or (not a.label and name == roi_name(entry, a)):
            return
        viewer._remember()
        if name:
            a.attrs["roiLabel"] = name
        else:
            a.attrs.pop("roiLabel", None)           # (back to its place)
        viewer._changed()


class LutChooser:
    """A channel's swatch menu, or a right-click on its slider: choose its colour map, as in LAS X's dialog. Left, LAS X's maps (LUT_ORDER) with a
    strip showing each; right, a colour picker (hue x saturation, and brightness) for any colour, stored as LAS X does, as
    "Gradient (r,g,b)". The choice shows on the image at once; This section / This sequence (the same channel in every section of
    the LAS X folder it is in: "Sequence 001", say, not the slide's overview in "Additional Data") / All sections (... of the
    project) applies it (undoable, written by Save); Cancel, or closing the window, puts the channel back as it was."""

    ROW, STRIP_W, SQUARE = 20, 100, 180

    def __init__(self, viewer, channel):
        self.v, self.i = viewer, channel
        self.entry = viewer.img.entry
        self.ch = self.entry.channels[channel]
        self.original = self.ch.lut
        win = self.win = tk.Toplevel(viewer.root)
        win.title(f"Color map - channel {channel + 1} ({self.ch.name}), {self.entry.name}")
        win.transient(viewer.root)
        win.resizable(False, False)
        win.geometry(f"+{viewer.root.winfo_rootx() + 220}+{viewer.root.winfo_rooty() + 120}")
        body = ttk.Frame(win, padding=10)
        body.pack(fill=tk.BOTH, expand=True)
        left = ttk.Frame(body)
        left.pack(side=tk.LEFT, fill=tk.Y)
        self.list = tk.Canvas(left, width=self.STRIP_W + 130, height=self.ROW * 16, highlightthickness=0, background=PAL["field"])
        bar = ttk.Scrollbar(left, orient=tk.VERTICAL, command=self.list.yview)
        self.list.configure(yscrollcommand=bar.set, scrollregion=(0, 0, 1, self.ROW * len(LUT_ORDER)))
        self.list.pack(side=tk.LEFT, fill=tk.Y)
        bar.pack(side=tk.LEFT, fill=tk.Y)
        self.strips = []
        for k, name in enumerate(LUT_ORDER):
            table, under, over = lut_table(name)
            rgb = (table[np.linspace(0, 255, self.STRIP_W).astype(int)] * 255).astype(np.uint8)
            if under is not None:
                rgb[:2] = under * 255
            if over is not None:
                rgb[-2:] = over * 255
            photo = ImageTk.PhotoImage(Image.fromarray(np.repeat(rgb[None], self.ROW - 6, axis=0)), master=self.list)
            self.strips.append(photo)
            y = k * self.ROW
            self.list.create_image(4, y + 3, anchor=tk.NW, image=photo, tags=(f"row{k}",))
            self.list.create_text(self.STRIP_W + 12, y + self.ROW / 2, anchor=tk.W, text=name, fill=PAL["field_fg"], tags=(f"row{k}",))
        self.list.bind("<Button-1>", lambda e: self._pick_row(self.list.canvasy(e.y)))
        self.list.bind("<MouseWheel>", lambda e: self.list.yview_scroll(-round(wheel_notches(e.delta)), "units"))
        right = ttk.Frame(body, padding=(14, 0, 0, 0))
        right.pack(side=tk.LEFT, fill=tk.Y)
        ttk.Label(right, text="Any color:").pack(anchor=tk.W)
        self.square = tk.Canvas(right, width=self.SQUARE, height=self.SQUARE, highlightthickness=0, cursor="crosshair")
        self.square.pack(pady=(2, 6))
        h, s = np.meshgrid(np.linspace(0, 255, self.SQUARE), np.linspace(255, 0, self.SQUARE))
        hsv = np.stack([h, s, np.full_like(h, 255)], axis=-1).astype(np.uint8)
        self.square_photo = ImageTk.PhotoImage(Image.fromarray(hsv, "HSV").convert("RGB"), master=self.square)
        self.square.create_image(0, 0, anchor=tk.NW, image=self.square_photo)
        for ev in ("<Button-1>", "<B1-Motion>"):
            self.square.bind(ev, self._pick_square)
        ttk.Label(right, text="Brightness").pack(anchor=tk.W)
        self.value = tk.DoubleVar(win, 100)
        ttk.Scale(right, from_=10, to=100, variable=self.value, command=lambda v: self._custom()).pack(fill=tk.X)
        self.preview = tk.Canvas(right, width=self.SQUARE, height=14, highlightthickness=0)
        self.preview.pack(pady=(8, 2))
        self.name_label = ttk.Label(right, text="")
        self.name_label.pack(anchor=tk.W)
        self.hs = None                              # (the custom colour's hue and saturation, 0-1)
        m = GRADIENT.fullmatch(self.original.strip())
        if m:
            import colorsys
            h_, s_, v_ = colorsys.rgb_to_hsv(*(int(c) / 255 for c in m.groups()))
            self.hs = (h_, s_)
            self.value.set(max(10, v_ * 100))
        buttons = ttk.Frame(win, padding=(10, 0, 10, 10))
        buttons.pack(fill=tk.X)
        ttk.Button(buttons, text="Cancel", command=self.cancel).pack(side=tk.RIGHT)
        ttk.Button(buttons, text="All sections", command=lambda: self.apply(True)).pack(side=tk.RIGHT, padx=(0, 6))
        self.folder = self._folder()
        if self.folder is not None:                 # (in a folder of the project, not at its top: else the same as All sections)
            seq = ttk.Button(buttons, text="This sequence", command=lambda: self.apply("folder"))
            seq.pack(side=tk.RIGHT, padx=(0, 6))
            n = len(self._folder_entries())
            Tooltip(seq, f"The same channel in every section of {viewer.tree.item(self.folder, 'text').strip() or 'this folder'} "
                         f"({n} section{'s' * (n != 1)}), and not in the project's other folders (its slide overview, say).")
        ttk.Button(buttons, text="This section", command=lambda: self.apply(False)).pack(side=tk.RIGHT, padx=(0, 6))
        ttk.Label(buttons, text="Use for:").pack(side=tk.RIGHT, padx=(0, 8))
        win.protocol("WM_DELETE_WINDOW", self.cancel)
        win.bind("<Escape>", lambda e: self.cancel())
        self._show(self.original)
        hold_input(win)

    def _show(self, name):
        """Show `name` as the choice: on the image, the channel's swatch and slider, the list's highlight and the preview bar."""
        self.ch.lut = name
        v, i = self.v, self.i
        if v.img is not None and v.img.entry is self.entry and i < len(v.ch_widgets):
            on, slider, swatch = v.ch_widgets[i]
            swatch.color = v._swatch_color(i)
            slider.set_color(swatch.color)
            v._show_channel_state(i)
            v.redraw()
        self.list.delete("sel")
        if name in LUT_ORDER:
            k = LUT_ORDER.index(name)
            self.list.create_rectangle(1, k * self.ROW + 1, self.STRIP_W + 128, (k + 1) * self.ROW - 1, outline=PAL["selected"], width=2,
                                       tags="sel")
        table, _, _ = lut_table(name)
        rgb = (table[np.linspace(0, 255, self.SQUARE).astype(int)] * 255).astype(np.uint8)
        self.bar_photo = ImageTk.PhotoImage(Image.fromarray(np.repeat(rgb[None], 14, axis=0)), master=self.preview)
        self.preview.delete("all")
        self.preview.create_image(0, 0, anchor=tk.NW, image=self.bar_photo)
        self.name_label.configure(text=name)

    def _pick_row(self, y):
        k = int(y // self.ROW)
        if 0 <= k < len(LUT_ORDER):
            self._show(LUT_ORDER[k])

    def _pick_square(self, event):
        x, y = min(max(event.x, 0), self.SQUARE - 1), min(max(event.y, 0), self.SQUARE - 1)
        self.hs = (x / (self.SQUARE - 1), 1 - y / (self.SQUARE - 1))
        self._custom()

    def _custom(self):
        """The colour picked in the square, at the brightness set: "Gradient (r,g,b)"."""
        if self.hs is None:
            return
        import colorsys
        r, g, b = (round(c * 255) for c in colorsys.hsv_to_rgb(self.hs[0], self.hs[1], float(self.value.get()) / 100))
        self._show(f"Gradient ({r},{g},{b})")

    def _folder(self):
        """The list's item for the LAS X folder (a "Sequence 001") this section is in, or None if it is at the top of its project."""
        v = self.v
        item = v._item_of(self.entry)
        parent = v.tree.parent(item) if item else ""
        return parent if parent and parent not in v.projects else None

    def _folder_entries(self):
        """The sections in that folder (in its own folders too)."""
        v = self.v
        if self.folder is None:
            return []
        under = set()

        def walk(node):
            for child in v.tree.get_children(node):
                under.add(child)
                walk(child)
        walk(self.folder)
        return [e for i, e in v.entries.items() if i in under]

    def apply(self, everywhere):
        """Use the choice for this section; for the same channel of every section of its folder ("folder": a LAS X sequence); or of
        every section of this project (True). An image whose channel has the map already is left as it is. Undoable (Ctrl+Z), and
        written into each image's .xlif by Save. (A channel's name is changed elsewhere: double-click it above its swatch, see
        XlefViewer.rename_channel.)"""
        name = self.ch.lut
        changes = [(self.entry, self.i, self.original)] if name != self.original else []
        if everywhere:
            if everywhere == "folder":
                others = self._folder_entries()
            else:
                pid = self.v._project_of(self.v._item_of(self.entry))
                others = list(self.v._entries_of(pid).values()) if pid else []
            for e in others:
                if e is not self.entry and len(e.channels) > self.i and e.channels[self.i].lut != name:
                    changes.append((e, self.i, e.channels[self.i].lut))
                    e.channels[self.i].lut = name
        self.win.destroy()
        if changes:
            self.v._did("lut", changes)
            self.v._luts_changed({e for e, _, _ in changes})
            n = len({e for e, _, _ in changes})
            self.v.status.config(text=f"Channel {self.i + 1} shown as {name} in {n} section{'s' * (n != 1)}: not saved yet "
                                      f"(Save writes it; Ctrl+Z undoes it)")

    def cancel(self):
        self._show(self.original)
        self.win.destroy()


SAVE_XLEF_LABELS = {".lif": "Save as .xlef (for faster editing)...", ".czi": "Save as .xlef...", ".jpx": "Save as .xlef..."}
XLEF_COPY_RATE = 100e6      # bytes/s copying a .lif to an .xlef beside it, for the estimate (measured 2026-11: ~110 MB/s on one hard disk)
PYRAMID_LATER_TIP = ("If this button is clicked, this experiment won't be offered pyramids again when opened. You can still make them later by "
                     "right-clicking the experiment in the list.")


class JpxChannelDialog:
    """What a .jpx's new channel is to be in the new stack: one more, or in the place of the one it was made from; and its color. result:
    (replace, (r, g, b)), or None if cancelled."""

    def __init__(self, parent, path, base_name, name):
        self.result = None
        self.stack = stack = jpx_reader.stack(path)
        n, name = stack.sizes[0][2], jpx_add_channel.plain_name(name)
        used = [tuple(c) for c in stack.colors[:n]]
        self.color = next((c for c in ((255, 0, 255), (0, 255, 255), (255, 255, 0), (255, 128, 0)) if c not in used), (255, 255, 255))
        i = next((i for i, c in enumerate(stack.names[:n]) if c.strip() == base_name), None)
        self.base_color = used[i] if i is not None and i < len(used) else self.color
        dlg = self.dlg = tk.Toplevel(parent)
        dlg.title("Save as a new .jpx")
        dlg.transient(parent)
        dlg.resizable(False, False)
        body = ttk.Frame(dlg, padding=14)
        body.pack(fill=tk.BOTH, expand=True)
        ttk.Label(body, text=f"Put \"{name}\" into the new stack:").pack(anchor=tk.W)
        self.replace = tk.BooleanVar(dlg, False)
        ttk.Radiobutton(body, text=f"As one more channel ({n + 1} in all)", value=False, variable=self.replace, command=self.show).pack(
            anchor=tk.W, pady=(6, 0))
        ttk.Radiobutton(body, text=f"In place of \"{base_name}\" ({n} channels, as now)", value=True, variable=self.replace, command=self.show).pack(
            anchor=tk.W, pady=(2, 0))
        row = ttk.Frame(body)
        row.pack(anchor=tk.W, pady=(8, 0))
        ttk.Label(row, text="Its color").pack(side=tk.LEFT)
        self.swatch = ColorButton(row, text="      ", bd=2, cursor="hand2", command=self.pick_color)
        self.swatch.keep_colors = True
        self.swatch.pack(side=tk.LEFT, padx=(8, 0))
        self.note = ttk.Label(body, wraplength=460, justify=tk.LEFT)
        self.note.pack(anchor=tk.W, pady=(10, 0))
        ttk.Label(body, wraplength=460, justify=tk.LEFT, style="Muted.TLabel",
                  text="The original .jpx is not changed. Section names, pixel size, spacing and alignment go along; annotations and marked cells "
                       "stay with the original. Align the sections first: one that is edited in the Section Assembler afterwards is "
                       "drawn from its scan again, without this channel.").pack(anchor=tk.W, pady=(8, 0))
        row = ttk.Frame(body)
        row.pack(fill=tk.X, pady=(12, 0))
        ttk.Button(row, text="Cancel", command=dlg.destroy).pack(side=tk.RIGHT)
        ttk.Button(row, text="Save as...", command=self.accept).pack(side=tk.RIGHT, padx=(0, 6))
        dlg.bind("<Return>", lambda e: self.accept())
        dlg.bind("<Escape>", lambda e: dlg.destroy())
        self.picked = {}                     # (replace: the color picked for it)
        self.show()
        dlg.update_idletasks()
        x, y = parent.winfo_rootx() + 160, parent.winfo_rooty() + 100
        left, top, right, bottom = monitor_area(parent, x, y)
        dlg.geometry(f"+{max(left, min(x, right - dlg.winfo_reqwidth() - 20))}+{max(top, min(y, bottom - dlg.winfo_reqheight() - 60))}")
        hold_input(dlg)
        parent.wait_window(dlg)

    def chosen(self):
        replace = self.replace.get()
        return self.picked.get(replace, self.base_color if replace else self.color)

    def show(self):
        replace = self.replace.get()
        color = "#%02x%02x%02x" % self.chosen()
        self.swatch.config(bg=color, activebackground=color)
        minutes = jpx_add_channel.seconds(self.stack, replace) / 60
        n = len(self.stack.sections)
        self.note.config(text=f"{n} section{'s' * (n != 1)}: up to {size_text(jpx_add_channel.needed_bytes(self.stack, replace))}, and "
                              + (f"roughly {round(minutes)} minutes." if minutes >= 1.5 else "about a minute."))

    def pick_color(self):
        from tkinter import colorchooser
        rgb, _ = colorchooser.askcolor(color="#%02x%02x%02x" % self.chosen(), parent=self.dlg, title="The new channel's color")
        if rgb is not None:
            self.picked[self.replace.get()] = tuple(int(v) for v in rgb)
            self.show()

    def accept(self):
        self.result = self.replace.get(), self.chosen()
        self.dlg.destroy()


class JpxCopyDialog:
    """Which sections of a .jpx to save as an .xlef, and whether without the blank canvas around them; with the room they take, exact once
    each has been looked at (in the background). result: (entries, trim, bytes), or None if cancelled."""

    def __init__(self, parent, path, entries, selected):
        self.entries, self.result = entries, None
        self.stack, self.boxes, self.stop = jpx_reader.stack(path), {}, threading.Event()
        dlg = self.dlg = tk.Toplevel(parent)
        dlg.title("Save as .xlef: which sections?")
        dlg.transient(parent)
        body = ttk.Frame(dlg, padding=14)
        body.pack(fill=tk.BOTH, expand=True)
        ttk.Label(body, text="Sections to copy (Ctrl+click or Shift+click picks several):").pack(anchor=tk.W)
        holder = ttk.Frame(body)
        holder.pack(fill=tk.BOTH, expand=True, pady=(4, 6))
        self.list = tk.Listbox(holder, selectmode=tk.EXTENDED, exportselection=False, width=60, height=min(max(len(entries), 4), 18))
        bar = ttk.Scrollbar(holder, command=self.list.yview)
        self.list.configure(yscrollcommand=bar.set)
        bar.pack(side=tk.RIGHT, fill=tk.Y)
        self.list.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        for k, e in enumerate(entries):
            self.list.insert(tk.END, f"{k + 1}.  {e.name}")
            if not selected or len(selected) == 1 or e in selected:      # (one is always selected, being on show: then all)
                self.list.selection_set(k)
        row = ttk.Frame(body)
        row.pack(fill=tk.X)
        ttk.Button(row, text="All", width=6, command=lambda: (self.list.selection_set(0, tk.END), self.count())).pack(side=tk.LEFT)
        ttk.Button(row, text="None", width=6, command=lambda: (self.list.selection_clear(0, tk.END), self.count())).pack(side=tk.LEFT, padx=6)
        self.trim = tk.BooleanVar(dlg, True)
        check = ttk.Checkbutton(body, text="Trim the blank borders", variable=self.trim, command=self.count)
        check.pack(anchor=tk.W, pady=(8, 0))
        Tooltip(check, "Every section of a .jpx is on a canvas of the same size, much of it empty. Trimmed, each image is only as large as its "
                       "section, which takes less room. Not trimmed, the sections stay lined up with one another.")
        self.note = ttk.Label(body, text="")
        self.note.pack(anchor=tk.W, pady=(8, 0))
        row = ttk.Frame(body)
        row.pack(fill=tk.X, pady=(12, 0))
        ttk.Button(row, text="Cancel", command=self.close).pack(side=tk.RIGHT)
        self.go = ttk.Button(row, text="Next...", command=self.accept)
        self.go.pack(side=tk.RIGHT, padx=(0, 6))
        self.list.bind("<<ListboxSelect>>", lambda e: self.count())
        dlg.bind("<Return>", lambda e: self.accept())
        dlg.bind("<Escape>", lambda e: self.close())
        dlg.protocol("WM_DELETE_WINDOW", self.close)
        dlg.update_idletasks()
        x, y = parent.winfo_rootx() + 160, parent.winfo_rooty() + 80
        left, top, right, bottom = monitor_area(parent, x, y)
        dlg.geometry(f"+{max(left, min(x, right - dlg.winfo_reqwidth() - 20))}+{max(top, min(y, bottom - dlg.winfo_reqheight() - 60))}")
        self.thread = threading.Thread(target=self.measure, daemon=True)
        self.thread.start()
        self.count()
        self.poll()
        hold_input(dlg)
        parent.wait_window(dlg)

    def measure(self):
        for e in self.entries:
            if self.stop.is_set():
                return
            try:
                self.boxes[e.vsi[1]] = self.stack.content_box(e.vsi[1])
            except Exception:                        # (unreadable: the copy will say so)
                self.boxes[e.vsi[1]] = (0, 0, e.width, e.height)

    def poll(self):
        if self.dlg.winfo_exists():
            self.count()
            if self.thread.is_alive() or len(self.boxes) < len(self.entries) and not self.stop.is_set():
                self.dlg.after(200, self.poll)

    def picked(self):
        return [self.entries[k] for k in self.list.curselection()]

    def size(self):
        """(bytes the copy takes, whether that is exact by now: a section not looked at yet counts whole)."""
        total, exact = 0, True
        for e in self.picked():
            p = czi_to_xlef.picture(e)
            if self.trim.get():
                box = self.boxes.get(e.vsi[1])
                exact = exact and box is not None
                p.width, p.height = box[2:] if box else (e.width, e.height)
            total += czi_to_xlef.needed_bytes([p])
        return total, exact

    def count(self):
        n, (total, exact) = len(self.list.curselection()), self.size()
        self.note.configure(text=f"{n} section{'s' * (n != 1)}: {'about' if exact else 'at most'} {size_text(total)}" if n else "No section picked")
        self.go.configure(state=tk.NORMAL if n else tk.DISABLED)

    def accept(self):
        if self.picked():
            self.result = self.picked(), self.trim.get(), self.size()[0]
            self.close()

    def close(self):
        self.stop.set()
        self.dlg.destroy()


def _saved_tops(xlif_path):
    """The highest value of each channel an .xlif just written says (see czi_to_xlef)."""
    return [round(float(d.get("Max"))) for d in ET.parse(xlif_path).getroot().iter("ChannelDescription")]


def read_plane_whole(entry, z, c, progress=None):
    """Plane (z, c) of an ImageEntry, whole (a memory map when the file allows it, else read in full: see read_whole for progress)."""
    if entry.vsi:
        return vsi_reader.read(*entry.vsi, c, z, (0, 0, entry.width, entry.height))
    path, page = entry.files[(z, c)], entry.pages.get((z, c))
    try:
        a = memmap_plane(path, page)
    except (ValueError, OSError):
        try:
            a = read_whole(path, page, progress)
        except (ValueError, OSError) as e:      # (name the file: a damaged one is otherwise only "not a TIFF file: header=...")
            if isinstance(e, OSError) and (is_online_only(path) or getattr(e, "errno", None) == 22):
                # (Windows: reading a OneDrive file that isn't on this computer fails with EINVAL when OneDrive can't fetch it)
                raise OSError(f"{path}: OneDrive couldn't download this file ({e}). Check that OneDrive is running and not "
                              "paused, or set the folder to \"Always keep on this device\" and let it finish, then try again.") from e
            raise ValueError(f"{path}: {e}") from e
    while a.ndim > 2:
        a = a[z if a.shape[0] == entry.nz else 0]
    return a


def ask_choice(parent, title, message, choices, check=None):
    """A question with a button for each of `choices` [(label, value) or (label, value, tooltip)], the first the default (Return);
    Escape or closing gives None. check: the text of a checkbox under the message; the result is then (value, whether it was ticked)."""
    dlg = tk.Toplevel(parent)
    dlg.title(title)
    dlg.transient(parent)
    dlg.resizable(False, False)
    body = ttk.Frame(dlg, padding=14)
    body.pack(fill=tk.BOTH, expand=True)
    ttk.Label(body, text=message, wraplength=520, justify=tk.LEFT).pack(anchor=tk.W)
    ticked = tk.BooleanVar(dlg, False)
    if check:
        ttk.Checkbutton(body, text=check, variable=ticked).pack(anchor=tk.W, pady=(12, 0))
    bar = ttk.Frame(body)
    bar.pack(fill=tk.X, pady=(14, 0))
    result = []

    def pick(value):
        result.append(value)
        dlg.destroy()
    buttons = [ttk.Button(bar, text=c[0], command=lambda v=c[1]: pick(v)) for c in choices]
    for b, c in zip(reversed(buttons), reversed(choices)):
        b.pack(side=tk.RIGHT, padx=(6, 0))
        if len(c) > 2:
            Tooltip(b, c[2])
    buttons[0].focus_set()
    dlg.bind("<Return>", lambda e: pick(choices[0][1]))
    dlg.bind("<Escape>", lambda e: pick(None))
    dlg.geometry(f"+{parent.winfo_rootx() + 140}+{parent.winfo_rooty() + 100}")
    hold_input(dlg)
    parent.wait_window(dlg)
    value = result[0] if result else None
    return (value, ticked.get()) if check else value


def damage_pictures(now, repaired, beside, side):
    """Pictures of a damaged pyramid level for ask_repairs: ([whole ones], [close-ups of where it is worst]), each [as it is, repaired, the good level
    beside it] as `side` x `side` PIL images or None; the whole ones with a frame around the close-up's place."""
    base = repaired if repaired is not None else beside if beside is not None else now
    if base is None:
        return [None] * 3, [None] * 3
    h, w = (now if now is not None else base).shape
    lo, hi = np.percentile(base[::4, ::4], (1, 99.7))
    table = (np.clip((np.arange(256) - lo) / max(1.0, hi - lo), 0, 1) ** .7 * 255).astype(np.uint8)
    y, x, part = h // 2, w // 2, min(side, h, w)
    good = repaired
    if good is None and beside is not None:
        good = np.asarray(Image.fromarray(beside).resize((w, h), Image.BILINEAR))
    if now is not None and good is not None and good.shape == now.shape and h >= 32 and w >= 32:      # (the worst 32 x 32 pixels)
        d = np.abs(now.astype(np.int16) - good)[:h // 32 * 32, :w // 32 * 32].reshape(h // 32, 32, w // 32, 32).sum((1, 3))
        y, x = (int(v) * 32 + 16 for v in np.unravel_index(int(d.argmax()), d.shape))
    y, x = min(max(0, y - part // 2), h - part), min(max(0, x - part // 2), w - part)
    whole, close = [], []
    for a in (now, repaired, beside):
        if a is None:
            whole.append(None)
            close.append(None)
            continue
        s = a.shape[1] / w                      # (the level beside it is half or twice the size)
        im = Image.fromarray(table[a])
        box = [int(v * s) for v in (x, y, x + part, y + part)]
        close.append(im.crop((box[0], box[1], max(box[2], box[0] + 1), max(box[3], box[1] + 1))).resize((side, side), Image.NEAREST))
        k = side / max(im.size)
        im = im.resize((max(1, round(im.width * k)), max(1, round(im.height * k))), Image.BOX if k < 1 else Image.NEAREST).convert("RGB")
        f = k * s
        ImageDraw.Draw(im).rectangle([x * f, y * f, min(im.width - 1, (x + part) * f), min(im.height - 1, (y + part) * f)], outline=(255, 210, 0))
        whole.append(im)
    return whole, close


def ask_repairs(parent, found, compare, keep_on_screen, side=280):
    """Shows damaged pyramid files, one at a time: as they are, as they would be when repaired, and a good level beside them. found:
    [pyramid_check.Found]; compare(one of them): pyramid_check.comparison's answer (called in a thread). The files ticked when Repair is pressed:
    {Found: {level numbers}}, or None."""
    rows = [(f, k) for f in found for k in sorted(f.bad)]
    ticked = {i for i, (f, k) in enumerate(rows) if k in f.can}
    dlg = tk.Toplevel(parent)
    dlg.title("Repair pyramids")
    dlg.transient(parent)
    dlg.resizable(False, False)
    body = ttk.Frame(dlg, padding=14)
    body.pack(fill=tk.BOTH, expand=True)
    ttk.Label(body, text="Check that the file is broken, and that the repair is right, before it is written. Click a file to see it; click its box to "
                         "leave it out. The damaged files are kept.", wraplength=3 * side, justify=tk.LEFT).pack(anchor=tk.W)
    box = ttk.Frame(body)
    box.pack(fill=tk.X, pady=(10, 0))
    tree = ttk.Treeview(box, show="tree", selectmode="browse", height=min(6, max(2, len(rows))))
    scroll = ttk.Scrollbar(box, command=tree.yview)
    tree.configure(yscrollcommand=scroll.set)
    scroll.pack(side=tk.RIGHT, fill=tk.Y)
    tree.pack(side=tk.LEFT, fill=tk.X, expand=True)
    grid = ttk.Frame(body)
    grid.pack(pady=(10, 0))
    heads = [ttk.Label(grid, text=t) for t in ("As it is now", "Repaired", "Good copy beside it")]
    blank = ImageTk.PhotoImage(Image.new("RGB", (side, side), (40, 40, 40)), master=dlg)
    cells = [[ttk.Label(grid, image=blank, compound=tk.CENTER, foreground="white", anchor=tk.CENTER) for _ in range(3)] for _ in range(2)]
    for c in range(3):
        heads[c].grid(row=0, column=c, sticky=tk.W, padx=3)
        for r in range(2):
            cells[r][c].grid(row=r + 1, column=c, padx=3, pady=3)
    ttk.Label(body, text="Above: the whole picture. Below: the part in the yellow frame, where the damage is worst.", style="Muted.TLabel").pack(anchor=tk.W)
    bar = ttk.Frame(body)
    bar.pack(fill=tk.X, pady=(12, 0))
    ttk.Button(bar, text="Cancel", command=lambda: dlg.destroy()).pack(side=tk.RIGHT, padx=(6, 0))
    go = ttk.Button(bar)
    go.pack(side=tk.RIGHT)
    result, answers, asked, seen = [], {}, set(), {}      # (answers: of compare, or its error, for each Found; seen: the pictures shown)

    def name(i):
        f, k = rows[i]
        mark = "      " if k not in f.can else "\u2611  " if i in ticked else "\u2610  "
        x = f.bad[k]
        return (f"{mark}{f.entry.name}: {f.entry.channels[f.key[1]].name}" + (f", plane {f.key[0] + 1}" if f.entry.nz > 1 else "") + f", 1/{2 << k} size: "
                + ("can't be read" if x is None else "less than 1% damaged" if x < .01 else f"{100 * x:.0f}% damaged")
                + ("" if k in f.can else " (can't be repaired)"))

    def refresh():
        for i in range(len(rows)):
            tree.item(str(i), text=name(i))
        go.config(text=f"Repair {len(ticked)} file{'s' * (len(ticked) != 1)}", state=tk.NORMAL if ticked else tk.DISABLED)

    def toggle(i):
        if rows[i][1] in rows[i][0].can:
            ticked.symmetric_difference_update({i})
            refresh()

    def clicked(event):
        i = tree.identify_row(event.y)
        if i and tree.bbox(i) and event.x < tree.bbox(i)[0] + 40:
            toggle(int(i))

    def show(*_):
        chosen = tree.selection()
        if not chosen:
            return
        i = int(chosen[0])
        f, k = rows[i]
        for r in cells:
            for c in r:
                c.config(image=blank, text="Reading ...")
        answer = answers.get(id(f))
        if answer is None:
            if id(f) not in asked:
                asked.add(id(f))

                def work():
                    try:
                        answers[id(f)] = compare(f)
                    except Exception as e:
                        answers[id(f)] = e
                threading.Thread(target=work, daemon=True).start()
            dlg.after(100, lambda: tree.selection() == chosen and show())
            return
        if isinstance(answer, Exception) or k not in answer:
            why = f"Can't be shown:\n{answer}" if isinstance(answer, Exception) else "Not damaged any more"
            for r in cells:
                for c in r:
                    c.config(text=why)
            return
        now, repaired, beside, n = answer[k]
        heads[2].config(text=f"Good copy, 1/{2 << n} size" if n is not None else "No good copy beside it")
        if i not in seen:
            seen[i] = [[p and ImageTk.PhotoImage(p, master=dlg) for p in line] for line in damage_pictures(now, repaired, beside, side)]
        for r, line in enumerate(seen[i]):
            for c, p in enumerate(line):
                cells[r][c].config(image=p or blank, text="" if p else ("Can't be read", "Can't be repaired", "")[c])

    def done():
        out = {}
        for i in ticked:
            out.setdefault(rows[i][0], set()).add(rows[i][1])
        result.append(out)
        dlg.destroy()
    go.config(command=done)
    for i in range(len(rows)):
        tree.insert("", tk.END, iid=str(i))
    refresh()
    tree.bind("<Button-1>", clicked, add="+")
    tree.bind("<space>", lambda e: [toggle(int(i)) for i in tree.selection()] and None)
    tree.bind("<<TreeviewSelect>>", show)
    tree.selection_set("0")
    tree.focus_set()
    tree.focus("0")
    dlg.bind("<Escape>", lambda e: dlg.destroy())
    dlg.geometry(f"+{parent.winfo_rootx() + 140}+{parent.winfo_rooty() + 60}")
    keep_on_screen(dlg)
    hold_input(dlg)
    parent.wait_window(dlg)
    return result[0] if result else None


NO_ASK_TIP = ("Don't ask again about downloading this section: zooming in on it then stops at the sharpest copy on this computer. "
              "Only this section, until the viewer is closed. To download it sooner, right-click it and pick "
              "Download higher resolution images.")


def ask_download(parent, title, message, options, estimate, all_info):
    """Ask which of a section's resolutions to download from OneDrive. options: [{"label", "step" (None: full resolution), "bytes",
    "files" (how many), "total" (bytes of all its files, online-only or not), "state": "download" (online-only and large: may be picked), "auto" (online-only but small: downloaded
    when needed, without asking) or "here" (on this computer)}], sharpest first. estimate(bytes, files): (seconds, where the speed
    comes from) or (None, None). all_info(step): (sections, bytes, files) for "all sections" at that resolution.
    Returns ("this", "demand" (this one now, then any other when zooming in needs it, unasked) or "all", step), "cancel" (ask again
    next time: Cancel, Escape, closed) or "never" (Don't ask again this session)."""
    dlg = tk.Toplevel(parent)
    dlg.title(title)
    dlg.transient(parent)
    dlg.resizable(False, False)
    body = ttk.Frame(dlg, padding=14)
    body.pack(fill=tk.BOTH, expand=True)
    ttk.Label(body, text=message, wraplength=460, justify=tk.LEFT).pack(anchor=tk.W)
    choices = [o for o in options if o["state"] in ("download", "auto")]
    chosen = tk.IntVar(dlg, value=options.index(choices[0]) if choices else -1)
    source = []

    def time_words(nbytes, nfiles):
        secs, where = estimate(nbytes, nfiles)
        if secs is None:
            return ""
        source.append(where)
        return f", about {duration_text(secs)}"
    box = ttk.Frame(body)
    box.pack(fill=tk.X, pady=(10, 0))
    for k, o in enumerate(options):
        size = size_text(o["bytes"])
        here = o.get("total", o["bytes"]) - o["bytes"]          # (some of its files may be on this computer already)
        if o["state"] == "here":
            text = f"{o['label']}: {size_text(here)}, on this computer"
        else:
            text = f"{o['label']}: {size}{time_words(o['bytes'], o['files'])}"
            if here > 0:
                text += f" ({size_text(here)} more already on this computer)"
            if o["state"] == "auto":
                text += f" (also downloaded without asking when zooming in needs it: up to {size_text(AUTO_DOWNLOAD_MAX)})"
        rb = ttk.Radiobutton(box, text=text, variable=chosen, value=k, state=tk.NORMAL if o in choices else tk.DISABLED)
        rb.pack(anchor=tk.W, pady=1)
    note = (f"Times estimated {source[0]}." if source else
            "Download times not known yet (the download speed is measured once a project with online-only files opens).")
    ttk.Label(body, text=note, style="Muted.TLabel", wraplength=460, justify=tk.LEFT).pack(anchor=tk.W, pady=(8, 0))
    result = []

    def pick(value):
        result.append(value)
        dlg.destroy()

    def step():
        return options[chosen.get()]["step"] if chosen.get() >= 0 else None
    bar = ttk.Frame(body)
    bar.pack(fill=tk.X, pady=(14, 0))
    this = ttk.Button(bar, text="Download for this section", command=lambda: pick(("this", step())))
    this.pack(side=tk.LEFT)
    demand = ttk.Button(bar, text="Download on demand", command=lambda: pick(("demand", step())))
    demand.pack(side=tk.LEFT, padx=(6, 0))
    Tooltip(demand, "This section now, then any other section as soon as you zoom in on it: downloaded at this resolution without "
                    "asking, until the viewer is closed. Right-click a section to stop.")
    bar_all = ttk.Frame(body)
    bar_all.pack(fill=tk.X, pady=(6, 0))
    every = ttk.Button(bar_all, command=lambda: pick(("all", step())))
    every.pack(side=tk.LEFT)

    def all_label(*_):
        n, nbytes, nfiles = all_info(step())
        secs, _ = estimate(nbytes, nfiles) if nbytes else (None, None)
        every.configure(text=f"Download for all sections ({n} section{'s' * (n != 1)}, {size_text(nbytes)}" + (f", about {duration_text(secs)}" if secs else "") + ")",
                        state=tk.NORMAL if n else tk.DISABLED)
    chosen.trace_add("write", all_label)
    all_label()
    bar2 = ttk.Frame(body)
    bar2.pack(fill=tk.X, pady=(10, 0))
    never = ttk.Button(bar2, text="Don't ask again this session", command=lambda: pick("never"))
    never.pack(side=tk.RIGHT)
    Tooltip(never, NO_ASK_TIP)
    cancel = ttk.Button(bar2, text="Cancel", command=lambda: pick("cancel"))
    cancel.pack(side=tk.RIGHT, padx=(0, 6))
    Tooltip(cancel, "Not now: asked again the next time this section is opened and zoomed into.")
    if not choices:
        this.configure(state=tk.DISABLED)
        demand.configure(state=tk.DISABLED)
    this.focus_set()
    dlg.bind("<Return>", lambda e: pick(("this", step())) if choices else None)
    dlg.bind("<Escape>", lambda e: pick("cancel"))
    dlg.geometry(f"+{parent.winfo_rootx() + 160}+{parent.winfo_rooty() + 140}")
    hold_input(dlg)
    parent.wait_window(dlg)
    return result[0] if result else "cancel"


def ask_text(parent, title, initial, color=None):
    """A small dialog for an annotation's text (several lines allowed). The text, or None if cancelled. Given a `color`, the dialog
    also has a Color button (the color picker), and gives (text, color), or None if cancelled."""
    dlg = tk.Toplevel(parent)
    dlg.title(title)
    dlg.transient(parent)
    dlg.geometry(f"+{parent.winfo_rootx() + 160}+{parent.winfo_rooty() + 140}")    # (over the viewer, on its monitor)
    box = tk.Text(dlg, width=40, height=5, font=("Arial", 11), undo=True)
    box.insert("1.0", initial)
    box.pack(fill=tk.BOTH, expand=True, padx=8, pady=(8, 4))
    ttk.Label(dlg, text="Enter starts a new line; Ctrl+Enter is OK.", style="Muted.TLabel").pack(anchor=tk.W, padx=8)
    result = []
    chosen = [color]

    def ok(event=None):
        result.append(box.get("1.0", "end-1c"))
        dlg.destroy()
        return "break"
    bar = ttk.Frame(dlg)
    bar.pack(fill=tk.X, padx=8, pady=8)
    if color is not None:
        def pick():
            from tkinter import colorchooser
            _, c = colorchooser.askcolor(color=chosen[0], parent=dlg, title="Text color")
            if c:
                chosen[0] = c
                swatch.configure(bg=c, activebackground=c)
        ttk.Label(bar, text="Color").pack(side=tk.LEFT)
        swatch = ColorButton(bar, text="   ", bg=color, activebackground=color, bd=2, cursor="hand2", command=pick)
        swatch.keep_colors = True
        swatch.pack(side=tk.LEFT, padx=(4, 0))
        dlg.color_button = swatch           # (for tests)
    ttk.Button(bar, text="Cancel", command=dlg.destroy).pack(side=tk.RIGHT)
    ttk.Button(bar, text="OK", command=ok).pack(side=tk.RIGHT, padx=(0, 6))
    box.bind(f"<{SHORTCUT}-Return>", ok)
    dlg.bind("<Escape>", lambda e: dlg.destroy())
    box.focus_set()
    hold_input(dlg)
    parent.wait_window(dlg)
    if not result:
        return None
    return result[0] if color is None else (result[0], chosen[0])


if __name__ == "__main__":
    from app_identity import use_app_identity, use_windowless_log
    use_windowless_log("xlef_viewer", "The xlef viewer")
    use_app_identity("xlef_viewer")
    import previous_install                 # (installed from a new folder: offer to bring over the earlier copy's settings and files)
    previous_install.offer("xlef_viewer")
    XlefViewer(sys.argv[1] if len(sys.argv) > 1 else None).run()

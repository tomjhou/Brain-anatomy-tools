#!/usr/bin/env python3
"""
neuroinfo_stack.py

Read, edit and re-render NeuroInfo "serial section assembler" stacks
(reconstruction.jpx + reconstruction.xml + CaseFile.H5), the first-stage
output that aligns serial sections before atlas registration. jpx_aligner.py
is the GUI on top of this module.

How a NeuroInfo stack is understood (worked out from NeuroInfo 2026.1.1):
  - CaseFile.H5 lists the sections in stack order (BrainMaker/OrderedSections),
    each with its source image (ImageFile.SlideFileName) and its outline in
    SOURCE coordinates (Points, um).
  - reconstruction.xml has the same outlines (matched by contour GUID, point for
    point) in STACK coordinates (um).
  - Fitting outline -> outline gives each section's exact rigid transform
    (rotation, shift, optional mirror), with residuals of ~0.004 um. The
    transform chain stored in CaseFile.H5 is NOT used: its "Reflection2D" steps
    don't correspond to the actual mirroring.
  - Coordinates: a source pixel (col, row) is at (px*col, -px*row) um; a stack
    canvas pixel (u, v) is at (px*u, -px*v) um (y up, origin at the top-left).
  - NeuroInfo only reads the .jpx.

Edits and re-editing: each section carries an Edit (rotation, shift, flip)
applied in stack coordinates about the center of its outline, on top of
NeuroInfo's alignment (the "base" transform). Exported JPX files contain a
private 'uuid' box (ALIGNER_UUID) at the end with a JSON description of the
whole stack (sources, base transforms, outlines, edits), so an exported file
can be reopened and edited again without the .xml/.h5. NeuroInfo ignores it.

Export re-renders only sections whose edit differs from what the opened file
already shows; the others' codestreams are copied byte for byte.

    python neuroinfo_stack.py info "<reconstruction.jpx or stack folder>"
    python neuroinfo_stack.py roundtrip "<stack>" "<out.jpx>" [--compare]

Requires numpy, imagecodecs, opencv-python (installed automatically if missing, like tifs_to_jp2.py). h5py, which reads
NeuroInfo case files (.h5), is checked (and installed if missing) at startup too: if it cannot be installed the program still
starts, with H5PY_PROBLEM set so the start window can say so at once.
"""

import argparse
import contextlib
import copy
import datetime
import hashlib
import importlib.util
import itertools
import json
import math
import os
import re
import struct
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, asdict

REQUIRED_PACKAGES = {"numpy": "numpy", "imagecodecs": "imagecodecs", "cv2": "opencv-python"}


CZI_PACKAGES = {"czifile": "czifile"}   # the Zeiss .czi reader, installed only when a stack needs it


PREVIEW_MAX_PX = 2500   # longest side of the cached preview of each section (the alignment tool's; the loader makes them ahead of it)


_foreground_until = [0.0]


def foreground_active(seconds=1.5):
    """Something the user is looking at right now is being made (the loader's thumbnails, as they scroll): the background work (locating,
    pictures made ahead) pauses at its next step, for this long after the last call, so that what is on screen comes first."""
    _foreground_until[0] = time.time() + seconds


def yield_to_foreground(max_wait=30.0):
    """Called by background work between steps: wait while foreground_active says the user is waiting for something (at most max_wait)."""
    t0 = time.time()
    while time.time() < _foreground_until[0] and time.time() - t0 < max_wait:
        time.sleep(0.05)


def lower_thread_priority():
    """Make the calling thread yield to the rest of the program (Windows: below-normal priority), so that long background work
    does not make the window sluggish. No effect elsewhere."""
    if sys.platform == "win32":
        try:
            import ctypes
            ctypes.windll.kernel32.SetThreadPriority(ctypes.windll.kernel32.GetCurrentThread(), -1)
        except Exception:
            pass


def _pip_runner():
    """keep_awake.py (in src, above this folder): pip kept awake, with network timeouts, started again if it hangs. None if it is not there."""
    try:
        src = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        if src not in sys.path:
            sys.path.append(src)                        # (after this folder: its modules come first)
        import keep_awake
        return keep_awake
    except Exception:
        return None


def _pip_install(args):
    """pip install `args` into this Python; the exit code."""
    runner = _pip_runner()
    if runner is None:
        return subprocess.run([sys.executable, "-m", "pip", "install", *args]).returncode
    code, _tail = runner.run_pip(runner.pip_install_command(args))
    return 1 if code is None else code


def ensure_packages(required=None, exit_on_failure=True):
    """Install any missing packages ({import name: pip name}) into this
    interpreter's environment."""
    required = required or REQUIRED_PACKAGES
    if getattr(sys, "frozen", False):      # (the packaged program: its libraries are inside it, and there is no pip to install them with)
        still = [pip for mod, pip in required.items() if importlib.util.find_spec(mod) is None]
        if still and exit_on_failure:
            sys.exit(f"This program is missing {', '.join(still)}: it was not packaged with it.")
        if still:
            raise ImportError(f"{', '.join(still)} is not part of this program.")
        return
    if _pip_runner() is not None:                # (puts src on the path) first, wait while another app is installing into this Python
        try:
            import install_lock
            install_lock.wait_for_other_installs()
        except ImportError:
            pass
    missing = [pip for mod, pip in required.items() if importlib.util.find_spec(mod) is None]
    if not missing:
        return
    print(f"Installing missing libraries ({', '.join(missing)}) into {sys.executable}...", flush=True)
    _pip_install(["--only-binary", ":all:", *missing])
    importlib.invalidate_caches()
    import site
    user_site = site.getusersitepackages()
    if site.ENABLE_USER_SITE and os.path.isdir(user_site) and user_site not in sys.path:
        site.addsitedir(user_site)
    still = [pip for mod, pip in required.items() if importlib.util.find_spec(mod) is None]
    if still:
        message = (f"Couldn't install {', '.join(still)} for Python {sys.version.split()[0]} "
                   f"({'64' if sys.maxsize > 2 ** 32 else '32'}-bit); a very new Python often has no prebuilt "
                   "libraries yet: use Python 3.13 (see ensure_python.bat), or install them with pip and try again.")
        if exit_on_failure:
            sys.exit(message)
        raise ImportError(message)


ensure_packages()


H5PY_PROBLEM = None   # why h5py is unavailable (None when it is fine): only the reader of NeuroInfo case files needs it


def check_h5py():
    """Install h5py if it is missing, now (at startup) rather than when a case file is first read. Returns None if it is
    usable, else the explanation, which is also kept in H5PY_PROBLEM and printed."""
    global H5PY_PROBLEM
    try:
        ensure_packages({"h5py": "h5py"}, exit_on_failure=False)
        import h5py  # noqa: F401
        H5PY_PROBLEM = None
    except ImportError as e:
        H5PY_PROBLEM = str(e) or "h5py could not be imported."
        print(chr(10) + "!" * 78 + chr(10) + f"WARNING: {H5PY_PROBLEM}" + chr(10)
              + "NeuroInfo case files (.h5) cannot be read until this is fixed." + chr(10) + "!" * 78 + chr(10), flush=True)
    return H5PY_PROBLEM


def _h5py():
    """The h5py module (checked at startup; raises ImportError with the reason when it is not available)."""
    if H5PY_PROBLEM:
        raise ImportError(H5PY_PROBLEM)
    import h5py
    return h5py


check_h5py()


def is_network_path(path):
    """Whether a file is on a network drive (a \\\\server\\share path, or a drive letter mapped to one)."""
    p = os.path.abspath(path)
    if p.startswith("\\\\") or p.startswith("//"):
        return True
    if os.name != "nt" or len(p) < 2 or p[1] != ":":
        return False
    try:
        import ctypes
        return ctypes.windll.kernel32.GetDriveTypeW(p[:2] + "\\") == 4      # DRIVE_REMOTE
    except Exception:
        return False


def _h5_local(path):
    """`path`, or a local copy of it when it is on a network drive: h5py reads in many small pieces and keeps every other
    thread waiting while it does (the GIL), so a case file read over the network froze the windows for up to a minute. The copy
    (cached by size and date) is read in big blocks, with the other threads running."""
    if not is_network_path(path):
        return path
    import hashlib
    import shutil
    st = os.stat(path)
    folder = os.path.join(os.environ.get("LOCALAPPDATA", os.path.expanduser("~")), "JhouLab", "jpx_aligner_cache", "h5")
    key = f"{os.path.abspath(path).lower()}|{st.st_size}|{st.st_mtime_ns}"
    local = os.path.join(folder, hashlib.sha1(key.encode()).hexdigest()[:16] + "_" + os.path.basename(path))
    if not (os.path.isfile(local) and os.path.getsize(local) == st.st_size):
        os.makedirs(folder, exist_ok=True)
        tmp = local + ".partial"
        shutil.copyfile(path, tmp)
        os.replace(tmp, local)
    return local


import cv2  # noqa: E402
import imagecodecs  # noqa: E402
import numpy as np  # noqa: E402

from jpx_write import (DEFAULT_QUALITY_DB, JPX_PREAMBLE, QUALITY_MAX_DB, XMP_UUID, add_com_markers, box_bytes,  # noqa: E402, F401
                       effective_quality_db, encode_frame, make_xmp, write_box, write_jpx_new)

ENCODE_LIMIT = 2 ** 32            # (bytes of one frame, uncompressed: imagecodecs.jpeg2k_encode takes no more)
# Private box holding this tool's JSON description of the stack
JP2_EXTENSIONS = (".jp2", ".j2k", ".j2c", ".jpx")   # the section images this tool can re-render (others, e.g. Zeiss .czi, cannot)
IMAGE_EXTENSIONS = (".jpg", ".jpeg", ".png")   # a plain JPEG or PNG section image, one section each, re-rendered like a .jp2 (user, 2026-12-08)
TIFF_EXTENSIONS = (".tif", ".tiff")   # a TIFF section image (tiff_images.py; its channels may be in files of their own), re-rendered like a .jp2 (user, 2026-12-14)
LEICA_EXTENSIONS = (".xlif",)   # a Leica LAS X image (its own .xlif: leica_images.py), one section each, re-rendered like a .jp2
ALIGNER_UUID = bytes.fromhex("4a686f754c61624a5058416c69676e31")  # "JhouLabJPXAlign1"
SPACING_ROOM = 8          # (spaces before a missing distance (0) in the aligner data: room for one put in later, in place)
JSON_FORMAT = "jhoulab-jpx-aligner"
JSON_VERSION = 5   # the newest alignment data this version can read (2: edited outlines, with a fixed edit pivot; 3: pieces; 4: a reduced resolution; 5: some of the
                   # source images' channels only)


class UserCanceled(Exception):
    pass


##################################################
#
#    JPEG2000 boxes
#
##################################################

@dataclass
class Box:
    kind: bytes
    offset: int      # of the box header
    length: int      # whole box, header included
    header: int      # header size (8, or 16 for XLBox)

    @property
    def payload_offset(self):
        return self.offset + self.header

    @property
    def payload_length(self):
        return self.length - self.header


def read_boxes(path, progress=None):
    """Top-level boxes of a JP2/JPX file. `progress(position, file size)` is called after each box (one read each: on a network
    drive a big stack's few hundred boxes take seconds)."""
    boxes = []
    with open(path, "rb") as f:
        f.seek(0, 2)
        end = f.tell()
        pos = 0
        while pos + 8 <= end:
            f.seek(pos)
            length, kind = struct.unpack(">I4s", f.read(8))
            header = 8
            if length == 1:
                length = struct.unpack(">Q", f.read(8))[0]
                header = 16
            elif length == 0:
                length = end - pos
            boxes.append(Box(kind, pos, length, header))
            pos += length
            if progress is not None:
                progress(min(pos, end), end)
    return boxes


def read_payload(f, box, n=None):
    f.seek(box.payload_offset)
    return f.read(box.payload_length if n is None else n)


def reduced_as_blocks(img, skip, w=None, h=None):
    """A picture decoded at 1/2**skip (skipres) resampled so that its pixel j covers full-size pixels [j W/n, (j+1) W/n) (W = w, n
    its width; the same down), which is how the pictures are placed everywhere (kx = w / its width). As decoded it is not: JPEG
    2000's reduced pixel j is the full picture at pixel 2**skip j (its wavelet's low-pass is centred there), so it showed (2**skip
    - 1) / 2 full pixels right and down of its place (15.5 at 1/32), and its width is ceil(W / 2**skip), not W / 2**skip, so
    kx = w / width was short by up to a pixel's worth too. w, h default to exactly 2**skip per pixel (no scale change)."""
    import cv2
    if not skip:
        return img
    n_h, n_w = img.shape[:2]
    s = 2.0 ** skip
    w = n_w * s if w is None else w
    h = n_h * s if h is None else h
    ax, ay = w / n_w / s, h / n_h / s
    M = np.array([[ax, 0, (0.5 * w / n_w - 0.5) / s], [0, ay, (0.5 * h / n_h - 0.5) / s]])
    flags = cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP
    if img.ndim == 2:
        return cv2.warpAffine(img, M, (n_w, n_h), flags=flags, borderMode=cv2.BORDER_REPLICATE)
    return np.stack([cv2.warpAffine(np.ascontiguousarray(img[..., c]), M, (n_w, n_h), flags=flags, borderMode=cv2.BORDER_REPLICATE)
                     for c in range(img.shape[2])], -1)


def codestream_size(f, box):
    """(width, height, components) from a jp2c box's SIZ marker."""
    head = read_payload(f, box, 48)
    xs, ys, xo, yo = struct.unpack(">IIII", head[8:24])
    nc = struct.unpack(">H", head[40:42])[0]
    return xs - xo, ys - yo, nc


def is_online_only(path):
    """True for a OneDrive/SharePoint placeholder not stored on this computer
    (opening it would download all of it). Checking doesn't download."""
    try:
        return bool(getattr(os.stat(path), "st_file_attributes", 0) & (0x00400000 | 0x00040000 | 0x00001000))
    except OSError:
        return False


##################################################
#
#    Stack model
#
##################################################

def rot(deg):
    a = np.radians(deg)
    return np.array([[np.cos(a), -np.sin(a)], [np.sin(a), np.cos(a)]])


FLIP_X = np.diag([-1.0, 1.0])


@dataclass
class Edit:
    """Change applied in stack coordinates (um, y up) about the section's
    outline center c:  p -> c + Rot(rotation) * F^flip * (p - c) + (dx, dy),
    with F mirroring left-right. Positive rotation is counterclockwise."""
    rotation_deg: float = 0.0
    dx_um: float = 0.0
    dy_um: float = 0.0
    flip: bool = False

    def __post_init__(self):
        self.rotation_deg, self.dx_um, self.dy_um = float(self.rotation_deg), float(self.dx_um), float(self.dy_um)
        self.flip = bool(self.flip)

    def matrix(self):
        return rot(self.rotation_deg) @ (FLIP_X if self.flip else np.eye(2))

    def is_identity(self):
        return self == Edit()

    def same_as(self, other, tol=1e-9):
        return (self.flip == other.flip and abs(self.rotation_deg - other.rotation_deg) < tol
                and abs(self.dx_um - other.dx_um) < tol and abs(self.dy_um - other.dy_um) < tol)


@dataclass
class Piece:
    """A part of a section's tissue moved on its own (broken off and mounted in the wrong place), or hidden (debris, a fold).
    points: its outline in the section's source coordinates (um, as Section.case_points). Its move, in stack coordinates
    about its own centre (pivot_src, the centre of what its outline covers, fixed when it is made), comes after the
    section's own placement:  p -> c + Rot(rotation) * (p - c) + (dx, dy), c the pivot as placed with the section. So a
    section moved or turned carries its pieces with it. Hidden: blanked, wherever it is.
    changed_at: when it was last changed (time.time()), for Step 6 to tell work made before it."""
    points: np.ndarray
    rotation_deg: float = 0.0
    dx_um: float = 0.0
    dy_um: float = 0.0
    hidden: bool = False
    pivot_src: np.ndarray = None
    changed_at: float = 0.0

    def __post_init__(self):
        self.points = np.asarray(self.points, float).reshape(-1, 2)
        self.rotation_deg, self.dx_um, self.dy_um = float(self.rotation_deg), float(self.dx_um), float(self.dy_um)
        self.hidden = bool(self.hidden)
        self.pivot_src = filled_centroid(self.points) if self.pivot_src is None else np.asarray(self.pivot_src, float)
        self.changed_at = float(self.changed_at or 0.0)

    @property
    def placed(self):
        """Not where the section has it (moved, turned or hidden): it changes the picture."""
        return self.hidden or abs(self.rotation_deg) > 1e-9 or abs(self.dx_um) > 1e-9 or abs(self.dy_um) > 1e-9

    def copy(self):
        return Piece(self.points.copy(), self.rotation_deg, self.dx_um, self.dy_um, self.hidden, self.pivot_src.copy(),
                     self.changed_at)

    def to_json(self):
        return {"points": np.round(self.points, 4).tolist(), "pivot_src": np.round(self.pivot_src, 6).tolist(),
                "rotation_deg": self.rotation_deg, "dx_um": self.dx_um, "dy_um": self.dy_um, "hidden": self.hidden,
                "changed_at": round(self.changed_at, 3)}

    @staticmethod
    def from_json(d):
        return Piece(np.array(d["points"], float).reshape(-1, 2), d.get("rotation_deg", 0.0), d.get("dx_um", 0.0),
                     d.get("dy_um", 0.0), bool(d.get("hidden", False)), d.get("pivot_src"), d.get("changed_at", 0.0))


def pieces_key(pieces):
    """What the pieces are, to tell whether they changed (Section.saved_pieces)."""
    return tuple((p.points.round(4).tobytes(), round(p.rotation_deg, 9), round(p.dx_um, 6), round(p.dy_um, 6), p.hidden)
                 for p in pieces)


def first_crossing(P):
    """(i, j) with i < j for two edges of the closed outline P ((n, 2)) that cross each other (edges i -> i+1 and j -> j+1, not
    neighbours), or None if the outline does not cross itself. Touching and collinear edges do not count."""
    n = len(P)
    if n < 4:
        return None
    A, B = P, np.roll(P, -1, axis=0)
    d = B - A

    def side(ax, ay):              # [i, j]: which side of edge i's line the point (ax[j], ay[j]) lies on (the sign of a cross product)
        return d[:, None, 0] * (ay[None, :] - A[:, None, 1]) - d[:, None, 1] * (ax[None, :] - A[:, None, 0])

    def side_of_j(ax, ay):         # [i, j]: which side of edge j's line the point (ax[i], ay[i]) lies on
        return d[None, :, 0] * (ay[:, None] - A[None, :, 1]) - d[None, :, 1] * (ax[:, None] - A[None, :, 0])
    straddles_i = side(A[:, 0], A[:, 1]) * side(B[:, 0], B[:, 1]) < 0                   # edge j's two ends are on opposite sides of edge i
    straddles_j = side_of_j(A[:, 0], A[:, 1]) * side_of_j(B[:, 0], B[:, 1]) < 0         # and edge i's two ends are on opposite sides of edge j
    hit = straddles_i & straddles_j
    idx = np.arange(n)
    gap = np.abs(idx[:, None] - idx[None, :])
    hit &= (gap > 1) & (gap < n - 1)                                   # (neighbours share a vertex, they do not cross)
    hit = np.triu(hit, 1)
    found = np.argwhere(hit)
    return (int(found[0][0]), int(found[0][1])) if len(found) else None


def simple_polygon(P, max_vertices=2000):
    """The closed outline P without self-crossings (a "bowtie": two edges crossing, as a Douglas-Peucker simplification of a stair-stepped
    boundary can make). A crossing is untangled by reversing the run of vertices between the two edges (a 2-opt move, which always shortens
    the outline, so this ends): the vertices stay the same, only their order changes. An outline that does not cross itself is returned as
    it is (the same array), and one with more than max_vertices points is not looked at (the test is quadratic)."""
    P = np.asarray(P, float).reshape(-1, 2)
    if len(P) < 4 or len(P) > max_vertices:
        return P
    found = first_crossing(P)
    if found is None:
        return P
    x, y = P[:, 0], P[:, 1]
    sign = np.sign((x * np.roll(y, -1) - np.roll(x, -1) * y).sum())
    Q = P.copy()
    for _ in range(4 * len(Q) + 20):
        if found is None:
            break
        i, j = found
        Q[i + 1:j + 1] = Q[i + 1:j + 1][::-1].copy()
        found = first_crossing(Q)
    x, y = Q[:, 0], Q[:, 1]
    if sign and np.sign((x * np.roll(y, -1) - np.roll(x, -1) * y).sum()) == -sign:
        Q = Q[::-1].copy()                                             # (keep the winding the outline had)
    return Q


def filled_centroid(P, size=512):
    """The centre of what the closed outline P covers, from the outline filled on a grid `size` cells across its longer side. Unlike
    polygon_area_centroid it cannot be thrown off by an outline that goes round two parts in opposite directions (a figure eight touching
    at a point, as NeuroInfo can draw a section in two halves): there the signed areas cancel and the formula's centre lands far outside
    the section (25 mm off on G4's section 19)."""
    import cv2
    P = np.asarray(P, float).reshape(-1, 2)
    if len(P) < 3:
        return P.mean(0) if len(P) else np.zeros(2)
    lo, span = P.min(0), np.ptp(P, axis=0)
    if span.max() <= 0:
        return P.mean(0)
    k = (size - 1) / span.max()
    h, w = int(np.ceil(span[1] * k)) + 2, int(np.ceil(span[0] * k)) + 2
    m = np.zeros((h, w), np.uint8)
    cv2.fillPoly(m, [np.round((P - lo) * k * 16).astype(np.int32)], 1, shift=4)
    ys, xs = np.nonzero(m)
    if not len(xs):
        return P.mean(0)
    return lo + np.array([xs.mean(), ys.mean()]) / k


def polygon_area_centroid(P):
    """The centroid of the area a closed outline encloses (the mean of the vertices if the area is nil). Differs from the mean of the
    vertices where they are unevenly spaced: up to 1350 px on real sections."""
    P = np.asarray(P, float).reshape(-1, 2)
    if len(P) < 3:
        return P.mean(0) if len(P) else np.zeros(2)
    x, y = P[:, 0], P[:, 1]
    cr = x * np.roll(y, -1) - np.roll(x, -1) * y
    a = cr.sum() / 2
    if abs(a) < 1e-9:
        return P.mean(0)
    return np.array([((x + np.roll(x, -1)) * cr).sum(), ((y + np.roll(y, -1)) * cr).sum()]) / (6 * a)


@dataclass
class Section:
    index: int               # position in the stack
    name: str                # source file name, e.g. "section 5.jp2"
    source_path: str         # resolved path on this computer ("" if not found)
    case_points: np.ndarray  # outline in source coordinates (um)
    R: np.ndarray            # base transform, source um -> stack um (det -1 = mirrored)
    t: np.ndarray
    edit: Edit = field(default_factory=Edit)
    saved_edit: Edit = field(default_factory=Edit)  # what the opened file's frame shows
    source_abs_hint: str = ""                        # path recorded in the file
    pivot_src: np.ndarray = None   # the edit pivot in source um: the outline's area centroid when first opened, then fixed (so editing
                                   # the outline does not move the image)
    saved_points: np.ndarray = None  # the outline as the opened file has it (to tell whether it was edited)
    czi_origin: tuple = None   # for a Zeiss .czi source: where its source pixel (0, 0) is in the slide's pixel grid (see calibrate_czi)
    czi_assumed: bool = False  # that origin is the one its scan's other sections share, not yet checked against the section itself
    raw_points: np.ndarray = None   # the outline exactly as the case file (CaseFile.H5) stores it (um); None for stacks without one
    xml_points: np.ndarray = None   # the outline exactly as reconstruction.xml has it (the stack's coordinates, um); None without one
    frame: int = -1            # which frame of the opened JPX is this section's (index is its position now, which the user can change)
    origin_key: str = ""       # for a section made in step 1: a code for the outline it was given there (see section_project.outline_key)
    placeholder: bool = False  # a blank frame NeuroInfo inserted to keep the spacing even where a section is missing: no source, no outline
    pieces: list = field(default_factory=list)   # Piece: parts of its tissue moved or hidden on their own (rendered from the source)
    saved_pieces: tuple = None                   # pieces_key of the pieces as the opened file has them (to tell whether they changed)
    pieces_changed_at: float = 0.0               # when its pieces last changed (time.time()), kept in the alignment data: Step 6 tells
                                                 # its work on the section made before that (removing a piece counts too)

    def __post_init__(self):
        if self.frame < 0:
            self.frame = self.index
        # (an outline that crosses itself, a "bowtie", is untangled: a simplified stair-stepped boundary can have one)
        self.case_points = simple_polygon(np.asarray(self.case_points, float).reshape(-1, 2))
        if self.pivot_src is None:
            self.pivot_src = polygon_area_centroid(self.case_points)
        self.pivot_src = np.asarray(self.pivot_src, float)
        if self.saved_points is None:
            self.saved_points = self.case_points.copy()
        if self.saved_pieces is None:
            self.saved_pieces = pieces_key(self.pieces)

    @property
    def base_stack_points(self):
        return (self.R @ self.case_points.T).T + self.t

    @property
    def renderable(self):
        """The source image was found and is one this tool can read, so the section can be re-rendered (and its alignment
        edited). A .czi source counts once its position on the slide is known (czi_origin, found by calibrate_czi). Otherwise the
        section only has its frame in the JPX, which is shown as it is; its outline can still be edited."""
        path = self.source_path.lower()
        return bool(path) and (path.endswith(JP2_EXTENSIONS + IMAGE_EXTENSIONS + TIFF_EXTENSIONS + LEICA_EXTENSIONS)
                               or (path.endswith(".czi") and self.czi_origin is not None))

    @property
    def center(self):
        """Edit pivot: the centroid of the outline as first opened, under the base transform (not recomputed when the outline
        is edited, or the image would jump)."""
        return self.R @ self.pivot_src + self.t

    def effective(self, edit=None):
        """(R, t) including the edit (its own, or `edit`, e.g. saved_edit): source um -> stack um. (The XLEF viewer's section_sources does
        the same sums, and piece_effective's, from stack_json: a change here goes there too.)"""
        edit = self.edit if edit is None else edit
        E = edit.matrix()
        c = self.center
        d = np.array([edit.dx_um, edit.dy_um])
        return E @ self.R, c + E @ (self.t - c) + d

    @property
    def stack_points(self):
        R, t = self.effective()
        return (R @ self.case_points.T).T + t

    @property
    def rest_points(self):
        """The outline (source um) without its pieces that were moved or hidden: what is still where the section has it. What is shown
        and used as the section's outline (Step 4's picture, leveling, Step 6); case_points, the whole one, is what is edited and saved."""
        gone = [p.points for p in self.pieces if p.placed and len(p.points) >= 3]
        if not gone or len(self.case_points) < 3:
            return self.case_points
        key = (self.case_points.tobytes(), tuple(P.tobytes() for P in gone))
        kept = self.__dict__.get("_rest")
        if kept is None or kept[0] != key:
            kept = self.__dict__["_rest"] = (key, outline_minus(self.case_points, gone))
        return kept[1]

    @property
    def rest_stack_points(self):
        R, t = self.effective()
        return (R @ self.rest_points.T).T + t

    def piece_effective(self, piece, base=None):
        """(R, t) of a piece: source um -> stack um (the section's placement, `base` or its own, then the piece's move)."""
        R, t = self.effective() if base is None else base
        E = rot(piece.rotation_deg)
        c = R @ piece.pivot_src + t
        return E @ R, c + E @ (t - c) + np.array([piece.dx_um, piece.dy_um])

    def piece_points(self, piece, base=None):
        """A piece's outline where it is now, stack um."""
        R, t = self.piece_effective(piece, base)
        return (R @ piece.points.T).T + t

    @property
    def pieces_dirty(self):
        return pieces_key(self.pieces) != self.saved_pieces

    @property
    def mirrored(self):
        return np.linalg.det(self.effective()[0]) < 0

    @property
    def rotation_deg(self):
        R = self.effective()[0]
        return float(np.degrees(np.arctan2(R[1, 0], R[0, 0])))

    @property
    def dirty(self):
        """The placement was edited (or its pieces): the image has to be rendered again."""
        return not self.edit.same_as(self.saved_edit) or self.pieces_dirty

    @property
    def outline_dirty(self):
        """The outline was edited (vertices moved, added or removed, or the whole outline deleted)."""
        return not (self.case_points.shape == self.saved_points.shape and np.array_equal(self.case_points, self.saved_points))

    @property
    def changed(self):
        return self.dirty or self.outline_dirty


@dataclass
class ChannelInfo:
    name: str
    color: tuple             # display color (r, g, b) 0-255
    enabled: bool = True


@dataclass
class Stack:
    jpx_path: str            # the opened file (also the template for export)
    canvas_w: int
    canvas_h: int
    channels: int
    pixel_um: float
    sections: list = field(default_factory=list)
    channel_info: list = field(default_factory=list)
    origin: str = ""         # the original NeuroInfo jpx this descends from
    from_aligner: bool = False
    source_pixel_um: float = 0.0     # the source images' pixel size, when it differs from pixel_um (the stack's label)
    pixel_corrected: bool = False    # pixel_um was changed here: the next export writes it into the JPX's own metadata
    deleted: int = 0                 # how many sections were deleted since opening
    case_file: str = ""              # the NeuroInfo case file (.h5) the alignment was recovered from, when it was
    case_file_path: str = ""         # ...and where it is (the full path)
    z_spacing_um: float = 0.0        # distance between adjacent sections (um): NeuroInfo's xmp:SizeZ in the JPX; 0 if not known
    unsaved: bool = False            # made in memory from slide scans (no JPX behind it yet): everything is still to be exported
    bit_depth: int = 16              # bits per pixel value of the JPX's pictures (from its first codestream: 8 or 16 mostly); the brightness range is 0 .. 2**bits - 1
    source_reduction: int = 1        # exported at a lower resolution (half_resolution): its pixels are this many of the source images' across
    source_channels: tuple = ()      # exported with some of the channels only (with_channels): which of the source images' its channels are; (): all
    source_channel_count: int = 0    # (then: how many channels the source images have)
    frame_channels: tuple = ()       # (only in the copy being exported: which of the opened JPX's own channels are written; (): all)
    read_only: bool = False          # a JPX with no alignment data (no reconstruction file, no alignment of this tool's): to look at, not to edit or export

    def apply_pixel_size(self, new_um):
        """Relabel the stack with pixel size `new_um` (the source images' true pixel size). Every length in um follows: the
        outlines, the pivots, the base transforms' shifts and the edits' shifts are multiplied by new/old, so everything stays
        where it is in pixels. The next export writes the new size into the JPX's metadata."""
        f = float(new_um) / self.pixel_um
        for sec in self.sections:
            sec.case_points = sec.case_points * f
            sec.saved_points = sec.saved_points * f
            sec.pivot_src = sec.pivot_src * f
            sec.t = sec.t * f
            for name in ("edit", "saved_edit"):
                e = getattr(sec, name)
                setattr(sec, name, Edit(e.rotation_deg, e.dx_um * f, e.dy_um * f, e.flip))
            was_saved = not sec.pieces_dirty
            for p in sec.pieces:
                p.points, p.pivot_src, p.dx_um, p.dy_um = p.points * f, p.pivot_src * f, p.dx_um * f, p.dy_um * f
            if was_saved:
                sec.saved_pieces = pieces_key(sec.pieces)
        self.pixel_um = float(new_um)
        self.source_pixel_um = 0.0
        self.pixel_corrected = True

    @property
    def folder(self):
        if not self.jpx_path:      # (made in memory from slide scans: beside the first of them)
            first = next((s.source_path for s in self.sections if s.source_path), "")
            return os.path.dirname(os.path.abspath(first)) if first else os.getcwd()
        return os.path.dirname(os.path.abspath(self.jpx_path))

    @property
    def dirty(self):
        return any(s.dirty for s in self.sections)

    @property
    def reordered(self):
        """Sections were deleted or moved since opening."""
        return self.deleted > 0 or any(s.frame != s.index for s in self.sections)

    @property
    def changed(self):
        return self.unsaved or self.pixel_corrected or self.reordered or any(s.changed for s in self.sections)

    def out_of_canvas(self):
        """Sections whose outline extends past the canvas, with the overhang in um."""
        w_um, h_um = self.canvas_w * self.pixel_um, self.canvas_h * self.pixel_um
        bad = []
        for s in self.sections:
            P = s.stack_points
            if not len(P):
                continue
            over = max(-P[:, 0].min(), P[:, 0].max() - w_um, P[:, 1].max(), -h_um - P[:, 1].min(), 0)
            if over > 0:
                bad.append((s, over))
        return bad


def _s(v):
    return v.decode() if isinstance(v, bytes) else str(v)


def fit_rigid(P, Q):
    """Least-squares Q ~ R P + t, points matched by index, mirror allowed
    (whichever fits better). Returns R, t, mean error."""
    pc, qc = P.mean(0), Q.mean(0)
    U, _, Vt = np.linalg.svd((P - pc).T @ (Q - qc))
    best = None
    for mirror in (False, True):
        D = np.eye(2)
        if (np.linalg.det(Vt.T @ U.T) < 0) != mirror:
            D[1, 1] = -1
        R = Vt.T @ D @ U.T
        t = qc - R @ pc
        err = float(np.sqrt((((R @ P.T).T + t - Q) ** 2).sum(1)).mean())
        if best is None or err < best[2]:
            best = (R, t, err)
    return best


def resolve_source(jpx_folder, name, relative="", absolute=""):
    """Find a section's source image on this computer."""
    candidates = []
    if relative:
        candidates.append(os.path.join(jpx_folder, relative))
    candidates += [os.path.join(jpx_folder, name), os.path.join(jpx_folder, "..", name)]
    if absolute:
        candidates.append(absolute)
    for c in candidates:
        if c and os.path.isfile(c):
            return os.path.normpath(c)
    # Not there under that name: a file whose name is the same with some extra characters before the extension (a label added
    # by hand, e.g. "...0033.czi" -> "...0033-LHb.czi") is taken for it, searched for where the exact name was looked for.
    stem, ext = os.path.splitext(name)
    folders = []
    for c in candidates:
        d = os.path.dirname(c)
        if d and d not in folders and os.path.isdir(d):
            folders.append(d)
    for d in folders:
        found = []
        for n in os.listdir(d):
            n_stem, n_ext = os.path.splitext(n)
            if n_ext.lower() == ext.lower() and len(n_stem) > len(stem) and n_stem.lower().startswith(stem.lower())                     and not n_stem[len(stem)].isdigit() and os.path.isfile(os.path.join(d, n)):   # (not "0033" for "003")
                found.append(n)
        found.sort(key=len)
        if found and (len(found) == 1 or len(found[0]) < len(found[1])):   # the one with the least added; a tie is left unresolved
            return os.path.normpath(os.path.join(d, found[0]))
    return ""


def read_xmp_channels(jpx_path):
    """Channel names, colors and visibility from the stack's MBF XMP."""
    boxes = read_boxes(jpx_path)
    with open(jpx_path, "rb") as f:
        for b in boxes:
            if b.kind == b"uuid":
                data = read_payload(f, b)
                if data[:16] == XMP_UUID:
                    xmp = data[16:].decode("utf-8", "replace")
                    break
        else:
            return []
    names = re.findall(r'xmp:GroupName="([^"]*)"', xmp)
    colors = [tuple(int(v) for v in m) for m in
              re.findall(r'<xmp:WhiteColor xmp:Red="(\d+)" xmp:Green="(\d+)" xmp:Blue="(\d+)"', xmp)]
    n = max(len(names), len(colors))
    # Shown in the editor regardless of the file's Enabled flags, which export keeps as they are
    return [ChannelInfo(names[i] if i < len(names) else f"channel {i}",
                        colors[i] if i < len(colors) else (255, 255, 255))
            for i in range(n)]


def read_xmp_spacing(jpx_path):
    """The distance between adjacent sections (um) NeuroInfo recorded in the JPX's XMP (xmp:SizeZ of its images); 0 if there is none.
    (reconstruction.xml has it too, as the step in the z of the outlines' points, but NeuroInfo reads only the JPX.)"""
    with open(jpx_path, "rb") as f:
        for b in read_boxes(jpx_path):
            if b.kind == b"uuid":
                data = read_payload(f, b)
                if data[:16] == XMP_UUID:
                    m = re.search(r'xmp:SizeZ="([0-9.eE+-]+)"', data[16:].decode("utf-8", "replace"))
                    return max(float(m.group(1)), 0.0) if m else 0.0
    return 0.0


def find_aligner_json(jpx_path):
    boxes = read_boxes(jpx_path)
    with open(jpx_path, "rb") as f:
        for b in reversed(boxes):
            if b.kind == b"uuid" and b.payload_length > 16:
                data = read_payload(f, b)
                if data[:16] == ALIGNER_UUID:
                    return json.loads(data[16:].decode("utf-8"))
    return None


def _xml_guids(xml_path):
    """The contour GUIDs in a NeuroInfo reconstruction XML (upper case)."""
    with open(xml_path, encoding="latin-1") as f:
        return {g.upper() for g in re.findall(r'name="GUID"><s>([0-9A-Fa-f]+)</s>', f.read())}


def _h5_matches(h5_path, guids):
    """Whether the case file holds all of these contour GUIDs (None if it cannot be read)."""
    try:
        with _h5py().File(_h5_local(h5_path), "r") as f:
            return guids <= {k.upper() for k in f["BrainMaker/Contours"].keys()}
    except Exception:
        return None


class NoAlignmentData(FileNotFoundError):
    """A JPX whose alignment cannot be recovered because a NeuroInfo file it needs was not found or not chosen: it can still be opened read-only
    (open_stack with read_only=True)."""


def has_reconstruction_file(jpx_path):
    """Whether the folder of the JPX holds any NeuroInfo reconstruction .xml (the JPX's own <name>.xml, or another that reads as one): without
    one there is nothing to recover the alignment from, and the JPX is opened read-only."""
    folder = os.path.dirname(os.path.abspath(jpx_path))
    for name in os.listdir(folder):
        if name.lower().endswith(".xml"):
            try:
                read_reconstruction_xml(os.path.join(folder, name))
                return True
            except (OSError, ValueError):
                continue
    return False


def _xmp_number(jpx_path, attribute):
    """A number from the JPX's XMP (an attribute such as xmp:PixelWidth), or 0 if there is none."""
    with open(jpx_path, "rb") as f:
        for b in read_boxes(jpx_path):
            if b.kind == b"uuid":
                data = read_payload(f, b)
                if data[:16] == XMP_UUID:
                    m = re.search(attribute + r'="([0-9.eE+-]+)"', data[16:].decode("utf-8", "replace"))
                    return max(float(m.group(1)), 0.0) if m else 0.0
    return 0.0


def jpx_bit_depth(jpx_path):
    """Bits per pixel value of the JPX's pictures, from the SIZ marker of its first codestream (the decoder's own word: each component's
    Ssiz byte is its depth minus one, the top bit meaning signed); the largest of the components. None if it cannot be read."""
    try:
        frames = [b for b in read_boxes(jpx_path) if b.kind == b"jp2c"]
        with open(jpx_path, "rb") as f:
            head = read_payload(f, frames[0], 48 + 3 * 16)
        n = struct.unpack(">H", head[40:42])[0]
        depths = [(head[42 + 3 * i] & 0x7F) + 1 for i in range(min(n, 16))]
        return max(depths) if depths else None
    except Exception:
        return None


def jpx_enumerated_colorspace(jpx_path):
    """The enumerated colour space of the JPX's header (16 = sRGB, 17 = greyscale), or None if it names none."""
    with open(jpx_path, "rb") as f:
        for b in read_boxes(jpx_path):
            if b.kind == b"jp2h":
                data = read_payload(f, b, 4096)
                i = data.find(b"colr")
                if i >= 0 and data[i + 4] == 1:
                    return struct.unpack(">I", data[i + 7:i + 11])[0]
    return None


def _load_read_only(jpx_path):
    """A JPX with no alignment data, to look at: one section per frame, no outlines, nothing to edit. The pixel size and the spacing of the
    sections are those in its XMP when it has them."""
    frames = [b for b in read_boxes(jpx_path) if b.kind == b"jp2c"]
    if not frames:
        raise ValueError("This JPX has no images in it.")
    with open(jpx_path, "rb") as f:
        w, h, nc = codestream_size(f, frames[0])
    stack = Stack(jpx_path, w, h, nc, _xmp_number(jpx_path, "xmp:PixelWidth") or 1.0, origin=os.path.abspath(jpx_path), read_only=True)
    for i in range(len(frames)):
        stack.sections.append(Section(i, f"Section {i + 1}", "", np.zeros((0, 2)), np.eye(2), np.zeros(2), pivot_src=np.zeros(2)))
    return stack


def _find_neuroinfo_files(jpx_path, locate=None):
    """(xml path, h5 path) of the NeuroInfo files that go with the JPX.

    The XML is <jpx name>.xml beside the JPX. Nothing assumes a name for the case file: the reconstruction's own GUIDs say which
    .h5 files fit it, and when exactly one does it is used without asking. The user is asked (and the likeliest offered first)
    when several fit, when none fits, and when there is none at all (to locate it); the same goes for the XML when no
    <jpx name>.xml is there. Asking is done through
    locate(kind, expected_name, folder, candidates, reason, default, notes) -> path or None, where kind is "xml" or "h5",
    candidates are the files of that type in the folder, reason is "missing" or "ambiguous", default is the one to offer first
    and notes maps a candidate to a remark about it. Without `locate` (or when it returns None for a missing file) the error
    names the file; without `locate`, an ambiguous choice falls back on the default."""
    folder = os.path.dirname(os.path.abspath(jpx_path))
    files = {n.lower(): n for n in os.listdir(folder)}
    jpx_stem = os.path.splitext(os.path.basename(jpx_path))[0]

    def listing(ext):
        return sorted(n for n in files.values() if n.lower().endswith(ext))

    # --- the XML
    xml_name = files.get(jpx_stem.lower() + ".xml")
    if xml_name:
        xml_path = os.path.join(folder, xml_name)
    else:
        candidates = listing(".xml")
        default = files.get("reconstruction.xml") or (candidates[0] if candidates else None)
        chosen = locate("xml", f"{jpx_stem}.xml", folder, candidates, "ambiguous" if candidates else "missing", default, {}) \
            if locate else None
        if not chosen and not locate and default:
            chosen = os.path.join(folder, default)
        if not chosen:
            raise NoAlignmentData(f"This JPX has no alignment data of its own, and {jpx_stem}.xml (needed to recover it) "
                                  f"wasn't found in\n{folder}")
        xml_path = chosen

    return xml_path, find_case_file(folder, _xml_guids(xml_path), locate)


def find_case_file(folder, guids, locate=None):
    """The NeuroInfo case file (.h5) in `folder` that goes with a reconstruction whose section GUIDs are `guids`. Nothing assumes a name for
    it: the GUIDs say which .h5 files fit, and when exactly one does it is used without asking. The user is asked (the likeliest offered
    first) when several fit, when none fits and when there is none at all; see _find_neuroinfo_files for `locate`."""
    files = {n.lower(): n for n in os.listdir(folder)}

    def listing(ext):
        return sorted(n for n in files.values() if n.lower().endswith(ext))

    candidates = listing(".h5")
    notes = {}
    for n in candidates:
        fits = _h5_matches(os.path.join(folder, n), guids)
        notes[n] = "fits this reconstruction" if fits else ("doesn't fit this reconstruction" if fits is False else "can't be read")
    default = next((n for n in candidates if notes[n] == "fits this reconstruction"), None) \
        or files.get("casefile.h5") or (candidates[0] if candidates else None)
    fitting = [n for n in candidates if notes[n] == "fits this reconstruction"]
    if len(fitting) == 1:
        h5_path = os.path.join(folder, fitting[0])
    else:
        chosen = locate("h5", "the case file (.h5)", folder, candidates, "ambiguous" if candidates else "missing", default, notes) \
            if locate else None
        if not chosen and not locate and default:
            chosen = os.path.join(folder, default)
        if not chosen:
            raise NoAlignmentData("This JPX has no alignment data of its own, and its NeuroInfo case file (.h5) "
                                  f"{'was not chosen' if candidates else 'wasn' + chr(39) + 't found'} in\n{folder}")
        h5_path = chosen
    return h5_path


def read_reconstruction_xml(xml_path):
    """What a NeuroInfo reconstruction .xml says about itself: {"guids": the section GUIDs (upper case), "jpx_name": the file name of
    the JPX as recorded in it (a path of the machine it was made on, or just a name; "" if none), "slices": the number of sections it
    says the JPX holds (0 if not said)}. Raises ValueError for any other .xml (NeuroInfo writes big ones for cell detection)."""
    if os.path.getsize(xml_path) > 100e6:
        raise ValueError("this is too big to be a reconstruction file (a few MB at most)")
    with open(xml_path, encoding="latin-1") as f:
        text = f.read()
    if 'name="SectionOutline"' not in text:
        raise ValueError("this is not a NeuroInfo reconstruction file (no section outlines in it)")
    name = re.search(r"<image>\s*<filename>([^<]*)</filename>", text)
    slices = re.search(r'<zspacing [^>]*slices="(\d+)"', text)
    return {"guids": {g.upper() for g in re.findall(r'name="GUID"><s>([0-9A-Fa-f]+)</s>', text)},
            "jpx_name": name.group(1).strip() if name else "", "slices": int(slices.group(1)) if slices else 0}


def find_jpx_for_xml(xml_path, jpx_name, locate=None):
    """The JPX of a reconstruction .xml, found beside it. The name the XML records is the strongest hint (the path itself if that file
    exists, else the same file name in the XML's folder), then a JPX with the XML's own name; when that settles on exactly one it is
    used, else the user is asked through locate("jpx", recorded name, folder, candidates, reason, default, notes). Nothing is read
    from the JPX files (a name is a weaker link than the GUIDs that tie the .xml to its .h5, and can be out of date)."""
    folder = os.path.dirname(os.path.abspath(xml_path))
    if jpx_name and os.path.isabs(jpx_name) and os.path.isfile(jpx_name):
        return jpx_name
    recorded = os.path.basename(jpx_name.replace("\\", "/")) if jpx_name else ""
    stem = os.path.splitext(os.path.basename(xml_path))[0].lower()
    jpxs = sorted(n for n in os.listdir(folder) if n.lower().endswith(".jpx"))
    notes = {}
    for n in jpxs:
        why = (["named in the .xml"] if recorded and n.lower() == recorded.lower() else []) + \
              (["same name as the .xml"] if os.path.splitext(n)[0].lower() == stem else [])
        if why:
            notes[n] = "; ".join(why)
    sure = [n for n in jpxs if "named in the .xml" in notes.get(n, "")] or [n for n in jpxs if n in notes]
    if len(sure) == 1:
        return os.path.join(folder, sure[0])
    default = sure[0] if sure else (jpxs[0] if jpxs else None)
    chosen = locate("jpx", recorded, folder, jpxs, "ambiguous" if jpxs else "missing", default, notes) if locate else None
    if not chosen and not locate and default:
        chosen = os.path.join(folder, default)
    if not chosen:
        raise FileNotFoundError(f"No JPX was chosen for {os.path.basename(xml_path)}"
                                + (f" (it names {recorded})" if recorded else "") + f" in\n{folder}")
    return chosen


def neuroinfo_check(jpx_path):
    """Whether a JPX can be opened: what it needs beside it, found from a listing of its folder alone (quick: nothing is read from the files;
    which of several .xml / .h5 files fits is settled when the JPX is opened). {"state": "found"} when a .xml and a .h5 are there; else, if the
    JPX holds its own alignment (written by this tool) {"state": "own"}; else {"state": "missing", "missing": ["xml" and/or "h5"], "folder"}.
    {"state": "error", "text": ...} when the check itself failed (nothing is claimed then)."""
    try:
        folder = os.path.dirname(os.path.abspath(jpx_path))
        names = [n.lower() for n in os.listdir(folder)]
        has_xml = any(n.endswith(".xml") for n in names)
        has_h5 = any(n.endswith(".h5") for n in names)
        if has_xml and has_h5:
            return {"state": "found"}
        if find_aligner_json(jpx_path) is not None:       # (the slower look inside the JPX: only when something is missing)
            return {"state": "own"}
        stem = os.path.splitext(os.path.basename(jpx_path))[0]
        missing = (["xml"] if not has_xml else []) + (["h5"] if not has_h5 else [])
        return {"state": "missing", "missing": missing, "folder": folder,
                "text": f"No {' or '.join({'xml': stem + '.xml', 'h5': 'case file (.h5)'}[k] for k in missing)} in {folder}"}
    except Exception as e:
        return {"state": "error", "text": f"{type(e).__name__}: {e}"}


def _load_neuroinfo(jpx_path, locate=None):
    folder = os.path.dirname(os.path.abspath(jpx_path))
    xml_path, h5_path = _find_neuroinfo_files(jpx_path, locate)
    xml_name = os.path.basename(xml_path)
    xml = open(xml_path, encoding="latin-1").read()
    m = re.search(r'<scale x="([0-9.]+)"', xml)
    pixel_um = float(m.group(1)) if m else 0.575
    stack_outlines = {}
    xml_order = []         # the GUIDs in the order of the frames; "" for a placeholder (a blank frame NeuroInfo put in: empty GUID)
    for block in re.findall(r"<contour .*?</contour>", xml, re.S):
        found = re.search(r'name="GUID"><s>([0-9A-Fa-f]*)</s>', block)
        guid = found.group(1).upper() if found else ""
        xml_order.append(guid)
        if guid:
            stack_outlines[guid] = np.array(
                [[float(x), float(y)] for x, y in re.findall(r'<point x="([-0-9.]+)" y="([-0-9.]+)"', block)])

    frames = [b for b in read_boxes(jpx_path) if b.kind == b"jp2c"]
    with open(jpx_path, "rb") as f:
        w, h, nc = codestream_size(f, frames[0])
    stack = Stack(jpx_path, w, h, nc, pixel_um, origin=os.path.abspath(jpx_path), case_file=os.path.basename(h5_path),
                  case_file_path=os.path.abspath(h5_path))

    with _h5py().File(_h5_local(h5_path), "r") as f:
        bm = f["BrainMaker"]
        chain = {_s(r["Previous"]): _s(r["Name"]) for r in bm["OrderedSections/Contours"][()]}
        order, cur = [], ""
        while cur in chain:
            cur = chain[cur]
            order.append(cur)
        if "" in xml_order:
            # With placeholders the case file's chain has a gap ("Blank") where each one is, so the order is the XML's, which lists every
            # frame, a placeholder as a contour with no GUID.
            order = xml_order
            unknown = [g for g in order if g and g not in bm["Contours"]]
            if unknown:
                raise ValueError(f"{len(unknown)} section(s) of {xml_name} are not in {os.path.basename(h5_path)} "
                                 "(is that the case file of this reconstruction?)")
        for i, guid in enumerate(order):
            if not guid:
                stack.sections.append(placeholder_section(i))
                continue
            c = bm["Contours"][guid]
            recorded = _s(c["ImageFile"].attrs["SlideFileName"])
            name = os.path.basename(recorded.replace("\\", "/"))
            pts = c["Points"][()]
            P = np.column_stack([pts["X"], pts["Y"]]).astype(float)
            P_raw = P.copy()
            Q = stack_outlines.get(guid.upper())
            if Q is None or len(Q) != len(P):
                raise ValueError(f"{name}: outline in {xml_name} missing or doesn't match {os.path.basename(h5_path)} "
                                 "(is that the case file of this reconstruction?)")
            R, t, err = fit_rigid(P, Q)
            if err > 1.0:
                # Some source images (e.g. Zeiss .czi slides) have a different pixel size from the stack's (0.65 um against
                # 0.575 in the example this was worked out from): NeuroInfo maps one source pixel to one stack pixel, so the
                # outline in um differs by the ratio of the pixel sizes. Expressing the source outline in um at the stack's
                # pixel size makes the fit rigid again (error ~0.004 um), and the section's source "um" then are the stack's.
                spacing = c["ImageFile"].attrs.get("SpacingXY")
                scale = pixel_um / float(np.mean(spacing)) if spacing is not None and float(np.mean(spacing)) > 0 else 1.0
                R2, t2, err2 = fit_rigid(P * scale, Q)
                if err2 <= 1.0:
                    P, R, t, err = P * scale, R2, t2, err2
                    stack.source_pixel_um = round(float(np.mean(spacing)), 6)   # (offered to the user as a correction, see the aligner)
            if err > 1.0:
                raise ValueError(f"{name}: outlines don't fit a rigid transform (error {err:.2f} um)")
            stack.sections.append(Section(i, name, resolve_source(folder, name, absolute=recorded),
                                          P, R, t, source_abs_hint=recorded, raw_points=P_raw, xml_points=np.array(Q, float)))
    if len(stack.sections) != len(frames):
        raise ValueError(f"{len(stack.sections)} sections in CaseFile.H5 but {len(frames)} frames in the JPX")
    return stack


PLACEHOLDER_FRAME_BASE = 1_000_000   # the "frame" of a placeholder inserted here (not a frame of the opened JPX; its blank frame is made when
                                     # the stack is exported): this number and up, one for each, whatever the section's place


def is_new_placeholder(section):
    """A placeholder inserted in this program, whose blank frame is not in the opened JPX yet."""
    return section.placeholder and section.frame >= PLACEHOLDER_FRAME_BASE


def placeholder_section(index, frame=-1):
    """The section standing for a placeholder frame: no source image and no outline (so the tool shows the frame as it is and offers no
    editing), at the identity placement. `frame` is its frame of the JPX (default: its place), or a number from PLACEHOLDER_FRAME_BASE up
    for one that is new."""
    return Section(index, "Placeholder", "", np.zeros((0, 2)), np.eye(2), np.zeros(2), pivot_src=np.zeros(2), placeholder=True, frame=frame)


def stack_from_json(doc, folder, jpx_path=""):
    """The Stack an alignment description (see stack_json) stands for. `folder` is where relative source paths are taken from; with
    no jpx_path the stack is in memory only (a project's: its sections are rendered from their source images)."""
    if doc.get("format") != JSON_FORMAT or doc.get("version", 0) > JSON_VERSION:
        raise ValueError("Unrecognized alignment data (made by a newer version?)")
    stack = Stack(jpx_path, doc["canvas"][0], doc["canvas"][1], doc["channels"], doc["pixel_um"],
                  origin=doc.get("origin", ""), from_aligner=True, source_pixel_um=float(doc.get("source_pixel_um", 0.0)),
                  z_spacing_um=float(doc.get("z_spacing_um", 0.0)), unsaved=not jpx_path,
                  source_reduction=max(int(doc.get("source_reduction", 1) or 1), 1),
                  source_channels=tuple(int(c) for c in doc.get("source_channels") or ()),
                  source_channel_count=int(doc.get("source_channel_count", 0) or 0))
    for i, d in enumerate(doc["sections"]):
        e = Edit(**d["edit"])
        stack.sections.append(Section(
            i, d["name"], resolve_source(folder, d["name"], d.get("source_relative", ""), d.get("source_absolute", "")),
            np.array(d["case_points"], float).reshape(-1, 2), np.array(d["base_R"], float), np.array(d["base_t"], float),
            edit=copy.copy(e), saved_edit=copy.copy(e), source_abs_hint=d.get("source_absolute", ""),
            pivot_src=d["pivot_src"] if d.get("pivot_src") is not None else (    # (no pivot recorded: the first versions' default)
                np.array(d["case_points"], float).reshape(-1, 2).mean(0) if len(d["case_points"]) else None),
            czi_origin=tuple(d["czi_origin"]) if d.get("czi_origin") else None, origin_key=d.get("origin_key", ""),
            frame=d.get("frame", -1), czi_assumed=bool(d.get("czi_assumed", False)), placeholder=bool(d.get("placeholder", False)),
            pieces=[Piece.from_json(p) for p in d.get("pieces") or []],
            pieces_changed_at=float(d.get("pieces_changed_at", 0.0))))
    return stack


def _load_aligner(jpx_path, doc):
    stack = stack_from_json(doc, os.path.dirname(os.path.abspath(jpx_path)), jpx_path)
    frames = [b for b in read_boxes(jpx_path) if b.kind == b"jp2c"]
    if len(stack.sections) != len(frames):
        raise ValueError("Alignment data doesn't match the number of images in this JPX")
    return stack


def open_stack(path, locate=None, alignment=None, read_only=False):
    """Open a JPX written by this tool, or a NeuroInfo reconstruction (a .jpx
    with reconstruction.xml and CaseFile.H5 beside it, or that folder). `locate` is asked for NeuroInfo files that are not
    beside the JPX (see _find_neuroinfo_files). `alignment`, if given, is a project's saved alignment (see stack_json) of this JPX:
    the stack is made from it (its sections name their frames), and no NeuroInfo file is needed. A JPX with no alignment data and no
    reconstruction file in its folder, or any JPX with `read_only`, opens read-only (_load_read_only)."""
    if os.path.isdir(path):
        names = {n.lower(): n for n in os.listdir(path)}
        if "reconstruction.jpx" not in names:
            raise FileNotFoundError(f"No reconstruction.jpx in {path}")
        path = os.path.join(path, names["reconstruction.jpx"])
    if alignment is not None:
        stack = stack_from_json(alignment, os.path.dirname(os.path.abspath(path)), path)
        n_frames = len([b for b in read_boxes(path) if b.kind == b"jp2c"])
        if any(s.frame >= n_frames and not is_new_placeholder(s) for s in stack.sections):
            raise ValueError("The project's alignment is of another JPX (it names frames this one doesn't have).")
        # (which channels the JPX holds is the JPX's to say: a project keeps its alignment as of all of them)
        own = find_aligner_json(path) or {}
        if own:
            stack.channels = int(own["channels"])
            stack.source_channels = tuple(int(c) for c in own.get("source_channels") or ())
            stack.source_channel_count = int(own.get("source_channel_count", 0) or 0)
    else:
        doc = find_aligner_json(path)
        if doc:
            stack = _load_aligner(path, doc)
        elif read_only or not has_reconstruction_file(path):
            stack = _load_read_only(path)
        else:
            stack = _load_neuroinfo(path, locate)
    stack.bit_depth = jpx_bit_depth(path) or stack.bit_depth
    # The XMP repeats channel names once per image; the first `channels` apply
    stack.z_spacing_um = read_xmp_spacing(path) or (_xmp_number(path, "xmp:SpacingZ") if stack.read_only else 0.0)
    info = read_xmp_channels(path)[:stack.channels]
    if not info and stack.channels == 3 and jpx_enumerated_colorspace(path) == 16:
        # (no channel names or colors of NeuroInfo's: a picture in color, whose three components are its red, green and blue)
        info = [ChannelInfo("Red", (255, 0, 0)), ChannelInfo("Green", (0, 255, 0)), ChannelInfo("Blue", (0, 0, 255))]
    stack.channel_info = info + [ChannelInfo(f"channel {i}", (255, 255, 255))
                                 for i in range(len(info), stack.channels)]
    return stack


def stack_json(stack, out_path):
    out_folder = os.path.dirname(os.path.abspath(out_path))
    secs = []
    for s in stack.sections:
        src = s.source_path or s.source_abs_hint
        rel = ""
        if s.source_path:
            try:
                rel = os.path.relpath(s.source_path, out_folder)
            except ValueError:  # different drive
                rel = ""
        secs.append({
            "name": s.name,
            "source_relative": rel.replace("\\", "/"),
            "source_absolute": os.path.abspath(src).replace("\\", "/") if src else "",
            "base_R": np.round(s.R, 12).tolist(),
            "base_t": np.round(s.t, 6).tolist(),
            "case_points": np.round(s.case_points, 4).tolist(),
            "pivot_src": np.round(s.pivot_src, 6).tolist(),
            "edit": asdict(s.edit),
            "origin_key": s.origin_key,
            "frame": s.frame,                      # (which frame of the JPX this section is: its position can change, and sections be deleted)
        })
        if s.czi_origin is not None:
            secs[-1]["czi_origin"] = [round(float(v), 4) for v in s.czi_origin]
        if s.czi_assumed:
            secs[-1]["czi_assumed"] = True        # (its position is the scan's shared one, not yet checked against the section's own frame)
        if s.placeholder:
            secs[-1]["placeholder"] = True
        if s.pieces:
            secs[-1]["pieces"] = [p.to_json() for p in s.pieces]
        if s.pieces_changed_at:
            secs[-1]["pieces_changed_at"] = round(s.pieces_changed_at, 3)
    # Version 2 only when needed (an outline was edited or removed, so the pivot is no longer the outline's centroid);
    # otherwise the file stays readable by the first version of this tool.
    needs_v2 = any(not len(s.case_points) or not np.allclose(s.pivot_src, s.case_points.mean(0), atol=1e-4)
                   for s in stack.sections)
    # (version 3 only with pieces: an older version refuses the file rather than losing them unseen)
    # (version 4 only at a reduced resolution: an older one would place the source images at half their size)
    reduced = {"source_reduction": stack.source_reduction} if stack.source_reduction > 1 else {}
    # (version 5 only with some of the channels: an older one would render an edited section with all of them)
    some = {"source_channels": list(stack.source_channels), "source_channel_count": stack.source_channel_count} if stack.source_channels else {}
    return {
        "format": JSON_FORMAT,
        "version": 5 if some else 4 if reduced else 3 if any(s.pieces or s.pieces_changed_at for s in stack.sections) else 2 if needs_v2 else 1,
        "created": datetime.datetime.now().isoformat(timespec="seconds"),
        "origin": stack.origin, "pixel_um": stack.pixel_um, "z_spacing_um": stack.z_spacing_um,
        "source_pixel_um": stack.source_pixel_um, **reduced, **some,
        "canvas": [stack.canvas_w, stack.canvas_h], "channels": stack.channels,
        "sections": secs,
    }


##################################################
#
#    Rendering
#
##################################################

def pick_channels(image, stack):
    """Of a source image (H x W x C), the channels that are the stack's (Stack.source_channels); all of them for most stacks."""
    keep = stack.source_channels
    if not keep:
        return image
    if image.ndim != 3 or image.shape[2] <= max(keep):
        n = image.shape[2] if image.ndim == 3 else 1
        raise ValueError(f"A source image has {n} channel(s) now, but this stack was exported with channel(s) "
                         f"{', '.join(str(c + 1) for c in keep)} of {stack.source_channel_count or max(keep) + 1}.")
    return image[..., list(keep)]


def with_channels(stack, keep):
    """A copy of the stack to export with only its channels number `keep` (in their order); itself if that is all of them."""
    keep = tuple(sorted(set(keep)))
    if not keep or keep[0] < 0 or keep[-1] >= stack.channels:
        raise ValueError("No such channels in this stack.")
    if len(keep) == stack.channels:
        return stack
    out = copy.copy(stack)
    out.channels = len(keep)
    out.channel_info = [stack.channel_info[c] for c in keep if c < len(stack.channel_info)]
    out.source_channels = tuple(stack.source_channels[c] for c in keep) if stack.source_channels else keep
    out.source_channel_count = stack.source_channel_count or stack.channels
    out.frame_channels = keep if stack.jpx_path else ()
    return out


def canvas_to_source_matrix(R, t, pixel_um):
    """2x3 affine M with [col, row] = M @ [u, v, 1]: stack canvas pixel ->
    source pixel, for the transform (R, t) from source um to stack um."""
    to_um = np.diag([pixel_um, -pixel_um])          # pixel -> um (y up)
    to_px = np.diag([1 / pixel_um, -1 / pixel_um])  # um -> pixel
    Rinv = np.linalg.inv(R)
    lin = to_px @ Rinv @ to_um
    off = -to_px @ Rinv @ t
    return np.column_stack([lin, off])


##################################################
#
#    Zeiss .czi sources
#
# A slide scan holds several scenes (one per section, in a grid), each with its position (bbox) in one big pixel grid
# and a pyramid of resolutions. NeuroInfo keeps each section's outline in um relative to a slide origin it does not record,
# in a y-up frame: this tool's source pixel (col, row) of such a section is the slide pixel (col + X0, row + Y0), with
# one (X0, Y0) for the whole .czi file (czi_origin). Both are found by matching a frame of the JPX against the scans
# (calibrate_czi), after which sections are rendered from the scan like any other source image.
#
##################################################

try:
    import j2k_partial      # (reading only the parts of a JPEG 2000 frame that are needed)
except ImportError:
    j2k_partial = None

CZI_WORKERS = max(1, min(os.cpu_count() or 1, 16))   # threads for decoding a scan's tiles (the reader's default is one: 6 s a scene)
_czi_lock = threading.RLock()   # (installing the reader library, and making the locks below)
_czi_files = {}
_czi_locks = {}


def _czi_lock_for(path):
    """The lock of one .czi file. The reader seeks and reads in one file object, so reads of a file take turns; but different
    files are independent, and one lock for all of them made the scans wait for each other."""
    key = os.path.normcase(os.path.abspath(path))
    lock = _czi_locks.get(key)
    if lock is None:
        with _czi_lock:
            lock = _czi_locks.setdefault(key, threading.RLock())
    return lock


def czi_file(path):
    """The (cached) open czifile.CziFile for `path`; installs the reader library first if needed."""
    key = os.path.normcase(os.path.abspath(path))
    with _czi_lock_for(path):
        if key not in _czi_files:
            with _czi_lock:
                ensure_packages(CZI_PACKAGES, exit_on_failure=False)
                import czifile
            _czi_files[key] = czifile.CziFile(path)
        return _czi_files[key]


_czi_boxes = {}
_czi_stage = {}


def czi_scenes(path):
    """Position of each scene in the slide's pixel grid: [(x0, y0, width, height), ...]. Remembered, and answered without
    taking the reader's lock once known: the window asks for it on every redraw, and must not wait for a scene being read."""
    key = os.path.normcase(os.path.abspath(path))
    boxes = _czi_boxes.get(key)
    if boxes is None:
        with _czi_lock_for(path):
            cz = czi_file(path)
            boxes = _czi_boxes[key] = [tuple(int(v) for v in cz.scenes[i].bbox) for i in range(len(cz.scenes))]
    return boxes


def czi_scene_stage(path):
    """The scenes as the scan's metadata places them, in the stage's um: [(centre x, centre y, width, height), ...] by scene
    index (the <CenterPosition> and <ContourSize> of each <Scene>: where the operator put the scan region, and its size).
    These are not the scenes' pixel boxes (czi_scenes), which record where the tiles were actually acquired. []
    if the file has no such metadata."""
    key = os.path.normcase(os.path.abspath(path))
    found = _czi_stage.get(key)
    if found is None:
        with _czi_lock_for(path):
            cz = czi_file(path)
            md = cz.metadata() if callable(getattr(cz, "metadata", None)) else cz.metadata
        md = md if isinstance(md, str) else str(md)
        found = {}
        for idx, centre, size in re.findall(r'<Scene Index="(\d+)"[^>]*>.*?<CenterPosition>([^<]*)</CenterPosition>'
                                            r'.*?<ContourSize>([^<]*)</ContourSize>', md, re.S):
            try:
                (cx, cy), (w, h) = [[float(v) for v in a.split(",")] for a in (centre, size)]
                found[int(idx)] = (cx, cy, w, h)
            except ValueError:
                pass
        found = _czi_stage[key] = [found[i] for i in sorted(found)] if found else []
    return found


_czi_tile_lists = {}


def czi_tiles(path):
    """The full-resolution tiles of a scan, in its pixel grid: [(scene, x, y, width, height), ...], each place once (the channels
    of a tile share it). From the file's directory of tiles, so quick."""
    key = os.path.normcase(os.path.abspath(path))
    found = _czi_tile_lists.get(key)
    if found is None:
        with _czi_lock_for(path):
            entries = list(czi_file(path).subblock_directory)
        seen = set()
        for e in entries:
            dims = tuple(e.dims)
            if "X" not in dims or "Y" not in dims or max(e.scale[dims.index("X")], e.scale[dims.index("Y")]) != 1:
                continue
            xi, yi = dims.index("X"), dims.index("Y")
            seen.add((int(e.scene_index or 0), int(e.start[xi]), int(e.start[yi]), int(e.shape[xi]), int(e.shape[yi])))
        found = _czi_tile_lists[key] = sorted(seen)
    return found


_czi_region_contours = {}


def czi_region_contours(path):
    """The traced contour of each scan region, in the stage's um: {scene index: array of (x, y) points}. From the <Contour> of the
    <TileRegion> that the scene's <Scene> names (its RegionId). {} if the file has none."""
    key = os.path.normcase(os.path.abspath(path))
    found = _czi_region_contours.get(key)
    if found is None:
        import xml.etree.ElementTree as ET
        root = ET.fromstring(czi_metadata_xml(path).encode("utf-8"))
        regions = {r.get("Id"): r for r in root.iter("TileRegion")}
        found = {}
        for el in root.iter("Scene"):
            reg = regions.get((el.findtext("RegionId") or "").strip())
            text = (reg.findtext("Contour/Points") or "") if reg is not None else ""
            try:
                pts = np.array([[float(v) for v in p.split(",")] for p in text.split()], float)
            except ValueError:
                continue
            if len(pts):
                found[int(el.get("Index"))] = pts
        _czi_region_contours[key] = found
    return found


def czi_metadata_xml(path):
    """The scan's whole metadata (the XML text stored in the .czi)."""
    with _czi_lock_for(path):
        cz = czi_file(path)
        md = cz.metadata() if callable(getattr(cz, "metadata", None)) else cz.metadata
    return md if isinstance(md, str) else str(md)


def czi_scene_level_shape(path, scene, level):
    """(height, width) of a scene's pyramid level, in its pixels."""
    with _czi_lock_for(path):
        lv = czi_file(path).scenes[scene].levels[level]
        return int(lv.shape[-2]), int(lv.shape[-1])


def czi_levels(path, scene=0):
    with _czi_lock_for(path):
        return len(czi_file(path).scenes[scene].levels)


def czi_read(path, scene, level=0):
    """A scene at pyramid `level` (each level halves the resolution), H x W x C."""
    yield_to_foreground()
    with _czi_lock_for(path):
        arr = czi_file(path).scenes[scene].levels[level].asarray(maxworkers=CZI_WORKERS)
    if arr.ndim == 2:
        arr = arr[None]
    return np.moveaxis(arr, 0, -1)


def czi_read_region(path, scene, x, y, w, h):
    """The part (x, y, w, h) of a scene at full resolution, in slide pixels, as H x W x C (zeros where the scene does not
    reach). Only the tiles under it are read, which is far quicker than the whole scene."""
    yield_to_foreground()
    with _czi_lock_for(path):
        level = czi_file(path).scenes[scene].levels[0]
        try:
            arr = level(roi=(int(x), int(y), int(w), int(h))).asarray(maxworkers=CZI_WORKERS)
        except ValueError:   # (no tile under the region at all: nothing there)
            arr = np.zeros((level.shape[0], int(h), int(w)), level.dtype)
    if arr.ndim == 2:
        arr = arr[None]
    return np.moveaxis(arr, 0, -1)


def czi_read_level_window(path, scene, level, x, y, w, h):
    """The window (x, y, w, h) of a scene's pyramid `level`, in that level's pixels counted from the corner of the array czi_read gives
    (zeros where the window reaches past the scene), as H x W x C: what czi_read(...)[y:y + h, x:x + w] would hold, but only the tiles
    under the window are read."""
    yield_to_foreground()
    S = 2 ** level
    with _czi_lock_for(path):
        lv = czi_file(path).scenes[scene].levels[level]
        bx, by = lv.bbox[0], lv.bbox[1]      # (where the level's array starts, in this level's pixels of the slide's grid)
        lh, lw = lv.shape[-2], lv.shape[-1]
        x0, y0, x1, y1 = max(int(x), 0), max(int(y), 0), min(int(x) + int(w), lw), min(int(y) + int(h), lh)
        out = np.zeros((int(h), int(w), lv.shape[0] if len(lv.shape) == 3 else 1), lv.dtype)
        if x1 > x0 and y1 > y0:
            try:
                arr = lv(roi=(S * (bx + x0), S * (by + y0), S * (x1 - x0), S * (y1 - y0))).asarray(maxworkers=CZI_WORKERS)
            except ValueError:   # (no tile under the window)
                return out
            if arr.ndim == 2:
                arr = arr[None]
            arr = np.moveaxis(arr, 0, -1)
            hh, ww = min(arr.shape[0], y1 - y0), min(arr.shape[1], x1 - x0)
            out[y0 - int(y):y0 - int(y) + hh, x0 - int(x):x0 - int(x) + ww] = arr[:hh, :ww]
    return out


def _area_centroid(P):
    x, y = P[:, 0], P[:, 1]
    x1, y1 = np.roll(x, -1), np.roll(y, -1)
    a = x * y1 - x1 * y
    A = a.sum() / 2
    if abs(A) < 1e-9:
        return P.mean(0)
    return np.array([((x + x1) * a).sum() / (6 * A), ((y + y1) * a).sum() / (6 * A)])


_czi_stage_offsets = {}


def czi_stage_offsets(path, pixel_um):
    """The offset (px) with which a stage position becomes a slide pixel: pixel = stage_um / pixel_um - offset, for each scene
    ({scene: (x, y)}). From the stage position that a few tiles state in their own metadata (the tile's centre) against where
    the tile lies in the slide's grid. The offset is the same for the whole scan (the scenes differ by 15 to 35 px, 10 to 20 um,
    in the scans looked at), so a tile from each of three scenes is read, not one from every scene: every read is a seek in a file
    of gigabytes. {} if the tiles state no stage position."""
    key = (os.path.normcase(os.path.abspath(path)), round(pixel_um, 6))
    found = _czi_stage_offsets.get(key)
    if found is None:
        import xml.etree.ElementTree as ET
        found = {}
        try:
            with _czi_lock_for(path):
                cz = czi_file(path)
                tiles = {}
                for e in cz.subblock_directory:
                    dims = tuple(e.dims)
                    if "X" in dims and "Y" in dims and max(e.scale[dims.index("X")], e.scale[dims.index("Y")]) == 1:
                        tiles.setdefault(int(e.scene_index or 0), []).append(e)
                scenes = sorted(tiles)
                offs = []
                for sc in sorted({scenes[0], scenes[len(scenes) // 2], scenes[-1]}) if scenes else ():
                    e = tiles[sc][len(tiles[sc]) // 2]
                    dims = tuple(e.dims)
                    root = ET.fromstring((e.read_segment_data(cz).metadata() or "<x/>").encode("utf-8"))
                    sx, sy = root.findtext(".//StageXPosition"), root.findtext(".//StageYPosition")
                    if sx is None or sy is None:
                        continue
                    xi, yi = dims.index("X"), dims.index("Y")
                    offs.append((float(sx) / pixel_um - (e.start[xi] + e.shape[xi] / 2),
                                 float(sy) / pixel_um - (e.start[yi] + e.shape[yi] / 2)))
                if offs:
                    off = tuple(np.median(np.array(offs), axis=0))
                    found = {sc: off for sc in scenes}
        except Exception:
            found = {}
        _czi_stage_offsets[key] = found
    return found


def czi_region_plan(stack, path, sections, tol_um=800.0, reach_um=2500.0, max_hints=4):
    """Which scan region each section probably lies in, and so where its origin (X0, Y0) would be: {section.index: [(scene, X0, Y0),
    ...]}, the likeliest first. The operator traced a contour round the tissue of each region (in the scan's metadata, in stage um);
    a section's own centroid lies near the centroid of its region's contour (within about 500 um in the sections measured), and
    the sections lie in the case file much as the regions do on the scan, so that the two sets of centroids differ by one shift
    (and, in some versions, a mirroring of x or of y). That shift is found by letting every pair of a section and a region propose
    one and counting how many sections then have a region within tol_um; each mirroring is tried. Sections without a region near
    their place (a stray fragment, or two pieces in one region) get none. When the mirrorings fit about equally well (a regular
    grid of pieces looks alike mirrored) a section gets the region of each. {} where no clear shift is found, or the scan has no
    contours or states no stage positions: the section is then looked for as without."""
    pxs = stack.source_pixel_um or stack.pixel_um
    contours = czi_region_contours(path)
    offsets = czi_stage_offsets(path, pxs)
    ids = [j for j in sorted(contours) if j in offsets]
    secs = [s_ for s_ in sections if len(s_.saved_points)]
    if len(ids) < 2 or len(secs) < 3:
        return {}
    R = np.array([_area_centroid(contours[j]) for j in ids])                       # (stage um)
    C = np.array([_area_centroid(np.asarray(s_.saved_points, float)) for s_ in secs])      # (case file um)
    sample = np.linspace(0, len(secs) - 1, min(len(secs), 40)).astype(int)
    fits = []      # (inliers, cost, signs, shift)
    for sx in (1, -1):
        for sy in (1, -1):
            signs = np.array([sx, sy], float)
            X = C * signs
            trial = (R[None, :, :] - X[sample][:, None, :]).reshape(-1, 2)           # every shift a (section, region) pair proposes
            d = np.linalg.norm(X[sample][None, :, None, :] + trial[:, None, None, :] - R[None, None, :, :], axis=3).min(axis=2)
            score = (d <= tol_um).sum(axis=1) * 1e6 - np.minimum(d, 2 * tol_um).sum(axis=1)
            t = trial[int(np.argmax(score))]
            for _ in range(2):       # (settled on the sections that fit)
                dist = np.linalg.norm(X[:, None, :] + t - R[None, :, :], axis=2)
                near = dist.min(axis=1) <= tol_um
                if near.any():
                    t = t + np.median(R[dist.argmin(axis=1)][near] - (X[near] + t), axis=0)
            dist = np.linalg.norm(X[:, None, :] + t - R[None, :, :], axis=2)
            ok = dist.min(axis=1) <= tol_um
            fits.append((int(ok.sum()), float(np.minimum(dist.min(axis=1), 2 * tol_um).sum()), signs, t))
    fits.sort(key=lambda f: (-f[0], f[1]))
    best = fits[0]
    if best[0] < max(3, 0.5 * len(secs)):
        return {}
    chosen = [f for f in fits if f[0] >= 0.9 * best[0] and f[1] <= 1.25 * best[1] + 1e-6][:2]
    plan = {}
    for k, s_ in enumerate(secs):
        c = C[k]
        out = []
        for _, _, signs, t in chosen:
            dist = np.linalg.norm(c * signs + t - R, axis=1)
            for r in np.argsort(dist)[:2]:
                if dist[r] <= reach_um and ids[r] not in [o[0] for o in out]:
                    g = _area_centroid(contours[ids[r]]) / pxs - np.array(offsets[ids[r]])
                    out.append((ids[r], float(g[0] - c[0] / stack.pixel_um), float(g[1] + c[1] / stack.pixel_um)))
        if out:
            plan[s_.index] = out[:max_hints]
    return plan


def czi_scene_of(section, stack):
    """Index of the scene holding the section's outline (the one with most of the outline's points inside)."""
    boxes = czi_scenes(section.source_path)
    P = section.saved_points if len(section.saved_points) else section.pivot_src.reshape(1, 2)
    X = P[:, 0] / stack.pixel_um + section.czi_origin[0]
    Y = -P[:, 1] / stack.pixel_um + section.czi_origin[1]
    inside = [int(np.sum((X >= x0) & (X < x0 + w) & (Y >= y0) & (Y < y0 + h))) for x0, y0, w, h in boxes]
    return int(np.argmax(inside))


def czi_scene_if_known(section, stack):
    """czi_scene_of, or None where it can't be told without waiting: the section isn't from a .czi, isn't located on it yet, or the
    scan's scenes haven't been read (so that a list of sections can ask for every one at any time)."""
    if section.czi_origin is None or not section.source_path.lower().endswith(".czi"):
        return None
    if os.path.normcase(os.path.abspath(section.source_path)) not in _czi_boxes:
        return None
    return czi_scene_of(section, stack)


def section_source_offset(section, stack):
    """(dx, dy): the section's source pixel (col, row) is at (col + dx, row + dy) in the array that is read for it (the scene
    of a .czi; zero for ordinary images)."""
    if section.czi_origin is None or not section.source_path.lower().endswith(".czi"):
        return 0.0, 0.0
    x0, y0, _, _ = czi_scenes(section.source_path)[czi_scene_of(section, stack)]
    return float(section.czi_origin[0] - x0), float(section.czi_origin[1] - y0)


def czi_slide_thumbnail(path, max_px=300, colors=None):
    """A small picture of the whole slide scan (the scenes put side by side where they lie): (8-bit image, (x0, y0, k)) where
    slide pixel (X, Y) is at ((X - x0) / k, (Y - y0) / k) in the image. With `colors` (an (r, g, b) for each channel) the picture
    of the channels in those colors follows as a third item: (gray, (x0, y0, k), 8-bit RGB image)."""
    boxes = czi_scenes(path)
    gx0, gy0 = min(b[0] for b in boxes), min(b[1] for b in boxes)
    gx1, gy1 = max(b[0] + b[2] for b in boxes), max(b[1] + b[3] for b in boxes)
    k = max(gx1 - gx0, gy1 - gy0) / max_px
    out = np.zeros((int(np.ceil((gy1 - gy0) / k)), int(np.ceil((gx1 - gx0) / k))), np.float32)
    chans = None
    for i, (x0, y0, w, h) in enumerate(boxes):
        level = int(min(max(np.floor(np.log2(max(k, 1))), 0), czi_levels(path, i) - 1))
        raw = czi_read(path, i, level).astype(np.float32)
        img = raw.mean(2)
        tw, th = max(1, round(w / k)), max(1, round(h / k))
        img = cv2.resize(img, (tw, th), interpolation=cv2.INTER_AREA)
        px, py = round((x0 - gx0) / k), round((y0 - gy0) / k)
        if colors:
            if chans is None:
                chans = np.zeros(out.shape + (raw.shape[2],), np.float32)
            each = np.stack([cv2.resize(raw[:, :, c], (tw, th), interpolation=cv2.INTER_AREA) for c in range(raw.shape[2])], axis=2)
            rc = chans[py:py + th, px:px + tw]
            np.maximum(rc, each[:rc.shape[0], :rc.shape[1]], out=rc)
        region = out[py:py + th, px:px + tw]
        # (a scene's box has empty corners where its tile grid does not reach, and the box overlaps the neighbours' data: the
        # brighter of what is there and what the scene has, so that an empty corner does not wipe out the neighbour's picture)
        np.maximum(region, img[:region.shape[0], :region.shape[1]], out=region)
    hi = max(float(np.percentile(out[out > 0], 99.5)) if (out > 0).any() else 1.0, 1.0)
    gray = (np.clip(out / hi, 0, 1) ** 0.6 * 255).astype(np.uint8)
    if not colors:
        return gray, (gx0, gy0, k)
    rgb = np.zeros(out.shape + (3,), np.float32)
    for c in range(chans.shape[2]):     # (each channel stretched on its own, then shown in its color)
        v = chans[:, :, c]
        hi_c = max(float(np.percentile(v[v > 0], 99.5)) if (v > 0).any() else 1.0, 1.0)
        rgb += (np.clip(v / hi_c, 0, 1) ** 0.6)[:, :, None] * (np.array(colors[c % len(colors)], np.float32) / 255)
    return gray, (gx0, gy0, k), (np.clip(rgb, 0, 1) * 255).astype(np.uint8)


def render_czi_previews(stack, sections, scenes, lock, on_done=None, stop=None, workers=None):
    """Make the previews of .czi sections (the scene each lies in, once per scene, into the dict `scenes`, guarded by `lock`), the slide scans in
    parallel: a scan is read by one thread at a time (see _czi_lock_for), so one thread per scan, up to `workers` scans at once, each doing
    that scan's sections in the order given. on_done(section, preview or None, error or None) is called as each is ready (from the threads);
    `stop`, an Event, ends the work early."""
    if workers is None:       # most of the cores (two are left for the window and the rest), at most 8: each decodes a big picture
        workers = max(2, min(8, (os.cpu_count() or 4) - 2))
    by_path = {}
    for s in sections:
        by_path.setdefault(s.source_path, []).append(s)

    def one_scan(group):
        for s in group:
            if stop is not None and stop.is_set():
                return
            try:
                key = (s.source_path, czi_scene_of(s, stack))
                with lock:
                    pv = scenes.get(key)
                if pv is None:
                    pv = czi_preview(s, stack, PREVIEW_MAX_PX)
                    with lock:
                        pv = scenes.setdefault(key, pv)
            except Exception as e:
                if on_done is not None:
                    on_done(s, None, e)
                continue
            if on_done is not None:
                on_done(s, pv, None)

    if not by_path:
        return
    with ThreadPoolExecutor(max_workers=max(1, min(workers, len(by_path))), initializer=lower_thread_priority) as pool:
        list(pool.map(one_scan, by_path.values()))


def czi_preview(section, stack, max_px):
    """(image H x W x C, k) for a section's scene at the coarsest pyramid level that is still at least max_px on its long
    side (k source pixels per image pixel), as (img, kx, ky) like the aligner's other previews."""
    path = section.source_path
    scene = czi_scene_of(section, stack)
    _, _, w, h = czi_scenes(path)[scene]
    level = 0
    while level + 1 < czi_levels(path, scene) and max(w, h) / 2 ** level > max_px:
        level += 1
    img = czi_read(path, scene, level)
    return img, w / img.shape[1], h / img.shape[0]


def _czi_template(frame_mean, section, stack, S, box, pre_reduced=False):
    """The frame resampled into source pixels (S source px per template px) over box = (cmin, rmin, cmax, rmax). With
    pre_reduced, frame_mean is already the frame at 1/S (a reduced decode), not the full one."""
    cmin, rmin, cmax, rmax = box
    R, t = section.effective()
    M = np.vstack([canvas_to_source_matrix(R, t, stack.pixel_um), [0, 0, 1]])   # canvas px -> source px
    small = frame_mean if (S == 1 or pre_reduced) else cv2.resize(
        frame_mean, (frame_mean.shape[1] // S, frame_mean.shape[0] // S), interpolation=cv2.INTER_AREA)
    B = np.array([[S, 0, cmin], [0, S, rmin], [0, 0, 1]], float)                 # template px -> source px
    D = np.array([[1 / S, 0, 0.5 / S - 0.5], [0, 1 / S, 0.5 / S - 0.5], [0, 0, 1]]) if S > 1 else np.eye(3)
    A = (D @ np.linalg.inv(M) @ B)[:2]                                          # template px -> (shrunk) frame px
    tw, th = int(np.ceil((cmax - cmin) / S)), int(np.ceil((rmax - rmin) / S))
    return cv2.warpAffine(small, A, (tw, th), flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP,
                          borderMode=cv2.BORDER_CONSTANT, borderValue=0)


def _best_match(image, template):
    """(score, (x, y) with sub-pixel refinement) of the best normalized-correlation position of template in image."""
    res = cv2.matchTemplate(image, template, cv2.TM_CCOEFF_NORMED)
    _, score, _, (x, y) = cv2.minMaxLoc(res)
    fx, fy = float(x), float(y)
    if 0 < x < res.shape[1] - 1:
        a, b, c = res[y, x - 1], res[y, x], res[y, x + 1]
        if a - 2 * b + c < 0:
            fx += 0.5 * (a - c) / (a - 2 * b + c)
    if 0 < y < res.shape[0] - 1:
        a, b, c = res[y - 1, x], res[y, x], res[y + 1, x]
        if a - 2 * b + c < 0:
            fy += 0.5 * (a - c) / (a - 2 * b + c)
    return float(score), (fx, fy)


def _czi_outline_box(section, stack):
    """The section's outline in source pixels, padded: (cmin, rmin, cmax, rmax)."""
    P = section.saved_points
    cols, rows = P[:, 0] / stack.pixel_um, -P[:, 1] / stack.pixel_um
    pad = 0.08 * max(np.ptp(cols), np.ptp(rows))
    return cols.min() - pad, rows.min() - pad, cols.max() + pad, rows.max() + pad


def _crop_zero(arr, x0, y0, x1, y1):
    """arr[y0:y1, x0:x1] where the part outside arr (a section can reach past its scene) reads as zeros."""
    out = np.zeros((y1 - y0, x1 - x0) + arr.shape[2:], arr.dtype)
    cx0, cy0, cx1, cy1 = max(x0, 0), max(y0, 0), min(x1, arr.shape[1]), min(y1, arr.shape[0])
    if cx1 > cx0 and cy1 > cy0:
        out[cy0 - y0:cy1 - y0, cx0 - x0:cx1 - x0] = arr[cy0:cy1, cx0:cx1]
    return out


def czi_candidates(stack, czi_path, section, frame, coarse=None, hint=None, pre_reduced=0, scenes=None):
    """Coarse matches of the section's frame (H x W x C) against every scene of the scan: [(score, scene, X0, Y0), ...], best
    first, each with the origin it implies (to within a few pixels). `coarse` is a dict that keeps the scenes' coarse images
    from one call to the next (they are the same for every section of the scan). With hint = (X0, Y0, band_x, band_y), the
    origin is only looked for within that band around the expected one (far fewer places to try). With `scenes` (a set of scene
    numbers) only those scenes are searched."""
    boxes = czi_scenes(czi_path)
    level = min(3, min(czi_levels(czi_path, i) for i in range(len(boxes))) - 1)
    S = 2 ** level
    box = _czi_outline_box(section, stack)
    if pre_reduced:   # (frame is already a 1/pre_reduced picture, 2-D mean over the channels; S must equal it)
        S, level = pre_reduced, int(np.log2(pre_reduced))
        tmpl = _czi_template(frame, section, stack, S, box, pre_reduced=True)
    else:
        tmpl = _czi_template(frame.astype(np.float32).mean(2), section, stack, S, box)
    found = []
    for i, (x0, y0, w, h) in enumerate(boxes):
        if scenes is not None and i not in scenes:
            continue
        key = (czi_path, i, level)
        ph, pw = tmpl.shape[0] // 2, tmpl.shape[1] // 2      # (the template's padding may reach past the scene)
        if hint is None:
            if coarse is not None and key in coarse:
                arr = coarse[key]
            else:
                arr = pick_channels(czi_read(czi_path, i, level), stack).astype(np.float32).mean(2)
                if coarse is not None:
                    coarse[key] = arr
            img = _crop_zero(arr, -pw, -ph, arr.shape[1] + pw, arr.shape[0] + ph)
            left, top = -pw, -ph
        else:
            hx, hy, bx, by = hint
            ex, ey = (hx + box[0] - x0) / S, (hy + box[1] - y0) / S      # where the template should lie in this scene
            wx, wy = int(np.ceil(bx / S)), int(np.ceil(by / S))
            if coarse is not None and key in coarse:
                arr = coarse[key]
                lh, lw = arr.shape[:2]
            else:
                shape = czi_scene_level_shape(czi_path, i, level)
                lh, lw = shape
                arr = None
            if ex > lw + wx or ex + tmpl.shape[1] < -wx or ey > lh + wy or ey + tmpl.shape[0] < -wy:
                continue   # (the expected place is not in this scene)
            left, top = int(round(ex)) - wx, int(round(ey)) - wy
            if arr is not None:
                img = _crop_zero(arr, left, top, left + tmpl.shape[1] + 2 * wx, top + tmpl.shape[0] + 2 * wy)
            else:   # (only the tiles under the window are read, not the scene)
                img = pick_channels(czi_read_level_window(czi_path, i, level, left, top, tmpl.shape[1] + 2 * wx, tmpl.shape[0] + 2 * wy),
                                    stack).astype(np.float32).mean(2)
        score, (fx, fy) = _best_match(img, tmpl)
        found.append((score, i, x0 + S * (fx + left) - box[0], y0 + S * (fy + top) - box[1]))
    return sorted(found, reverse=True)


def czi_refine(stack, czi_path, section, frame, scene, X0, Y0, steps=((2, 16, None), (0, 8, 1500))):
    """(X0, Y0, score) improved to a fraction of a pixel, from a coarse estimate, by matching at finer pyramid levels."""
    x0, y0 = czi_scenes(czi_path)[scene][:2]
    fmean = frame.astype(np.float32).mean(2)
    box = _czi_outline_box(section, stack)
    score = 0.0
    for level, window, central in steps:
        S = 2 ** level
        b = box
        if central:
            cx, cy = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
            b = (cx - central / 2, cy - central / 2, cx + central / 2, cy + central / 2)
        tmpl = _czi_template(fmean, section, stack, S, b)
        th, tw = tmpl.shape
        ex, ey = (X0 + b[0] - x0) / S, (Y0 + b[1] - y0) / S      # expected position of the template in the scene array
        ax0, ay0 = int(round(ex)) - window, int(round(ey)) - window
        if level == 0:   # (only the tiles under the window are read)
            img = pick_channels(czi_read_region(czi_path, scene, x0 + ax0, y0 + ay0, tw + 2 * window, th + 2 * window),
                                stack).astype(np.float32).mean(2)
        else:
            arr = pick_channels(czi_read(czi_path, scene, level), stack)
            img = _crop_zero(arr, ax0, ay0, ax0 + tw + 2 * window, ay0 + th + 2 * window).astype(np.float32).mean(2)
            del arr
        score, (fx, fy) = _best_match(img, tmpl)
        X0, Y0 = x0 + S * (ax0 + fx) - b[0], y0 + S * (ay0 + fy) - b[1]
    return float(X0), float(Y0), float(score)


# --- locating a section from a reduced decode of its frame and a full-resolution window of it ---
#
# Decoding a whole frame costs seconds (10 s for a 16530 x 11900 one); a section can be placed just as well from a quick 1/8 decode
# (for the search over the scan) and one small window of the frame at full resolution, read without decoding the rest. The
# window is the busiest one (most edges) that lies well inside the outline: NeuroInfo blanks its frames outside the outline
# along a stair-step edge, so near the outline the frame and the scan do not hold the same pixels.

RASTERIO_PACKAGES = {"rasterio": "rasterio"}   # (GDAL's OpenJPEG: it can decode just a window of a frame)
DECODE_BLOCK_PX = 1024   # the block size of the JPEG 2000 reader (GDAL) for these frames
WINDOW_PX = 500          # the first try; if it does not match well, the larger one
WINDOW_PX_LARGE = 1600
WINDOW_MARGIN_PX = 80    # the window stays this far inside the outline
GOOD_MATCH = 0.95
_rasterio_mods = []
_rasterio_lock = threading.Lock()


def rasterio_modules():
    """(MemoryFile, Window) from rasterio (installed on first use), or None if it cannot be had (the older, slower way is used)."""
    with _rasterio_lock:
        if not _rasterio_mods:
            try:
                ensure_packages(RASTERIO_PACKAGES, exit_on_failure=False)
                import warnings
                import rasterio
                from rasterio.io import MemoryFile
                from rasterio.windows import Window
                warnings.filterwarnings("ignore", category=rasterio.errors.NotGeoreferencedWarning)
                _rasterio_mods.append((MemoryFile, Window))
            except Exception:
                _rasterio_mods.append(None)
        return _rasterio_mods[0]


class _Frame:
    """The compressed frame of a section (one JPEG 2000 codestream): decoded only as much as needed.

    Given as `data` (the whole codestream), or as `source` = (JPX path, the frame's box): then only the parts of the file that
    the picture or window asked for are read (see j2k_partial; about 7 MB of 59 for the 1/8 picture and a window), unless the
    codestream is not laid out for that, when the whole frame is read."""

    def __init__(self, data=None, source=None):
        self.data = data
        self.source = source
        self.layout = None
        self.partial = source is not None and j2k_partial is not None

    def _stream(self, keep_res=None, skip=None, window=None, truncate=True):
        """The codestream to decode: a reduced one when the file can give that, else the whole frame. For a reduced picture (`skip`, no window)
        and `truncate` (the default) the stream stops after the resolutions that are wanted: only their packet lengths are read from the file,
        about a quarter of what the whole layout takes, and the decoder, asked for no more than those resolutions, accepts it."""
        if self.partial:
            try:
                path, box = self.source
                with open(path, "rb") as f:
                    if self.layout is not None:
                        lay = self.layout
                    elif truncate and skip is not None and window is None:
                        lay = j2k_partial.parse_layout(f, box.payload_offset, box.payload_length, reduce=skip)   # (not kept: a window needs it all)
                    else:
                        lay = self.layout = j2k_partial.parse_layout(f, box.payload_offset, box.payload_length)
                    keep = lay.levels - skip if skip is not None else -1
                    return j2k_partial.build(f, box.payload_offset, lay, keep, window)
            except (j2k_partial.Unsupported, KeyError):
                self.partial = False
        if self.data is None:
            path, box = self.source
            with open(path, "rb") as f:
                self.data = read_payload(f, box)
        return self.data

    def reduced_mean(self, skip):
        """The frame at 1/2**skip, averaged over its channels (float32)."""
        try:
            img = imagecodecs.jpeg2k_decode(self._stream(skip=skip), skipres=skip)
        except Exception:                                  # (the decoder did not take the short stream: the whole layout, as before)
            img = imagecodecs.jpeg2k_decode(self._stream(skip=skip, truncate=False), skipres=skip)
        return img.astype(np.float32).mean(2) if img.ndim == 3 else img.astype(np.float32)

    def window_mean(self, win):
        """The window (u0, v0, w, h) of the frame at full resolution, averaged over its channels (float32)."""
        MemoryFile, Window = rasterio_modules()
        with MemoryFile(self._stream(window=win)) as mf:
            with mf.open() as ds:
                return ds.read(window=Window(*win)).astype(np.float32).mean(0)


def _canvas_to_source(section, stack):
    R, t = section.effective()
    return np.vstack([canvas_to_source_matrix(R, t, stack.pixel_um), [0, 0, 1]])


def _outline_in_canvas(section, stack, M):
    """The outline as canvas pixels (n x 2), at full resolution."""
    P = section.saved_points
    pts = np.column_stack([P[:, 0] / stack.pixel_um, -P[:, 1] / stack.pixel_um, np.ones(len(P))])
    return (np.linalg.inv(M) @ pts.T).T[:, :2]


def _covered_by_other_scenes(shape, S, M, X0, Y0, boxes, scene, margin_px):
    """Mask (at 1/S, the shape of the 1/S picture) of the canvas pixels that, for a section with origin (X0, Y0) on `scene`, lie on
    slide area that another scene of the scan covers too (within margin_px). NeuroInfo draws such strips from the neighbouring
    scene, which is registered a few tens of pixels differently, so frame and scene do not agree there."""
    h, w = shape
    u, v = np.meshgrid((np.arange(w) + 0.5) * S, (np.arange(h) + 0.5) * S)
    X = M[0, 0] * u + M[0, 1] * v + M[0, 2] + X0
    Y = M[1, 0] * u + M[1, 1] * v + M[1, 2] + Y0
    covered = np.zeros(shape, bool)
    for j, (bx, by, bw, bh) in enumerate(boxes):
        if j != scene:
            covered |= (X > bx - margin_px) & (X < bx + bw + margin_px) & (Y > by - margin_px) & (Y < by + bh + margin_px)
    return covered


def _busiest_window(small_mean, S, win_px, section, stack, M, margin_px, avoid=None):
    """Canvas window (u0, v0, w, h) of win_px square where the 1/S picture has most edges, lying inside the outline with margin_px
    to spare, or None if there is no outline. `avoid(margin)` gives a mask of pixels to keep out of the window (the strips covered
    by a second scene); the margins are relaxed (the avoided area narrower, then not avoided, the outline margin dropped) when no
    window would fit."""
    if not len(section.saved_points):
        return None
    poly = _outline_in_canvas(section, stack, M) / S
    g = cv2.GaussianBlur(small_mean, (0, 0), 1.2)
    E = np.sqrt(cv2.Sobel(g, cv2.CV_32F, 1, 0) ** 2 + cv2.Sobel(g, cv2.CV_32F, 0, 1) ** 2)
    inside = np.zeros(E.shape, np.uint8)
    cv2.fillPoly(inside, [poly.astype(np.int32)], 1)
    k = max(3, int(round(win_px / S)))
    energy = cv2.boxFilter(E * inside, -1, (k, k), normalize=False, borderType=cv2.BORDER_CONSTANT)
    chosen = None
    avoid_margins = (200, 60, None) if avoid is not None else (None,)   # (px beyond the strip; the origin is only roughly known)
    for am in avoid_margins:
        allowed = inside if am is None else (inside * (1 - avoid(am).astype(np.uint8))).astype(np.uint8)
        for m in (margin_px, 0):
            half = int(np.ceil((win_px / 2 + m) / S))
            ok = cv2.erode(allowed, cv2.getStructuringElement(cv2.MORPH_RECT, (2 * half + 1, 2 * half + 1)))
            if ok.any():
                chosen = np.where(ok > 0, energy, -1)
                break
        if chosen is not None:
            break
    if chosen is None:
        chosen = energy
    if win_px <= DECODE_BLOCK_PX:
        # The reader decodes the frame in blocks of 1024 px, and a window that straddles block borders pays for every block it
        # touches (4 blocks: 1.25 s; 1 block: 0.3 s). So the window is kept inside one block where there is a choice.
        u_ok = ((np.arange(chosen.shape[1]) - k // 2) * S) % DECODE_BLOCK_PX + win_px <= DECODE_BLOCK_PX
        v_ok = ((np.arange(chosen.shape[0]) - k // 2) * S) % DECODE_BLOCK_PX + win_px <= DECODE_BLOCK_PX
        inside_block = np.where(v_ok[:, None] & u_ok[None, :], chosen, -1)
        if (inside_block >= 0).any():
            chosen = inside_block
    ys, xs = np.unravel_index(int(np.argmax(chosen)), chosen.shape)
    u0 = int(round((xs - k // 2) * S))
    v0 = int(round((ys - k // 2) * S))
    return (max(0, min(stack.canvas_w - win_px, u0)), max(0, min(stack.canvas_h - win_px, v0)), win_px, win_px)


def _source_box_in_window(win, M):
    """The largest axis-aligned square, in source pixels, inside the (rotated) canvas window."""
    u0, v0, w, h = win
    centre = (M @ np.array([u0 + w / 2, v0 + h / 2, 1.0]))[:2]
    th = np.arctan2(M[1, 0], M[0, 0])
    half = (w / 2) / (abs(np.cos(th)) + abs(np.sin(th))) - 4
    return (centre[0] - half, centre[1] - half, centre[0] + half, centre[1] + half)


def _window_template(region, win, M, sbox):
    """The frame's window `region` resampled into source pixels (1:1) over sbox."""
    cmin, rmin, cmax, rmax = sbox
    B = np.array([[1, 0, cmin], [0, 1, rmin], [0, 0, 1]], float)
    A = (np.linalg.inv(M) @ B)[:2].copy()
    A[0, 2] -= win[0]
    A[1, 2] -= win[1]
    return cv2.warpAffine(region, A, (int(np.floor(cmax - cmin)), int(np.floor(rmax - rmin))),
                          flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP, borderMode=cv2.BORDER_CONSTANT, borderValue=0)


def _match_window(czi_path, scene, tmpl, sbox, X0e, Y0e, margin=40, stack=None):
    """(X0, Y0, score): the template matched against the full-resolution scan around where X0e, Y0e put it."""
    rx, ry = int(round(X0e + sbox[0])) - margin, int(round(Y0e + sbox[1])) - margin
    th, tw = tmpl.shape
    reg = czi_read_region(czi_path, scene, rx, ry, tw + 2 * margin, th + 2 * margin)
    reg = (pick_channels(reg, stack) if stack is not None else reg).astype(np.float32).mean(2)
    score, (fx, fy) = _best_match(reg, tmpl)
    return rx + fx - sbox[0], ry + fy - sbox[1], score


def _scene_at(czi_path, section, stack, X0, Y0):
    """Index of the scene holding the section's outline if its origin were (X0, Y0)."""
    boxes = czi_scenes(czi_path)
    P = section.saved_points
    X = P[:, 0] / stack.pixel_um + X0
    Y = -P[:, 1] / stack.pixel_um + Y0
    inside = [int(np.sum((X >= x0) & (X < x0 + w) & (Y >= y0) & (Y < y0 + h))) for x0, y0, w, h in boxes]
    return int(np.argmax(inside))


FINE_MARGINS = (160, 400)   # how far (px) around the expected place the full-resolution match looks, tried in turn


def _fine_match(czi_path, scene, tmpl, sbox, X0, Y0, margins=FINE_MARGINS, stack=None):
    """The best of _match_window over growing margins (stopping as soon as one matches well)."""
    best = None
    for m in margins:
        x, y, score = _match_window(czi_path, scene, tmpl, sbox, X0, Y0, m, stack)
        if best is None or score > best[2]:
            best = (x, y, score)
        if score >= GOOD_MATCH:
            break
    return best


REGION_DIRECT_MARGIN_PX = 800    # how far (source px) from the origin a scan region's contour suggests the section is looked for at full
                                 # resolution, with no coarse search first: about 500 um, within which nearly all the sections measured lay
                                 # (the full-resolution tiles are small, so only a few are read; 1200 px read more and matched no better)
REGION_BANDS_PX = (2000,)        # if that finds nothing, a coarse (1/8) search over this wider band around the suggested origin


def czi_locate_fast(stack, czi_path, section, frame, coarse, guesses=(), candidate=None, strong=0.9, hint=None, scenes=None,
                    region_hints=None):
    """Place a section on the scan from `frame` (a _Frame). Returns (candidates, (X0, Y0, score) or None).

    `guesses` are origins (X0, Y0, margin) expected from the sections placed already; each is tried first (a match at the
    expected place needs no search over the scan). Otherwise the 1/8 picture is searched against the scan for the coarse
    candidates (best first; a `candidate` skips that), and the best of them, when clear (score >= strong), is matched at full
    resolution, looking further around it if the first look does not match well (the coarse place can be off by 100 px or
    more). Each full-resolution match uses the busiest window inside the outline, 500 px and then 1600 px. `region_hints` (a list, or a
    function that makes it) is [(scene, X0, Y0), ...], the origins the scan's region contours suggest (see czi_region_plan), the
    likeliest first: each is matched at full resolution within REGION_DIRECT_MARGIN_PX of it (a few tiles are read, not the scene),
    and the first that matches well is used; if none does, a coarse search over a wider band around each is tried, and then the
    search goes on as without them."""
    # (a quicker, coarser decode (1/16) is enough to pick the window for a match at a guessed place; the 1/8 one is for the search)
    S = 16 if guesses else 8
    small = frame.reduced_mean(int(np.log2(S)))
    M = _canvas_to_source(section, stack)
    boxes = czi_scenes(czi_path)
    regions = {}   # the windows already read from the frame

    masks = {}   # the strips covered by a second scene, for each place tried (the same for both window sizes)

    def window_template(size, scene, X0, Y0):
        """The busiest window of `size` that no second scene covers (given where the section is expected to be)."""
        def avoid(m):
            key = (scene, round(X0 / 25), round(Y0 / 25), m)
            if key not in masks:
                masks[key] = _covered_by_other_scenes(small.shape, S, M, X0, Y0, boxes, scene, m)
            return masks[key]
        win = _busiest_window(small, S, size, section, stack, M, WINDOW_MARGIN_PX, avoid=avoid)
        if win is None:
            return None
        sbox = _source_box_in_window(win, M)
        if win not in regions:
            regions[win] = frame.window_mean(win)
        return sbox, _window_template(regions[win], win, M, sbox)

    def attempt(X0, Y0, scene, margins):
        best = None
        for size in (WINDOW_PX, WINDOW_PX_LARGE):
            wt = window_template(size, scene, X0, Y0)
            if wt is None:
                break
            x, y, score = _fine_match(czi_path, scene, wt[1], wt[0], X0, Y0, margins, stack)
            if best is None or score > best[2]:
                best = (x, y, score)
            if score >= GOOD_MATCH or score < 0.5:   # (a larger window cannot rescue a match that is not there at all)
                break
        return best

    for gx, gy, gmargin in guesses:
        scene = _scene_at(czi_path, section, stack, gx, gy)
        best = attempt(gx, gy, scene, (gmargin,))
        if best is not None and best[2] >= GOOD_MATCH:
            return [(best[2], scene, best[0], best[1])], best
    if candidate is None and region_hints:       # (the origins the region contours suggest: matched at full resolution at once)
        region_hints = region_hints() if callable(region_hints) else region_hints
        for scene, hx, hy in region_hints or ():
            best = attempt(hx, hy, scene, (REGION_DIRECT_MARGIN_PX,))
            if best is not None and best[2] >= GOOD_MATCH:
                return [(best[2], scene, best[0], best[1])], best
    found = [candidate] if candidate is not None else []
    if S != 8:   # (no guess matched: the search and the windows after it work from the 1/8 picture)
        S = 8
        small = frame.reduced_mean(3)
        masks.clear()
    if candidate is None and region_hints:
        region_hints = region_hints() if callable(region_hints) else region_hints
        for band in REGION_BANDS_PX:
            for scene, hx, hy in region_hints or ():     # (the likeliest region first; the first that matches well is taken)
                tried = czi_candidates(stack, czi_path, section, small, coarse, hint=(hx, hy, band, band), pre_reduced=8, scenes={scene})
                if tried and tried[0][0] >= strong:
                    found = tried
                    break
            if found:
                break
    if candidate is None and not (found and found[0][0] >= strong):
        if hint is not None:   # (the coarse search only over the band where the origin is expected)
            found = czi_candidates(stack, czi_path, section, small, coarse, hint=hint, pre_reduced=8)
        if not found or found[0][0] < strong:
            near = scenes() if callable(scenes) else scenes      # (the scenes the stage positions put it in; worked out only now it is needed)
            if near:
                found = czi_candidates(stack, czi_path, section, small, coarse, pre_reduced=8, scenes=near)
        if not found or found[0][0] < strong:
            found = czi_candidates(stack, czi_path, section, small, coarse, pre_reduced=8)
    if not found or (candidate is None and found[0][0] < strong):
        return found, None
    _, scene, X0, Y0 = found[0]
    return found, attempt(X0, Y0, scene, FINE_MARGINS)


def calibrate_stack_czi(stack, log=lambda m: None, strong=0.9, accept=0.6, progress=None, on_located=None, workers=None, share=True, scans_at_once=None, before_scan=None):
    """Locate the sections of every .czi source of the stack that have no czi_origin yet, so that they can be rendered.

    NeuroInfo's slide coordinates relate to the scan by an offset (X0, Y0) that it does not record, found here by matching each
    section's frame in the JPX against the scan. X0 is the same for the whole scan; Y0 turns out to differ a little between
    sections, so each section gets its own. Ambiguous matches (a faint section can resemble the wrong scene) are resolved by
    taking the X0 the clear matches agree on. Returns {file name: error text or ""}. progress(done, total, text) is called as
    the sections are located, and on_located(section) as soon as each one has its czi_origin (possibly from another thread).
    With `share` (and 6 or more sections in the scan) only a few sections are located and the scan's other sections are given
    their origin (czi_assumed is set on those); see verify_czi_origins. `workers` is how many sections of one scan are looked at
    at once; by default the processors (all but two) shared out among the scans that are located at the same time, so that a stack
    from one or two scans uses them all and one from many scans keeps two for each, as before. before_scan(path), if given, is
    called as the work on each scan begins (it may wait, for the scan's overview picture to be made, say)."""
    frames = [b for b in read_boxes(stack.jpx_path) if b.kind == b"jp2c"]
    worker_count = [workers or 2]       # (set below, once it is known how many scans are located at once)

    def load_frame(sec):
        yield_to_foreground()
        with open(stack.jpx_path, "rb") as f:
            img = imagecodecs.jpeg2k_decode(read_payload(f, frames[sec.frame]))
        return img[..., None] if img.ndim == 2 else img

    def payload(sec):
        return _Frame(source=(stack.jpx_path, frames[sec.frame]))

    problems = {}

    first_ready = threading.Event()   # set when the first section of the stack has been placed (or its scan has failed)
    first_path = []

    def do_scan(path):
        """One scan; the others wait for the scan of the stack's first section to place that section, so that it is ready (and
        can be shown) as soon as possible, with all the processors to itself."""
        if first_path and path != first_path[0]:
            first_ready.wait(timeout=120)
        try:
            scan(path)
        finally:
            if first_path and path == first_path[0]:
                first_ready.set()

    def scan(path):
        if before_scan is not None:
            try:
                before_scan(path)
            except Exception:
                pass
        name = os.path.basename(path)
        todo = [s for s in stack.sections if s.source_path == path and s.czi_origin is None and len(s.saved_points)]
        if not todo:
            problems[name] = ""
            return
        try:
            # the quick way needs rasterio and scenes with at least 4 pyramid levels (for the 1/8 search)
            fast = rasterio_modules() is not None and min(czi_levels(path, i) for i in range(len(czi_scenes(path)))) >= 4
            coarse = {}
            cands, done = {}, [0]
            sizes = {sec.frame: max(np.ptp(sec.saved_points[:, 0]), np.ptp(sec.saved_points[:, 1])) for sec in todo}
            typical = float(np.median(list(sizes.values())))
            total = [len(todo)]
            lock = threading.Lock()

            active = set()   # the sections being looked at now (two at a time): the lowest is the one named

            def report(text=None):
                if progress:
                    if text is None:
                        if not done[0]:
                            # (the first section takes the longest: the scan is searched for where it lies, and the others then
                            # only have to be checked at the place it showed; so that the wait is not taken for the speed of the rest)
                            text = ("Preparing load: locating sections on slide scan\n"
                                    "(the first section of each scan takes longest, the rest go quickly)...")
                        else:
                            text = (f"Locating section {min(active) + 1} of {len(stack.sections)} on the slide scan..."
                                    if active else "Locating sections on the slide scan...")
                    progress(done[0], total[0], text)

            located_so_far = []   # (outline y in pixels, X0, Y0) of the sections placed so far
            failed = set()        # sections that did not match at their coarse place

            def hint_for(sec):
                """(X0, Y0, band_x, band_y) around which the coarse search looks first, from the sections placed so far."""
                with lock:
                    done_ = list(located_so_far)
                if len(done_) < 3 or not len(sec.saved_points):
                    return None
                ys = np.array([d[0] for d in done_]); xs = np.array([d[1] for d in done_]); y0s = np.array([d[2] for d in done_])
                y = float(sec.saved_points[:, 1].mean()) / stack.pixel_um
                if len(done_) >= 4 and np.ptp(ys) > 3000:
                    slope, icpt = np.polyfit(ys, y0s, 1)
                    resid = float(np.std(y0s - (slope * ys + icpt)))
                    if 4 * resid + 300 <= 1500:
                        return float(np.median(xs)), float(slope * y + icpt), 100, int(max(1100, 4 * resid + 300))
                # Y0 follows neither one value nor the outline's y (as in the scans of NeuroInfo 2026, where it differs between sections by
                # thousands of pixels): the Y0 of the sections nearest in the case file's coordinates is the best guess, with a band
                # wide enough for how far apart those few are
                if not done_ or not len(sec.saved_points) or len(done_[0]) < 5:
                    return None
                near = sorted(done_, key=lambda d: np.hypot(d[3] - float(sec.saved_points[:, 0].mean()), d[4] - float(sec.saved_points[:, 1].mean())))[:3]
                y0n = np.array([d[2] for d in near])
                band = int(max(1500, 1.2 * np.ptp(y0n) + 800))
                if band > 3000:      # (a wide band lets the search match against the empty padding past a scene's edge: not worth it; the
                    return None      # scenes the stage positions name are the better way to narrow it down then)
                return float(np.median(xs)), float(y0n[0]), 100, band

            def scenes_for(sec):
                """The scenes of the scan the stage positions put the section in, or None. The case file's coordinates are the stage's
                with an offset that is (nearly) the same for the whole scan: it is taken from the sections placed so far, by finding where
                each lay in stage um (its scene's own centre, and its pixel offset from it) and comparing with its case-file position.
                The section's expected stage position then says which scenes (with 3 mm to spare) to look in, instead of all of them."""
                with lock:
                    done_ = list(located_so_far)
                if not done_ or not len(sec.saved_points) or len(done_[0]) < 5:
                    return None
                stage, boxes = czi_scene_stage(path), czi_scenes(path)
                if not stage or len(stage) != len(boxes):
                    return None
                pxs = stack.source_pixel_um or stack.pixel_um
                offs = []
                for _y, X0, Y0, cx, cy in done_:
                    px_x, px_y = cx / stack.pixel_um + X0, -cy / stack.pixel_um + Y0
                    j = next((i for i, (bx, by, bw, bh) in enumerate(boxes) if bx <= px_x < bx + bw and by <= px_y < by + bh), None)
                    if j is None:
                        continue
                    bx, by, bw, bh = boxes[j]
                    sx = stage[j][0] + (px_x - (bx + bw / 2)) * pxs
                    sy = stage[j][1] + (px_y - (by + bh / 2)) * pxs
                    offs.append((cx - sx, cy - sy))
                if not offs:
                    return None
                ox, oy = np.median(np.array(offs), axis=0)
                x, y = float(sec.saved_points[:, 0].mean()) - ox, float(sec.saved_points[:, 1].mean()) - oy
                near = {i for i, (scx, scy, sw, sh) in enumerate(stage) if abs(x - scx) <= sw / 2 + 3000 and abs(y - scy) <= sh / 2 + 3000}
                return near if near and len(near) < len(boxes) else None

            plan, plan_lock = [None], threading.Lock()      # (the regions' plan for the scan's sections: made when first needed)

            def regions_for(sec):
                """Where the section's origin would be if it lay at the centre of each region the scan's operator traced (see
                czi_region_hints); [] if the scan does not say (then the search goes on without)."""
                try:
                    with plan_lock:
                        if plan[0] is None:
                            plan[0] = czi_region_plan(stack, path, todo)
                    return plan[0].get(sec.index, [])
                except Exception:
                    return []

            def guesses_for(sec):
                """Origins (X0, Y0, margin) to try for the section first, from those placed already in this scan. X0 is the same
                for all of them. Y0 is the same too in some scans, and in others follows the outline's y in the case file; which
                it is, is seen from the sections placed so far (at least 3, or 4 spread out along y, are needed)."""
                with lock:
                    done_ = list(located_so_far)
                if not done_ or not len(sec.saved_points):
                    return []
                ys = np.array([d[0] for d in done_]); xs = np.array([d[1] for d in done_]); y0s = np.array([d[2] for d in done_])
                x0 = float(np.median(xs))
                if len(done_) < 3:
                    # (the origin of the section placed first, or of the two placed first when they agree: the sections of most
                    # scans share one, and a match at that place needs no search over the scan; if it does not match, the
                    # search follows as usual)
                    return [(x0, float(np.median(y0s)), 40)] if np.std(y0s) < 6 else []
                y = float(sec.saved_points[:, 1].mean()) / stack.pixel_um
                out = []
                if np.std(y0s) < 6:   # the same Y0 for all of them
                    out.append((x0, float(np.median(y0s)), 40))
                if len(done_) >= 4 and np.ptp(ys) > 3000:
                    slope, icpt = np.polyfit(ys, y0s, 1)
                    resid = float(np.std(y0s - (slope * ys + icpt)))
                    if 4 * resid <= 200:   # (with more scatter than that, a search over the scan is the quicker way)
                        out.append((x0, float(slope * y + icpt), int(max(4 * resid, 40))))
                return out

            def look(sec):
                """A quick look at the section; if it is clearly at one place, position it precisely right away (the frame
                is in memory now, and decoding it again would cost as much as everything else). Once some sections are placed,
                the others are looked for only near where they are expected."""
                active.add(sec.index)
                report()
                if fast:
                    found, placed = czi_locate_fast(stack, path, sec, payload(sec), coarse, guesses_for(sec), strong=strong,
                                                    hint=hint_for(sec), scenes=lambda: scenes_for(sec), region_hints=lambda: regions_for(sec))
                else:
                    frame = load_frame(sec)
                    found = czi_candidates(stack, path, sec, frame, coarse)
                    placed = None
                    if found and found[0][0] >= strong:
                        _, scene, X0, Y0 = found[0]
                        placed = czi_refine(stack, path, sec, frame, scene, X0, Y0)
                if fast and found and found[0][0] >= strong and (placed is None or placed[2] < accept):
                    failed.add(sec.frame)   # (not found at its coarse place: no point trying the same place again later)
                if placed is not None:
                    X0, Y0, score = placed
                    if score >= accept:
                        sec.czi_origin = (X0, Y0)
                        with lock:
                            located_so_far.append((float(sec.saved_points[:, 1].mean()) / stack.pixel_um, X0, Y0,
                                                   float(sec.saved_points[:, 0].mean()), float(sec.saved_points[:, 1].mean())))
                        if on_located:
                            on_located(sec)
                active.discard(sec.index)
                report()
                return sec, found

            # All the sections of a scan share one origin (it is the scan's: the spread between the sections of a scan is at the
            # level of the matching's own noise). So a few of the largest sections are located properly, and the origin they
            # agree on is given to the others, which then need neither decoding nor searching. (Checking each of those against
            # its own frame is verify_czi_origins's job, which can run afterwards in the background.)
            # The first section of the list alone, so that it is ready (and can be shown) as soon as possible.
            sec, found = look(todo[0])
            cands[sec.frame] = found
            done[0] += 1
            if first_path and path == first_path[0]:
                first_ready.set()
            rest = todo[1:]
            with ThreadPoolExecutor(max_workers=worker_count[0], initializer=lower_thread_priority) as pool:
                if fast and share and len(todo) >= 6:
                    # The sections of a scan often share one origin (the spread between them is at the level of the matching's
                    # own noise). So a few of the largest sections are located properly, and if the origin they agree on is
                    # that of the first section too, it is given to the others, which then need neither decoding nor
                    # searching. (Checking each of those against its own frame is verify_czi_origins's job, and can run
                    # afterwards in the background.) When they do not agree, the others are located one by one as usual.
                    order = sorted(rest, key=lambda s: -sizes[s.frame])

                    def try_share(need):
                        """Give the origin that `need` located sections agree on to the others, if they do."""
                        got = np.array([s.czi_origin for s in todo if s.czi_origin is not None], float)
                        left = [s for s in rest if s.czi_origin is None]
                        if len(got) < need or not left:
                            return left, False
                        med = np.median(got, axis=0)
                        agree = got[np.hypot(got[:, 0] - med[0], got[:, 1] - med[1]) <= 3.0]
                        if len(agree) < need:
                            return left, False
                        shared = tuple(float(v) for v in np.median(agree, axis=0))
                        for s in left:
                            s.czi_origin, s.czi_assumed = shared, True
                            done[0] += 1
                            if on_located:
                                on_located(s)
                        log(f"{name}: {len(agree)} sections located, their origin {shared[0]:.1f}, {shared[1]:.1f} given to {len(left)} more")
                        return [], True

                    # One more section is located first, at the first one's origin if it is there (no search over the scan needed);
                    # if the two agree, that is enough. Otherwise two more are located, and three must agree.
                    for sec, found in pool.map(look, order[:1]):
                        cands[sec.frame] = found
                        with lock:
                            done[0] += 1
                    rest, shared_ok = try_share(2)
                    if not shared_ok and rest:
                        more = [s for s in order[1:] if s.czi_origin is None][:2]
                        for sec, found in pool.map(look, more):
                            cands[sec.frame] = found
                            with lock:
                                done[0] += 1
                        rest, shared_ok = try_share(3)
                    rest = [s for s in rest if s.czi_origin is None]
                for sec, found in pool.map(look, rest):
                    cands[sec.frame] = found
                    with lock:
                        done[0] += 1
            clear = [c[0][2] for c in cands.values() if c and c[0][0] >= strong]
            x_known = float(np.median(clear)) if clear else None
            missed, small = [], []
            later = [sec for sec in todo if sec.czi_origin is None]
            total[0] = len(todo) + len(later)
            for n, sec in enumerate(later, 1):
                c = [k for k in cands[sec.frame] if x_known is None or abs(k[2] - x_known) < 60]
                g = guesses_for(sec) if fast else []
                if sec.frame in failed and not g:
                    c = []
                if not c and not g:
                    (small if sizes[sec.frame] < 0.35 * typical else missed).append(str(sec.index + 1))
                    continue
                report(f"Positioning section {sec.index + 1} of {len(stack.sections)}...")
                if fast:
                    _, placed = czi_locate_fast(stack, path, sec, payload(sec), coarse, g, candidate=c[0] if c else None, strong=strong)
                    X0, Y0, score = placed if placed is not None else (0.0, 0.0, 0.0)
                else:
                    X0, Y0, score = czi_refine(stack, path, sec, load_frame(sec), c[0][1], c[0][2], c[0][3])
                done[0] += 1
                if score >= accept:
                    sec.czi_origin = (X0, Y0)
                    if on_located:
                        on_located(sec)
                else:
                    (small if sizes[sec.frame] < 0.35 * typical else missed).append(str(sec.index + 1))
            notes = []
            if missed:
                notes.append(f"section{'s' if len(missed) > 1 else ''} {', '.join(missed[:8])}{', ...' if len(missed) > 8 else ''} "
                             "couldn't be located on the scan")
            if small:   # (tiny pieces of tissue are often stray fragments, which are not worth the trouble)
                notes.append(f"section{'s' if len(small) > 1 else ''} {', '.join(small[:8])} "
                             f"{'are' if len(small) > 1 else 'is'} very small (a stray fragment?) and couldn't be located on the scan")
            problems[name] = "; ".join(notes)
        except Exception as e:
            problems[name] = f"the scan couldn't be read ({type(e).__name__}: {e})"

    paths = list(dict.fromkeys(s.source_path for s in stack.sections if s.source_path.lower().endswith(".czi")))   # (in stack order)
    todo_paths = [p for p in paths if any(s.source_path == p and s.czi_origin is None for s in stack.sections)]
    first_path[:] = todo_paths[:1]
    if scans_at_once is None:   # (a scan's own steps follow one another, so more scans at once is what keeps the processors busy: 45 s
        scans_at_once = max(4, min(12, int((os.cpu_count() or 8) * 0.6)))   # for 24 scans with 12, 59 s with 6, 50 s with 24 on 20 processors)
    if workers is None:
        busy = max(1, min(scans_at_once, len(todo_paths)))
        worker_count[0] = max(2, min(8, max(2, (os.cpu_count() or 8) - 2) // busy))
    with ThreadPoolExecutor(max_workers=scans_at_once) as scan_pool:   # (several scans at once)
        list(scan_pool.map(do_scan, paths))
    return problems


def verify_czi_origins(stack, log=lambda m: None, progress=None, tolerance=3.0, workers=4, stop=None):
    """Check each section whose origin was given (czi_assumed) against its own frame, and settle it:
      - the section's own origin is within `tolerance` px of the assumed one: confirmed (the assumed one is kept);
      - it differs by more, and the match is good: the section's own origin replaces it (reported as corrected);
      - no good match can be had: the assumed origin stays, and the section is reported as unverified.
    Returns {"checked": n, "corrected": [(section number, dx, dy)], "unverified": [section numbers]}; progress(done, total, text)
    is called along the way, and `stop` (a threading.Event) ends it early."""
    todo = [s for s in stack.sections if s.czi_assumed and s.czi_origin is not None]
    by_scan = {}
    for s in todo:
        by_scan.setdefault(s.source_path, []).append(s)
    todo = [s for group in itertools.zip_longest(*by_scan.values()) for s in group if s is not None]   # (one from each scan in turn)
    summary = {"checked": 0, "corrected": [], "unverified": []}
    if not todo or rasterio_modules() is None:
        return summary
    frames = [b for b in read_boxes(stack.jpx_path) if b.kind == b"jp2c"]
    lock = threading.Lock()
    done = [0]

    def check(sec):
        if stop is not None and stop.is_set():
            return
        frame = _Frame(source=(stack.jpx_path, frames[sec.frame]))
        X0, Y0 = sec.czi_origin
        _, best = czi_locate_fast(stack, sec.source_path, sec, frame, {}, guesses=[(X0, Y0, 40)])
        with lock:
            done[0] += 1
            summary["checked"] += 1
            if best is None or best[2] < GOOD_MATCH:
                summary["unverified"].append(sec.frame + 1)
            elif np.hypot(best[0] - X0, best[1] - Y0) > tolerance:
                summary["corrected"].append((sec.frame + 1, round(best[0] - X0, 1), round(best[1] - Y0, 1)))
                sec.czi_origin = (float(best[0]), float(best[1]))
            sec.czi_assumed = False
            if progress:
                progress(done[0], len(todo), f"Checking section positions against their frames ({done[0]} of {len(todo)})...")

    with ThreadPoolExecutor(max_workers=workers, initializer=lower_thread_priority) as pool:
        list(pool.map(check, todo))
    return summary


def read_jp2_image(path):
    """A JPEG 2000 section image as an array (H x W x C or H x W). imagecodecs.imread decodes on one thread (9 s for a 11211 x 14856
    x 3 image); with every processor it takes 2 s."""
    with open(path, "rb") as f:
        return imagecodecs.jpeg2k_decode(f.read(), numthreads=os.cpu_count() or 1)


def reduce_image(img, n):
    """An image (H x W x C or H x W) with every n x n pixels averaged into one (an incomplete row or column at the end is left out)."""
    if n <= 1:
        return img
    a = img[:, :, None] if img.ndim == 2 else img
    h, w = a.shape[0] // n, a.shape[1] // n
    out = np.empty((h, w, a.shape[2]), a.dtype)
    for c in range(a.shape[2]):
        out[..., c] = cv2.resize(np.ascontiguousarray(a[:h * n, :w * n, c]), (w, h), interpolation=cv2.INTER_AREA)
    return out


def read_section_image(path):
    """A single-section image file (.jp2 / .j2k / .j2c, .jpg / .jpeg, .png, or .tif / .tiff) as an array (H x W x C or H x W): RGB or one gray channel (a
    PNG's alpha channel is dropped, and a palette PNG made RGB), or a .jp2's or TIFF's channels."""
    low = path.lower()
    if low.endswith(TIFF_EXTENSIONS):
        import tiff_images
        return tiff_images.read_image(path)
    if low.endswith((".jpg", ".jpeg")):
        with open(path, "rb") as f:
            return imagecodecs.jpeg8_decode(f.read())          # (RGB, or one gray channel)
    if low.endswith(".png"):
        from PIL import Image
        with Image.open(path) as im:
            if im.mode in ("L", "I;16", "I;16B", "I;16L"):
                return np.asarray(im)
            return np.asarray(im.convert("L" if im.mode == "LA" else "RGB"))
    return read_jp2_image(path)


def is_brightfield_picture(img):
    """Whether a picture (H x W x C or H x W) looks like brightfield (dark tissue on a light background, e.g. a thionin
    JPEG): the median of a thin band round its edge, averaged over the channels, is in the upper half of the range
    (12-bit's, for a 16-bit picture with nothing above it: cameras write those)."""
    a = img[:, :, None] if img.ndim == 2 else img
    h, w = a.shape[:2]
    b = max(1, min(h, w) // 50)
    edge = np.concatenate([p.reshape(-1, a.shape[2]).mean(1) for p in (a[:b], a[-b:], a[:, :b], a[:, -b:])])
    if img.dtype == np.uint16:
        top = 4095.0 if img.max() <= 4095 else 65535.0
    else:
        top = float(np.iinfo(img.dtype).max) if np.issubdtype(img.dtype, np.integer) else float(a.max() or 1.0)
    return float(np.median(edge)) > 0.5 * top


def render_section(section, stack, source=None, interpolation=cv2.INTER_LINEAR, use_edit=True, timings=None):
    """Full-resolution section image on the stack canvas (H x W x C); `source`, if given, is it at the
    stack's resolution (Stack.source_reduction). `timings`, a dict, is given the seconds spent reading the source
    ("read") and in placing it on the canvas ("warp") and blanking what is outside the outline ("mask")."""
    t_start = time.time()
    offset = (0.0, 0.0)
    low_tiff = section.source_path.lower().endswith(TIFF_EXTENSIONS)
    picked = False           # (the source holds the stack's channels only already)
    if low_tiff:
        import tiff_images
    if source is None:
        if not section.source_path:
            raise FileNotFoundError(f"source image for {section.name} not found")
        if section.source_path.lower().endswith(".czi"):
            scene = czi_scene_of(section, stack)
            source = czi_read(section.source_path, scene, 0)
            offset = section_source_offset(section, stack)
        elif section.source_path.lower().endswith(LEICA_EXTENSIONS):
            import leica_images
            source = leica_images.read_image(section.source_path, stack.source_channels)      # (only the stack's channels are read)
            picked = True
        else:
            source = read_section_image(section.source_path) if stack.source_reduction <= 1 or not low_tiff else \
                tiff_images.read_image(section.source_path, stack.source_reduction)      # (reduced as it is read: less memory)
        if stack.source_reduction > 1 and not low_tiff:      # (never a .czi: half_resolution refuses those)
            source = reduce_image(source, stack.source_reduction)
    if source.ndim == 2:
        source = source[..., None]
    expected = stack.source_channel_count or stack.channels
    if low_tiff and source.shape[2] != expected:
        raise ValueError(f"{section.name} now has {source.shape[2]} channel(s), but the stack was made with {expected}: has one of its channels' "
                         "TIFF files (--C00.tif, --C01.tif, ...) been added, moved or renamed?")
    src = section.source_path.lower()
    masked = src.endswith(".czi")
    if src.endswith(LEICA_EXTENSIONS):          # (a brightfield Leica scan: its white background and the stitching's corners go)
        import leica_images
        masked = leica_images.is_brightfield(leica_images.image(section.source_path))
    elif src.endswith(IMAGE_EXTENSIONS):        # (a brightfield JPEG or PNG likewise: its light background would frame the section)
        masked = is_brightfield_picture(source)
    elif src.endswith(TIFF_EXTENSIONS):         # (and a brightfield TIFF; not one of several fluorescence channels)
        masked = tiff_images.may_be_brightfield(section.source_path) and is_brightfield_picture(source)
    if not picked:
        source = pick_channels(source, stack)   # (told from all its channels, above, whether it is brightfield)
    t_read = time.time()
    R, t = section.effective() if use_edit else (section.R, section.t)
    M = canvas_to_source_matrix(R, t, stack.pixel_um)
    M[:, 2] += offset
    out = np.zeros((stack.canvas_h, stack.canvas_w, source.shape[2]), source.dtype)
    for c in range(source.shape[2]):
        out[..., c] = cv2.warpAffine(source[..., c], M, (stack.canvas_w, stack.canvas_h),
                                     flags=interpolation | cv2.WARP_INVERSE_MAP,
                                     borderMode=cv2.BORDER_CONSTANT, borderValue=0)
    t_warp = time.time()
    if masked and len(section.case_points) >= 3:
        # A slide scan holds more than one section (and debris); NeuroInfo's frames keep only what is inside the section's
        # outline, so everything outside the (possibly edited) outline is blanked here too. (So is a brightfield scan's white
        # background, which would otherwise frame each section in a white rectangle on the black canvas.)
        P = section.stack_points if use_edit else (R @ section.case_points.T).T + t
        mask = np.zeros(out.shape[:2], np.uint8)
        cv2.fillPoly(mask, [np.column_stack([P[:, 0] / stack.pixel_um, -P[:, 1] / stack.pixel_um]).round().astype(np.int32)], 1)
        for c in range(out.shape[2]):      # (a mask, not out[mask == 0] = 0, which is slow on a canvas this big)
            out[..., c] = cv2.bitwise_and(out[..., c], out[..., c], mask=mask)
    if use_edit and any(p.placed for p in section.pieces):
        place_pieces(out, source, section, stack.pixel_um, offset, interpolation)
    if timings is not None:
        timings.update(read=t_read - t_start, warp=t_warp - t_read, mask=time.time() - t_warp)
    return out


def _um_to_px(P, pixel_um):
    return np.column_stack([P[:, 0] / pixel_um, -P[:, 1] / pixel_um])


def place_pieces(out, source, section, pixel_um, offset=(0.0, 0.0), interpolation=cv2.INTER_LINEAR, base=None, view=None,
                 src_to_image=None, out_to_canvas=None, alpha=None):
    """The section's pieces on `out` (the section already drawn there with its placement, `base` or its own): each moved or
    hidden piece is blanked where the section has it, and each moved one drawn again from `source` where it goes (over
    whatever is there; later pieces over earlier ones). Where `out` is: the canvas (default); a view of it, `view` =
    (scale, ox, oy) with out px = o + canvas px * scale; or any, out_to_canvas = 3x3 (out px -> canvas px). src_to_image: 3x3,
    source px -> `source`'s own px when it is a smaller copy (a preview), else None. alpha: a mask (out's size, uint8) to
    follow: 0 where pieces went from, 1 where they are now. Only the box each piece covers is warped."""
    if out_to_canvas is None:
        s, ox, oy = view if view is not None else (1.0, 0.0, 0.0)
        out_to_canvas = np.array([[1 / s, 0, -ox / s], [0, 1 / s, -oy / s], [0, 0, 1.0]])
    canvas_to_out = np.linalg.inv(out_to_canvas)
    to_out = lambda P: _um_to_px(P, pixel_um) @ canvas_to_out[:2, :2].T + canvas_to_out[:2, 2]
    h, w = out.shape[:2]
    moved = [p for p in section.pieces if p.placed and len(p.points) >= 3]
    if not moved:
        return out
    Rb, tb = section.effective() if base is None else base
    gone = np.zeros((h, w), np.uint8)                 # (where the moved pieces were)
    for p in moved:
        cv2.fillPoly(gone, [np.round(to_out((Rb @ p.points.T).T + tb) * 16).astype(np.int32)], 1, shift=4)
    keep = cv2.bitwise_not(gone * 255)
    if out.ndim == 2:                                 # (a mask, not np.where: no copy of a full-size canvas)
        out[:] = cv2.bitwise_and(out, out, mask=keep)
    else:
        for c in range(out.shape[2]):
            plane = np.ascontiguousarray(out[..., c])
            out[..., c] = cv2.bitwise_and(plane, plane, mask=keep)
    if alpha is not None:
        alpha[gone > 0] = 0
    src = source if source.ndim == 3 else source[..., None]
    for p in moved:
        if p.hidden:
            continue
        Q = to_out(section.piece_points(p, base))
        x0, y0 = np.floor(Q.min(0)).astype(int) - 1
        x1, y1 = np.ceil(Q.max(0)).astype(int) + 2
        x0, y0, x1, y1 = max(x0, 0), max(y0, 0), min(x1, w), min(y1, h)
        if x1 <= x0 or y1 <= y0:
            continue
        R, t = section.piece_effective(p, base)
        M = np.vstack([canvas_to_source_matrix(R, t, pixel_um), [0, 0, 1]])     # canvas px -> source px
        M[:2, 2] += offset
        if src_to_image is not None:
            M = src_to_image @ M
        box = np.array([[1, 0, x0], [0, 1, y0], [0, 0, 1.0]])                    # the box's px -> out px
        A = (M @ out_to_canvas @ box)[:2]
        mask = np.zeros((y1 - y0, x1 - x0), np.uint8)
        cv2.fillPoly(mask, [np.round((Q - [x0, y0]) * 16).astype(np.int32)], 1, shift=4)
        sel = mask.astype(bool)
        if alpha is not None:
            alpha[y0:y1, x0:x1][sel] = 1
        for c in range(src.shape[2]):
            patch = cv2.warpAffine(src[..., c], A, (x1 - x0, y1 - y0), flags=interpolation | cv2.WARP_INVERSE_MAP,
                                   borderMode=cv2.BORDER_CONSTANT, borderValue=0)
            if out.ndim == 2:
                out[y0:y1, x0:x1][sel] = patch[sel]
            else:
                out[y0:y1, x0:x1, c][sel] = patch[sel]
    return out


def _filled(P, shape, k=1.0):
    m = np.zeros(shape, np.uint8)
    cv2.fillPoly(m, [np.round(np.asarray(P) * k * 16).astype(np.int32)], 1, shift=4)
    return m


def outline_minus(P, gone, cells=1500, holes=False):
    """The outline P without what the outlines `gone` cover: P itself (the same array) if they are off it, else drawn on a grid `cells`
    across; of parts left apart, those over 1 % of what is left, as one outline (union_outline). Empty (0, 2) if nothing is left.
    holes: what is taken out of the middle stays out, by a line of no width to it (else the outline goes round it as before)."""
    P = np.asarray(P, float).reshape(-1, 2)
    lo, span = P.min(0), max(float(np.ptp(P, axis=0).max()), 1e-9)
    k = (cells - 1) / span
    shape = (int(np.ceil(np.ptp(P[:, 1]) * k)) + 3, int(np.ceil(np.ptp(P[:, 0]) * k)) + 3)
    whole, m = _filled((P - lo) * k + 1, shape), np.zeros(shape, np.uint8)
    for Q in gone:
        m |= _filled((np.asarray(Q, float) - lo) * k + 1, shape)
    three = np.ones((3, 3), np.uint8)
    if not cv2.erode(whole & m, three).any():                       # (only touching)
        return P
    left = cv2.morphologyEx(whole & (1 - m), cv2.MORPH_OPEN, three)     # (no slivers along an edge they share)
    if holes:
        import outline_split
        found, tree = cv2.findContours(left, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_NONE)
        areas = [cv2.contourArea(c) for c in found]
        poly = lambda c: (cv2.approxPolyDP(c, 0.8, True).reshape(-1, 2).astype(float) - 1) / k + lo
        most, parts = sum(a for a, t in zip(areas, tree[0]) if t[3] < 0) if found else 0, []
        for n, t in enumerate(tree[0] if found else ()):
            if t[3] < 0 and areas[n] > 0.01 * most and len(poly(found[n])) >= 3:
                inner = [poly(found[m]) for m, u in enumerate(tree[0]) if u[3] == n and areas[m] > 25]
                parts.append(outline_split.with_holes(poly(found[n]), [q for q in inner if len(q) >= 3]))
        return outline_split.join(parts) if parts else np.zeros((0, 2))
    found, _ = cv2.findContours(left, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
    areas = [cv2.contourArea(c) for c in found]
    parts = [cv2.approxPolyDP(c, 0.8, True).reshape(-1, 2).astype(float) for c, a in zip(found, areas) if a > 0.01 * sum(areas)]
    parts = [(c - 1) / k + lo for c in parts if len(c) >= 3]
    return union_outline(parts, cells) if parts else np.zeros((0, 2))


def outline_overlap(P, Q, cells=1500):
    """The part of the outline Q inside the outline P (the largest, if in several): Q itself if it is all in P (to the grid's step);
    empty (0, 2) if none is."""
    P, Q = (np.asarray(q, float).reshape(-1, 2) for q in (P, Q))
    none = np.zeros((0, 2))
    if len(P) < 3 or len(Q) < 3:
        return none
    lo, span = Q.min(0), max(float(np.ptp(Q, axis=0).max()), 1e-9)
    k = (cells - 1) / span
    shape = (int(np.ceil(np.ptp(Q[:, 1]) * k)) + 3, int(np.ceil(np.ptp(Q[:, 0]) * k)) + 3)
    q = _filled((Q - lo) * k + 1, shape)
    both = q & _filled((P - lo) * k + 1, shape)
    if not both.any():
        return none
    if not cv2.erode(q & (1 - both), np.ones((3, 3), np.uint8), iterations=2).any():
        return Q
    found, _ = cv2.findContours(both, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
    c = cv2.approxPolyDP(max(found, key=cv2.contourArea), 0.8, True).reshape(-1, 2).astype(float)
    return (c - 1) / k + lo if len(c) >= 3 else none


def union_outline(polys, cells=1500):
    """One outline (n, 2) around what the polygons (each (n, 2), the same units) cover together, for places that take one
    outline per section (Step 6's page, NeuroInfo): their union, drawn on a grid `cells` across; parts apart are joined by
    closing the gaps (up to 3% of the extent), else the convex hull of all."""
    polys = [np.asarray(P, float).reshape(-1, 2) for P in polys if len(P) >= 3]
    if not polys:
        return np.zeros((0, 2))
    if len(polys) == 1:
        return polys[0]
    allp = np.vstack(polys)
    lo, span = allp.min(0), max(float(np.ptp(allp, axis=0).max()), 1e-9)
    k = (cells - 1) / span
    shape = (int(np.ceil(np.ptp(allp[:, 1]) * k)) + 3, int(np.ceil(np.ptp(allp[:, 0]) * k)) + 3)
    m = np.zeros(shape, np.uint8)
    for P in polys:
        m |= _filled((P - lo) * k + 1, shape)
    r = 1
    while True:
        n, _lab = cv2.connectedComponents(m, connectivity=8)
        if n <= 2 or r > 0.03 * cells:
            break
        r *= 2
        m = cv2.morphologyEx(m, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * r + 1, 2 * r + 1)))
    found, _ = cv2.findContours(m, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    if len(found) != 1:
        return cv2.convexHull(allp.astype(np.float32)).reshape(-1, 2).astype(float)
    C = found[0].reshape(-1, 2).astype(float)
    return (C - 1) / k + lo


def patch_xmp_pixel_size(payload, pixel_um):
    """The MBF XMP (a uuid box payload, UUID first) with its images' PixelWidth/PixelHeight set to `pixel_um`."""
    text = payload[16:].decode("utf-8", "replace")
    value = f"{pixel_um:.6f}"
    text = re.sub(r'(\sxmp:PixelWidth=")[^"]*(")', lambda m: m.group(1) + value + m.group(2), text)
    text = re.sub(r'(\sxmp:PixelHeight=")[^"]*(")', lambda m: m.group(1) + value + m.group(2), text)
    return payload[:16] + text.encode("utf-8")


def patch_xmp_spacing(payload, spacing_um):
    """The MBF XMP with its images' SizeZ (the distance between adjacent sections) set to `spacing_um`."""
    text = payload[16:].decode("utf-8", "replace")
    value = f"{spacing_um:.6f}"
    text = re.sub(r'(\sxmp:SizeZ=")[^"]*(")', lambda m: m.group(1) + value + m.group(2), text)
    return payload[:16] + text.encode("utf-8")


def patch_xmp_frames(payload, n_frames):
    """The MBF XMP with an <rdf:li> for each of `n_frames` images: when it has fewer (frames were added), the last is repeated with its
    xmp:Image number counted up."""
    text = payload[16:].decode("utf-8", "replace")
    items = list(re.finditer(r'<rdf:li> <rdf:Description xmp:Image="\d+".*?</rdf:li>', text, re.S))
    if not items or len(items) >= n_frames:
        return payload
    last = items[-1]
    more = "".join(" " + re.sub(r'xmp:Image="\d+"', f'xmp:Image="{k}"', last.group(0), count=1) for k in range(len(items), n_frames))
    return payload[:16] + (text[:last.end()] + more + text[last.end():]).encode("utf-8")


def other_boxes(jpx_path):
    """The payloads of a JPX's uuid boxes that are neither NeuroInfo's XMP nor this tool's alignment."""
    with open(jpx_path, "rb") as f:
        found = [read_payload(f, b) for b in read_boxes(jpx_path) if b.kind == b"uuid"]
    return [d for d in found if d[:16] not in (XMP_UUID, ALIGNER_UUID)]


def write_jpx_like(template_path, codestreams, out_path, extra_payloads=(), pixel_um=None, z_spacing_um=None):
    """Copy template_path's boxes verbatim, replacing its jp2c codestreams in
    order with `codestreams` (bytes, or callables returning bytes), dropping
    any old aligner box and appending `extra_payloads` as uuid boxes. With fewer
    codestreams than the template has frames, the template's last frames (each
    with its own jpch/jplh header boxes) are left out; with more, frames are added
    at the end (header boxes like the last frame's, and the XMP gets an entry for each)."""
    boxes = read_boxes(template_path)
    frames = [b for b in boxes if b.kind == b"jp2c"]
    if not codestreams or not frames:
        raise ValueError(f"template has {len(frames)} frames, got {len(codestreams)} codestreams")
    tmp = out_path + ".partial"
    i = 0
    try:
        with open(template_path, "rb") as src, open(tmp, "wb") as dst:
            for b in boxes:
                if i >= len(codestreams) and b.kind in (b"jp2c", b"jpch", b"jplh"):
                    continue   # (the frames that were left out, and their header boxes)
                if b.kind == b"jp2c":
                    cs = codestreams[i]
                    write_box(dst, b"jp2c", cs() if callable(cs) else cs)
                    i += 1
                    continue
                if b.kind == b"uuid" and read_payload(src, b, 16) == ALIGNER_UUID:
                    continue
                if (pixel_um is not None or z_spacing_um or len(codestreams) > len(frames)) and b.kind == b"uuid" \
                        and read_payload(src, b, 16) == XMP_UUID:
                    xmp = read_payload(src, b)
                    xmp = patch_xmp_frames(xmp, len(codestreams))                  # (an entry for each frame, also the added ones)
                    if pixel_um is not None:
                        xmp = patch_xmp_pixel_size(xmp, pixel_um)              # corrected pixel size
                    if z_spacing_um:
                        xmp = patch_xmp_spacing(xmp, z_spacing_um)             # the distance between sections
                    dst.write(box_bytes(b"uuid", xmp))
                    continue
                src.seek(b.offset)
                dst.write(src.read(b.length))
            heads = [b for b in boxes if b.kind in (b"jpch", b"jplh")][-2:]       # (the last frame's header boxes: copied for added frames)
            for cs in codestreams[i:]:
                for hb in heads:
                    src.seek(hb.offset)
                    dst.write(src.read(hb.length))
                write_box(dst, b"jp2c", cs() if callable(cs) else cs)
            for payload in extra_payloads:
                dst.write(box_bytes(b"uuid", payload))
        os.replace(tmp, out_path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


COPY_READERS = 8                # frames of the opened JPX read at the same time when they are copied unchanged: one read of a file on a network
                                # share runs at about 4 MB/s here, and many at once at 20 to 30 MB/s in all
COPY_AHEAD_BYTES = 1.5e9        # (at most this much of them is read ahead of the part of the file being written)


def _online_only(path):
    """True for a OneDrive file that isn't on this computer (FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS): reading it downloads it.
    Only the file's attributes are looked at (nothing is downloaded)."""
    try:
        return bool(os.stat(path).st_file_attributes & 0x400000)
    except (OSError, AttributeError):
        return False


def section_source_files(section, channels=()):
    """The files a section's full-resolution render reads (channels: of those channels only, for a Leica image; (): all): a Leica image's channel TIFFs, a TIFF's (one per channel, or itself), else its source file."""
    p = section.source_path or ""
    if not p:
        return []
    if p.lower().endswith(LEICA_EXTENSIONS):
        try:
            import leica_images
            e = leica_images.image(p)                                                            # (read_image reads plane 0)
            if channels:
                return sorted({f for c in channels for f in e.plane_files(0, c)})
            return sorted({f for (z, c), f in e.files.items() if z == 0})
        except Exception:
            return []
    if p.lower().endswith(TIFF_EXTENSIONS):
        import tiff_images
        return tiff_images.channel_files(p)
    return [p]


class SourcePrefetcher:
    """An export's source images fetched ahead (OneDrive): while sections are rendered, the files of the next `ahead` not yet
    started are read through in the background (`threads` at once), so that OneDrive downloads them while the sections before
    are being encoded, and the render then finds them on this computer (and in Windows' file cache). Only files that are
    online-only when their turn comes are read; nothing is pinned or changed. started() is called as each section's render
    begins (they begin in order); close() stops it (a read under way stops at its next chunk)."""
    CHUNK = 16 << 20

    def __init__(self, sections, ahead, threads=2, log=None, describe=None, channels=()):
        self.channels = channels
        self.sections, self.ahead, self.log, self.describe = list(sections), max(1, ahead), log, describe
        self.cond = threading.Condition()
        self.n_started, self.closed = 0, False
        self.seen = set()
        self.pool = ThreadPoolExecutor(max_workers=max(1, threads), thread_name_prefix="source-prefetch")
        threading.Thread(target=self._run, daemon=True, name="source-prefetch").start()

    def started(self):
        with self.cond:
            self.n_started += 1
            self.cond.notify_all()

    def close(self):
        with self.cond:
            self.closed = True
            self.cond.notify_all()
        self.pool.shutdown(wait=False, cancel_futures=True)

    def _run(self):
        nxt = 0
        while True:
            with self.cond:
                while not self.closed and nxt >= min(len(self.sections), self.n_started + self.ahead):
                    if nxt >= len(self.sections):
                        return
                    self.cond.wait()
                if self.closed:
                    return
                nxt = max(nxt, self.n_started)          # (one already started is read by its render: not fetched here)
                if nxt >= len(self.sections):
                    return
                sec = self.sections[nxt]
                nxt += 1
            files = [f for f in section_source_files(sec, self.channels) if os.path.normcase(f) not in self.seen and _online_only(f)]
            self.seen.update(os.path.normcase(f) for f in files)
            if files:
                try:
                    self.pool.submit(self._fetch, sec, files)
                except RuntimeError:                    # (closed meanwhile)
                    return

    def _fetch(self, sec, files):
        t0, size = time.time(), 0
        for f in files:
            try:
                with open(f, "rb", buffering=0) as fh:
                    while not self.closed:
                        n = len(fh.read(self.CHUNK))
                        if not n:
                            break
                        size += n
            except OSError:
                pass                                    # (the render reads it itself, and says why if it can't)
            if self.closed:
                return
        if self.log is not None:
            name = self.describe(sec) if self.describe else sec.name
            self.log(f"  fetched ahead: {name}, {len(files)} file{'s' if len(files) != 1 else ''} from OneDrive "
                     f"({size / 1e9:.1f} GB, {time.time() - t0:.0f} s)")


class FramePrefetcher:
    """Reads the frames that are copied unchanged out of the opened JPX, several at a time and ahead of the writing, so that the writing
    does not wait for one read after another. The frames are `taken` in the order given; at most about COPY_AHEAD_BYTES of them are held
    in memory (more than one only if they are smaller than that)."""

    def __init__(self, path, boxes, readers=COPY_READERS, ahead_bytes=COPY_AHEAD_BYTES):
        self.path = path
        self.boxes = list(boxes)
        self.ahead_bytes = ahead_bytes
        self.pool = ThreadPoolExecutor(max_workers=max(1, readers), thread_name_prefix="jpx-frame-reader")
        self.futures = {}          # position in `boxes` -> the Future that reads it
        self.submitted = 0         # how many have been asked for
        self.held = 0              # bytes of those asked for and not taken yet
        self._top_up()

    def _read(self, box):
        with open(self.path, "rb") as f:        # (a file object of its own: they are read at the same time)
            f.seek(box.payload_offset)
            return f.read(box.payload_length)

    def _top_up(self):
        while self.submitted < len(self.boxes):
            size = self.boxes[self.submitted].payload_length
            if self.held and self.held + size > self.ahead_bytes:
                break
            self.futures[self.submitted] = self.pool.submit(self._read, self.boxes[self.submitted])
            self.held += size
            self.submitted += 1

    def take(self, k):
        """The k-th frame, once it has been read (they are taken in order; each is released from here as it is handed over)."""
        data = self.futures.pop(k).result()
        self.held -= self.boxes[k].payload_length
        self._top_up()
        return data

    def close(self):
        self.pool.shutdown(wait=False, cancel_futures=True)
        self.futures.clear()


EXPORT_PARALLEL = 4   # sections rendered at once (the default of the Settings' choice; fewer if memory is short). OpenJPEG keeps
                      # only a few of 20 processors busy on one canvas, and while one section encodes another is read and placed.
                      # sox-98D (31 sections, 21264 x 13776 x 4), 2026-12-03, whole export per section: 1 at once 13.9 s, 2 8.6 s,
                      # 4 6.5 s. (Benchmark 2026-12-02, 21440 x 13616 x 3: one encode 6.6 s; two at once 5.6 s each, three 5.2 s.) (An earlier measurement, 2 -> barely faster,
                      # most likely ran one at a time: psutil was not installed, so the memory check assumed 8 GB and allowed 1.)
EXPORT_CANVASES = 7   # a section's memory, in canvases (w x h x channels x 2 bytes), for the check of how many go at once. One
                      # encode on all 20 threads measured 6.5 canvases more than the render's ~3 (OpenJPEG's 32-bit planes and
                      # wavelet buffers), but several at once use less each (fewer threads; their peaks don't coincide): sox-98D,
                      # 4 at once, 5 threads each, ~51 GB in all = ~5.5 canvases each (2026-12-03). 7 leaves ~40% over that.


def available_memory(total=False):
    """Bytes of memory free now (psutil if it is there, else the system's own call), or None if it cannot be told.
    total: the computer's whole memory instead (total_memory)."""
    try:
        import psutil
        vm = psutil.virtual_memory()
        return vm.total if total else vm.available
    except Exception:
        pass
    try:
        if sys.platform == "win32":
            import ctypes

            class Status(ctypes.Structure):
                _fields_ = [("length", ctypes.c_ulong), ("load", ctypes.c_ulong), ("total", ctypes.c_ulonglong),
                            ("avail", ctypes.c_ulonglong), ("page_total", ctypes.c_ulonglong), ("page_avail", ctypes.c_ulonglong),
                            ("virt_total", ctypes.c_ulonglong), ("virt_avail", ctypes.c_ulonglong), ("ext", ctypes.c_ulonglong)]
            st = Status()
            st.length = ctypes.sizeof(Status)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)):
                return int(st.total if total else st.avail)
        elif hasattr(os, "sysconf") and ("SC_PHYS_PAGES" if total else "SC_AVPHYS_PAGES") in os.sysconf_names:
            return os.sysconf("SC_PHYS_PAGES" if total else "SC_AVPHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")
    except Exception:
        pass
    return None


def total_memory():
    """Bytes of memory the computer has, or None if it cannot be told."""
    return available_memory(total=True)


def _tiff_source_bytes(stack):
    """The memory that reading the biggest of the stack's TIFF images takes (0: none, or not known)."""
    import tiff_images
    most = 0
    for path in {s.source_path for s in stack.sections if s.source_path.lower().endswith(TIFF_EXTENSIONS)}:
        try:
            i = tiff_images.describe(path)
        except (OSError, ValueError):
            continue
        plane = i.width * i.height * i.sample_bytes
        n = stack.source_reduction
        most = max(most, plane * len(i.channels) if n <= 1 else plane + plane * len(i.channels) / n ** 2)
    return most


def frame_bytes(stack):
    """The size of one of the stack's frames uncompressed, when its sections come from TIFFs; 0 if not (their sample size is not known
    without reading them). ENCODE_LIMIT is the most an export can write."""
    import tiff_images
    paths = {s.source_path for s in stack.sections if s.source_path.lower().endswith(TIFF_EXTENSIONS)}
    if not paths:
        return 0
    return stack.canvas_w * stack.canvas_h * stack.channels * max(tiff_images.describe(p).sample_bytes for p in paths)


def can_halve(stack):
    """Whether the stack can be exported at half resolution: one made in memory, so that every section is rendered from its image, and of
    images of one section each (a .czi's section is found on its scan in the scan's own pixels)."""
    real = [s for s in stack.sections if not s.placeholder]
    return not stack.jpx_path and stack.source_reduction == 1 and bool(real) \
        and all(s.renderable and not s.source_path.lower().endswith(".czi") for s in real)


def half_resolution(stack):
    """A copy of the stack with pixels twice as large. Lengths in it are in um, so its sections, outlines and edits are the same; only the
    canvas has half as many pixels each way, and the source images are read at half size (source_reduction)."""
    out = copy.copy(stack)
    out.canvas_w, out.canvas_h = (stack.canvas_w + 1) // 2, (stack.canvas_h + 1) // 2
    out.pixel_um, out.source_reduction = stack.pixel_um * 2, stack.source_reduction * 2
    return out


def full_resolution(stack):
    """The stack in its source images' own pixels, with all their channels (itself, unless it was exported reduced or with fewer): what a
    section project keeps."""
    n = stack.source_reduction
    if n <= 1 and not stack.source_channels:
        return stack
    out = copy.copy(stack)
    if stack.source_channels:
        out.channels, out.source_channels, out.source_channel_count = stack.source_channel_count, (), 0
    out.canvas_w, out.canvas_h, out.pixel_um, out.source_reduction = stack.canvas_w * n, stack.canvas_h * n, stack.pixel_um / n, 1
    return out


def export_workers(stack, n_sections, parallel=None):
    """How many sections to render at once: `parallel` (the Settings' choice; EXPORT_PARALLEL if None), fewer if memory is short
    (EXPORT_CANVASES canvases of the stack each, plus the scene it is cut from); 1 if the free memory cannot be told."""
    n = max(stack.channels, stack.source_channel_count, 1)          # (all of a frame's or image's channels are read, whichever are written)
    need = stack.canvas_w * stack.canvas_h * n * 2 * EXPORT_CANVASES + max(2e9, _tiff_source_bytes(stack))
    avail = available_memory()
    if avail is None:
        return 1
    return int(max(1, min(parallel or EXPORT_PARALLEL, n_sections, avail * 0.8 // need)))


def export_stack(stack, out_path, quality_db=DEFAULT_QUALITY_DB, rerender_all=False,
                 log=print, progress=None, stop_event=None, parallel=None, finished=None):
    """Write `stack` with its edits to out_path. `parallel`: how many sections to render at once (see export_workers). Sections whose edit matches
    the opened file are copied unchanged unless rerender_all (with fewer channels than the opened file, see with_channels, their frames are
    decoded and written again with those) (a stack made in memory from slide scans has no file to copy from:
    every section is rendered, and the JPX is written from scratch).
    progress(i, n, text) is called before each section, finished(i) when section i's frame is ready (re-rendered or copied): with
    several rendered at once, the sections started are not the ones done."""
    t_export = time.time()
    fresh = not stack.jpx_path
    frames = [] if fresh else [b for b in read_boxes(stack.jpx_path) if b.kind == b"jp2c"]
    # (a section whose source image cannot be read, e.g. a .czi, is never re-rendered: its frame is copied as it is)
    todo = [s for s in stack.sections if s.renderable and (fresh or rerender_all or s.dirty)]
    missing = [s.name for s in todo if not s.source_path]
    if missing:
        raise FileNotFoundError("Source images not found: " + ", ".join(missing))
    if fresh and len(todo) + sum(1 for s in stack.sections if s.placeholder) != len(stack.sections):
        raise ValueError("Some sections can't be rendered from their source images.")
    # (written with fewer channels than the opened file: its unchanged frames can't be copied as they are)
    recode = [s for s in stack.sections if stack.frame_channels and not any(s is x for x in todo) and not is_new_placeholder(s)]
    if todo:                           # (a 20x ImageJ composite can be too big: said now, not after the first one was rendered)
        size = frame_bytes(stack)
        if size >= ENCODE_LIMIT:
            raise ValueError(f"The sections are too big to export at this resolution: {stack.canvas_w} x {stack.canvas_h} px with {stack.channels} "
                             f"channels is {size / 1e9:.1f} GB each, and the JPEG 2000 encoder takes at most {ENCODE_LIMIT / 1e9:.1f} GB. "
                             "Fit the canvas to the sections, or export at half resolution (both in Export settings).")
    codestreams = []
    n_render = 0

    def describe(sec):
        """Which section this is, for the log: its number in the stack, its slide, and (for a slide scan) the scene it lies in (numbered
        from 1, as in the aligner's list), since many sections share a slide."""
        try:
            scene = czi_scene_if_known(sec, stack)
        except Exception:
            scene = None
        return f"section {sec.index + 1} of {len(stack.sections)} ({sec.name}" + (f", scene {scene + 1}" if scene is not None else "") + ")"

    workers = export_workers(stack, len(todo) + len(recode), parallel)
    threads = max(2, (os.cpu_count() or 4) // workers)   # (each encode gets its share of the processors)
    if todo or recode:
        avail = available_memory()
        log(f"  {workers} section{'s' if workers > 1 else ''} at a time, {threads} encoder threads each"
            + (f" ({avail / 1e9:.0f} GB of memory free)" if avail else " (free memory unknown: one at a time)")
            + (f"; {parallel} chosen in Settings, fewer for lack of memory"
               if avail and parallel and workers < min(parallel, len(todo) + len(recode)) else ""))

    # The encoding is done in helper processes, one per section at once (encode_pool.py: in threads of this process the encodes slow
    # each other down several times over); where they can't be started, here as before.
    pool = None
    if todo or recode:
        try:
            import encode_pool
            pool = encode_pool.EncodePool(workers)
            log(f"  encoding in {workers} helper process{'es' if workers > 1 else ''}")
        except Exception as e:
            log(f"  encoding in this process ({type(e).__name__}: {e})")
    pool_lock = threading.Lock()
    todo_ids = {id(s) for s in todo}

    def encode(img):
        nonlocal pool
        p = pool
        if p is not None:
            try:
                return encode_frame(img, quality_db, threads, p)
            except Exception as e:
                if stop_event is not None and stop_event.is_set():
                    raise UserCanceled
                with pool_lock:
                    if pool is p:
                        log(f"  the helper processes failed ({type(e).__name__}: {e}); encoding in this process from here on")
                        pool = None
                        p.close(cancel=True)
        return encode_frame(img, quality_db, threads)

    def render(s):
        """Render and encode one section (in a worker thread: several sections go at once, and the single-threaded parts of one
        overlap with the encoding of another)."""
        if stop_event is not None and stop_event.is_set():
            raise UserCanceled
        if source_prefetch is not None and id(s) in todo_ids:
            source_prefetch.started()
        if progress is not None:
            progress(s.index, len(stack.sections), s.name)
        t0 = time.time()
        timings = {}
        again = id(s) not in todo_ids       # (unchanged, but with fewer channels: its frame, not its source image)
        if again:
            with open(stack.jpx_path, "rb") as f:
                img = imagecodecs.jpeg2k_decode(read_payload(f, frames[s.frame]), numthreads=threads)
            img = np.ascontiguousarray((img[..., None] if img.ndim == 2 else img)[..., list(stack.frame_channels)])
            timings["read"] = time.time() - t0
        else:
            img = render_section(s, stack, timings=timings)
        t_enc = time.time()
        cs = encode(img)
        shape = img.shape
        del img
        log(f"  {describe(s)}: {'its frame written again with fewer channels' if again else 're-rendered'} ({len(cs) / 1e6:.1f} MB, {time.time() - t0:.0f} s: reading the source {timings.get('read', 0):.1f} s, "
            f"placing it {timings.get('warp', 0):.1f} s, blanking outside the outline {timings.get('mask', 0):.1f} s, "
            f"encoding the {shape[1]} x {shape[0]} px canvas {time.time() - t_enc:.1f} s; {time.time() - t_export:.0f} s since the start)")
        if finished is not None:
            finished(s.index)
        return cs

    # The frames that are copied unchanged are not read one after another here: they are read several at a time, ahead of the writing, and
    # each is taken as the file is written (a read of a file on a network share is slow, and held in memory for the whole stack they
    # would take as much as the file does).
    # A placeholder made here (or in a stack made from scans) has no frame to copy: a blank one is written, made once for all of them.
    blank_ids = {id(s) for s in stack.sections if s.placeholder and (fresh or is_new_placeholder(s))}
    blank = {}
    blank_lock = threading.Lock()

    def blank_codestream():
        with blank_lock:
            if "cs" not in blank:
                if stop_event is not None and stop_event.is_set():
                    raise UserCanceled
                t_blank = time.time()
                blank["cs"] = encode_frame(np.zeros((stack.canvas_h, stack.canvas_w, max(stack.channels, 1)), np.uint16), quality_db,
                                           max(2, os.cpu_count() or 4))
                log(f"  blank frame for the placeholder(s): {len(blank['cs']) / 1e3:.0f} KB, {time.time() - t_blank:.1f} s")
            return blank["cs"]

    encoded = todo + recode
    encoded_ids = {id(s) for s in encoded}
    copied = [s for s in stack.sections if id(s) not in encoded_ids and id(s) not in blank_ids]
    copy_position = {id(s): k for k, s in enumerate(copied)}
    prefetch = FramePrefetcher(stack.jpx_path, [frames[s.frame] for s in copied]) if copied else None

    def copy_lazily(s):
        """The frame of section `s`, copied unchanged: a function that hands it over when the file is written."""
        def take():
            if stop_event is not None and stop_event.is_set():
                raise UserCanceled
            if progress is not None:
                progress(s.index, len(stack.sections), s.name)
            t_wait = time.time()
            data = prefetch.take(copy_position[id(s)])
            log(f"  {describe(s)}: unchanged, copied ({len(data) / 1e6:.0f} MB; waited {time.time() - t_wait:.1f} s for the read; "
                f"{time.time() - t_export:.0f} s since the start)")
            if finished is not None:
                finished(s.index)
            return data
        return take

    # (the sources of the sections after those being rendered, fetched from OneDrive meanwhile: SourcePrefetcher)
    source_prefetch = None
    if todo and any(_online_only(f) for s in todo for f in section_source_files(s, stack.source_channels)):
        source_prefetch = SourcePrefetcher(todo, ahead=workers, threads=2, log=log, describe=describe, channels=stack.source_channels)
        log(f"  fetching the source images of up to {workers} sections ahead from OneDrive")
    ok = False
    try:
        with ThreadPoolExecutor(max_workers=workers) as threads_pool:
            jobs = {id(s): threads_pool.submit(render, s) for s in stack.sections if id(s) in encoded_ids}
            try:
                for s in stack.sections:
                    if stop_event is not None and stop_event.is_set():
                        raise UserCanceled
                    if id(s) in blank_ids:
                        codestreams.append(blank_codestream)
                        continue
                    if id(s) not in encoded_ids:
                        codestreams.append(copy_lazily(s))
                        continue
                    codestreams.append(jobs[id(s)].result())
                    n_render += id(s) in todo_ids
            except BaseException:
                for j in jobs.values():
                    j.cancel()
                if pool is not None:        # (the encodes under way are dropped, so that the threads waiting for them end now)
                    pool.close(cancel=True)
                raise
        ok = True
        doc = stack_json(stack, out_path)
        for k, d in enumerate(doc["sections"]):
            d["frame"] = k          # (in the file written the frames are the sections in order, whatever frames of the opened file they came from)
        text = json.dumps(doc, separators=(",", ":"))
        if not stack.z_spacing_um:
            # (no distance yet: 0, padded so a distance put in later in place (atlas_step5.jpx_spacing_patches) fits; the XMP's
            # SizeZ "0.000000" has room for up to 9999.999 µm as it is)
            text = re.sub(r'"z_spacing_um":0(\.0)?(?=[,}])', '"z_spacing_um":' + " " * SPACING_ROOM + "0.0", text, count=1)
        extra = [ALIGNER_UUID + text.encode("utf-8")]
        if stack.frame_channels:           # (the opened file's metadata lists all its channels: written anew, its other boxes kept)
            extra = other_boxes(stack.jpx_path) + extra
        if fresh or stack.frame_channels:
            write_jpx_new(codestreams, out_path, stack.canvas_w, stack.canvas_h, stack.channel_info, stack.pixel_um, extra_payloads=extra,
                          z_spacing_um=stack.z_spacing_um or 0.0)
        else:
            write_jpx_like(stack.jpx_path, codestreams, out_path, extra_payloads=extra,
                           pixel_um=stack.pixel_um if stack.pixel_corrected else None, z_spacing_um=stack.z_spacing_um or None)
    finally:
        if prefetch is not None:
            prefetch.close()
        if source_prefetch is not None:
            source_prefetch.close()
        if pool is not None:
            pool.close(cancel=not ok)
    elapsed = time.time() - t_export
    log(f"Wrote {out_path} ({os.path.getsize(out_path) / 1e6:.0f} MB; {n_render} re-rendered, "
        f"{len(stack.sections) - n_render} " + ("with fewer channels)" if recode else "copied)"))
    log(f"Export took {elapsed:.1f} s in total" + (f" ({elapsed / n_render:.1f} s per re-rendered section)" if n_render else "") + ".")
    return n_render


def fitted_copy(stack, margin=0.1):
    """(a copy of the stack, a description) with the canvas fitted to the sections, as they are placed now: as big as their outlines
    together plus `margin` (a fraction of their size) on every side, and every section moved with them so that the group sits in the
    middle. Across, though, the canvas is made symmetric about its old vertical centre line, which stays the centre: the sections
    are aligned with their midline on it (the crosshair), and the atlas alignment counts on that. The edits are relative to each
    section's base placement, which is what moves, so they stay as they are. The original stack is not changed. A smaller canvas is
    quicker to export (the time follows the canvas's area)."""
    pts = [s.stack_points for s in stack.sections if len(s.stack_points)]
    if not pts:
        return stack, "no outlines to fit the canvas to"
    allp = np.vstack(pts)
    lo, hi = allp.min(0), allp.max(0)
    px = stack.pixel_um
    cx = stack.canvas_w / 2 * px                                     # (um: the old centre line)
    half = max(cx - lo[0], hi[0] - cx)                               # (as far as the sections reach on either side of it)
    w = int(np.ceil((2 * half + 2 * margin * (hi[0] - lo[0])) / px / 16) * 16)
    h = int(np.ceil((hi[1] - lo[1]) / px * (1 + 2 * margin) / 16) * 16)
    # (um: across, from the old centre line to the new one; down, from the middle of the group to the middle of the new canvas)
    shift = np.array([(w - stack.canvas_w) / 2 * px, -h / 2 * px - (lo[1] + hi[1]) / 2])
    out = copy.copy(stack)
    out.canvas_w, out.canvas_h = w, h
    out.sections = []
    for s in stack.sections:
        c = copy.copy(s)
        c.t = s.t + shift
        out.sections.append(c)
    return out, (f"canvas fitted to the sections: {w} x {h} px ({w * h / 1e6:.0f} MP), was {stack.canvas_w} x {stack.canvas_h} px "
                 f"({stack.canvas_w * stack.canvas_h / 1e6:.0f} MP)")


def next_free_name(folder, stem="reconstruction", ext=".jpx"):
    """reconstruction#.jpx with the lowest # that doesn't exist yet."""
    n = 1
    while os.path.exists(os.path.join(folder, f"{stem}{n}{ext}")):
        n += 1
    return f"{stem}{n}{ext}"


##################################################
#
#    Comparison with a reference frame
#
##################################################

def subpixel_shift(a, b):
    """Shift (dx, dy) in pixels that best aligns b onto a (phase correlation
    with a parabolic peak fit)."""
    a = a - a.mean()
    b = b - b.mean()
    win = np.outer(np.hanning(a.shape[0]), np.hanning(a.shape[1]))
    F = np.fft.fft2(a * win) * np.conj(np.fft.fft2(b * win))
    r = np.fft.ifft2(F / (np.abs(F) + 1e-9)).real
    py, px = np.unravel_index(np.argmax(r), r.shape)

    def refine(m1, c0, p1):
        d = m1 - 2 * c0 + p1
        return 0.0 if d == 0 else 0.5 * (m1 - p1) / d
    ny, nx = r.shape
    dy = py + refine(r[(py - 1) % ny, px], r[py, px], r[(py + 1) % ny, px])
    dx = px + refine(r[py, (px - 1) % nx], r[py, px], r[py, (px + 1) % nx])
    dy = dy - ny if dy > ny / 2 else dy
    dx = dx - nx if dx > nx / 2 else dx
    return dx, dy


def compare_frames(ours, theirs, crop=2048):
    """Agreement between two renders of the same section (H x W x C)."""
    a = ours.astype(np.float32).sum(-1)
    b = theirs.astype(np.float32).sum(-1)
    both = (a > 0) & (b > 0)
    corr = float(np.corrcoef(a[both][::7], b[both][::7])[0, 1])
    mad = float(np.abs(a[both] - b[both]).mean() / max(b[both].mean(), 1))
    h, w = a.shape
    step = crop // 2
    best, best_score = (0, 0), -1
    for y in range(0, max(h - crop, 1), step):
        for x in range(0, max(w - crop, 1), step):
            score = both[y:y + crop:16, x:x + crop:16].mean()
            if score > best_score:
                best, best_score = (y, x), score
    y, x = best
    dx, dy = subpixel_shift(b[y:y + crop, x:x + crop], a[y:y + crop, x:x + crop])
    return corr, mad, dx, dy


##################################################
#
#    Command line
#
##################################################

def cmd_info(args):
    st = open_stack(args.stack)
    kind = "aligner export" if st.from_aligner else "NeuroInfo reconstruction"
    print(f"{st.jpx_path} ({kind})\n  canvas {st.canvas_w}x{st.canvas_h}, {st.channels} channels "
          f"({', '.join(c.name for c in st.channel_info)}), {st.pixel_um} um/px, {len(st.sections)} sections")
    for s in st.sections:
        e = s.edit
        edit = "" if e.is_identity() else (f"  edit: rot {e.rotation_deg:+.2f}, shift ({e.dx_um:+.1f}, "
                                          f"{e.dy_um:+.1f}) um{', flipped' if e.flip else ''}")
        print(f"  {s.index}: {s.name:20s} rot {s.rotation_deg:+9.3f}  mirrored {str(s.mirrored):5s}  "
              f"source {'found' if s.source_path else 'MISSING'}{edit}")


def cmd_roundtrip(args):
    st = open_stack(args.stack)
    secs = st.sections if args.sections is None else [st.sections[i] for i in args.sections]
    missing = [s.name for s in secs if not s.source_path]
    if missing:
        sys.exit("Source images not found: " + ", ".join(missing))
    frames = [b for b in read_boxes(st.jpx_path) if b.kind == b"jp2c"]
    interp = {"linear": cv2.INTER_LINEAR, "cubic": cv2.INTER_CUBIC, "lanczos": cv2.INTER_LANCZOS4}[args.interp]
    print(f"Canvas {st.canvas_w}x{st.canvas_h}; rendering {len(secs)} section(s) with {args.interp} "
          f"interpolation, quality {args.quality} dB", flush=True)
    codestreams = []
    with open(st.jpx_path, "rb") as fj:
        for s in st.sections:
            if s not in secs:
                codestreams.append(read_payload(fj, frames[s.frame]))
                continue
            t0 = time.time()
            img = render_section(s, st, interpolation=interp)
            line = f"  {s.index}: {s.name:20s} rendered in {time.time() - t0:4.1f} s"
            if args.compare:
                theirs = imagecodecs.jpeg2k_decode(read_payload(fj, frames[s.frame]))
                corr, mad, dx, dy = compare_frames(img, theirs)
                del theirs
                line += (f" | vs original: corr {corr:.4f}, mean |diff| {100 * mad:4.1f}% of mean, "
                         f"offset ({dx:+.2f}, {dy:+.2f}) px")
            t1 = time.time()
            codestreams.append(encode_frame(img, args.quality))
            del img
            line += f" | encoded {len(codestreams[-1]) / 1e6:5.1f} MB in {time.time() - t1:4.1f} s"
            print(line, flush=True)
    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    doc = stack_json(st, args.out)
    write_jpx_like(st.jpx_path, codestreams, args.out,
                   extra_payloads=[ALIGNER_UUID + json.dumps(doc, separators=(",", ":")).encode("utf-8")])
    print(f"Wrote {args.out} ({os.path.getsize(args.out) / 1e6:.0f} MB)")


def main():
    ap = argparse.ArgumentParser(description="NeuroInfo serial section assembler stacks")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("info", help="List the sections, their alignment and any edits")
    p.add_argument("stack", help="reconstruction.jpx (or its folder), or a JPX exported by jpx_aligner")
    p.set_defaults(func=cmd_info)
    p = sub.add_parser("roundtrip", help="Re-render the stack from the source images")
    p.add_argument("stack")
    p.add_argument("out", help="Output .jpx")
    p.add_argument("--compare", action="store_true", help="Compare each render with the original frame")
    p.add_argument("--sections", type=lambda x: [int(i) for i in x.split(",")],
                   help="Only re-render these stack indices (others are copied)")
    p.add_argument("--interp", choices=["linear", "cubic", "lanczos"], default="linear")
    p.add_argument("--quality", type=float, default=DEFAULT_QUALITY_DB,
                   help=f"Target PSNR in dB (default {DEFAULT_QUALITY_DB:g})")
    p.set_defaults(func=cmd_roundtrip)
    args = ap.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()

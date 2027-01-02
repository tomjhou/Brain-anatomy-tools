"""Cells found elsewhere, to show over a .jpx stack in the XLEF viewer: the files Step 6 of the Section Assembler and NeuroInfo export, a data
file (.xml) or a table (_points.csv). Only read; shown in their markers' symbols, or as dots, never edited (see XlefViewer.load_detected).

  - Both give each cell's place in the stack: x and -y in um from the canvas's top left corner, and z, which tells the section:
    z = z0 + spacing * (n - 1), n the section's place in the stack (1 = first), the spacing negative. NeuroInfo's .csv moves each z to
    anywhere within its section's thickness (checked on G3, G4 and G12), so the nearest section is meant.
  - The .xml says the z0 and spacing it was written with, and the .jpx's name; a .csv doesn't: they are the .xml's beside it, else the stack's.
  - NeuroInfo's <name>_output.xml has the same cells in the atlas's coordinates: no good here, and refused.
  - These files can be over 1 GB (millions of cells), so they are read in small pieces, letting the window go on meanwhile."""
import csv
import functools
import hashlib
import json
import os
import re
import time
import xml.sax.saxutils

import numpy as np
from PIL import Image, ImageDraw

PIECE = 1 << 18                  # bytes read at a time (each piece holds up the window for some ms)
COLORS = ("#7CF29C", "#FF6B6B", "#4DABF7", "#FFA94D", "#DA77F2", "#FFD43B", "#66D9E8", "#F783AC")      # (as Step 6's)
ONLINE_ONLY = 0x441000           # OFFLINE, RECALL_ON_OPEN, RECALL_ON_DATA_ACCESS
RING_UM = 8.0                    # a symbol's radius on the image: a ring goes around a cell, not over it
DOT_BELOW = 3.0                  # screen pixels: a symbol smaller than this is a dot
RING_MAX = 14.0
_POINT = re.compile(rb'<point\b([^>]*)>|<marker\b([^>]*)>')
_ATTR = re.compile(rb'(\w+)\s*=\s*"([^"]*)"')
_XYZ = re.compile(rb'\s*x="([^"]+)"\s+y="([^"]+)"\s+z="([^"]+)"')


class Stopped(Exception):
    pass


class AtlasPlaces(ValueError):
    """The file's positions are in the atlas, not in the stack."""


def is_cells_file(path):
    return path.lower().endswith((".csv", ".xml"))


def _text(b):
    return xml.sax.saxutils.unescape(b.decode("latin-1"), {"&quot;": '"', "&apos;": "'"})


def read_head(path):
    """What a NeuroInfo .xml says of the images it belongs to: {"jpx": its file name, "px", "z0", "dz", "slices"} (None: not said)."""
    with open(path, "rb") as f:
        head = f.read(65536)
        while b"</images>" not in head and len(head) < 2_000_000:
            more = f.read(65536)
            if not more:
                break
            head += more
    if b"<mbf" not in head[:4096]:
        raise ValueError("it is not a NeuroInfo data file")
    head = head[:head.find(b"</images>")] if b"</images>" in head else b""

    def number(tag, name):
        m = re.search(rb'<%s\b[^>]*?\b%s="([^"]+)"' % (tag, name), head)
        try:
            return float(m.group(1)) if m else None
        except ValueError:
            return None
    m = re.search(rb"<filename>([^<]*)</filename>", head)
    full = _text(m.group(1)).strip() if m else ""
    slices = number(b"zspacing", b"slices")
    return {"jpx": re.split(r"[\\/]", full)[-1], "atlas": bool(re.search(r"[\\/]Atlases[\\/]", full, re.I)), "px": number(b"scale", b"x"),
            "z0": number(b"coord", b"z") or 0.0, "dz": number(b"zspacing", b"z") or None, "slices": int(slices) if slices else None}


class _Rows:
    """The cells as they are read: names, and (marker, x, y, z) in pieces."""
    def __init__(self):
        self.names, self.colors, self.symbols, self.parts = [], [], [], []

    def marker(self, name, color=None, symbol=None):
        if name not in self.names:
            self.names.append(name)
            self.colors.append(color)
            self.symbols.append(symbol)
        return self.names.index(name)

    def add(self, which, xyz):
        if len(which):
            self.parts.append((np.asarray(which, np.int32), _numbers(xyz)))

    def done(self):
        if not self.parts:
            raise ValueError("there are no cells in it")
        which, xyz = (np.concatenate(p) for p in zip(*self.parts))
        good = np.isfinite(xyz).all(axis=1)
        if not good.any():
            raise ValueError("there are no cells in it")
        return which[good], xyz[good]


def _numbers(rows):
    try:
        return np.array(rows, dtype="S32").astype(np.float64).reshape(-1, 3)
    except ValueError:                            # (a cell without a number: left out, by done)
        def one(v):
            try:
                return float(v)
            except ValueError:
                return np.nan
        return np.array([[one(v) for v in r] for r in rows])


def _pieces(path, cut, progress, stop):
    """The file's bytes in pieces that end after `cut` (the last may not)."""
    size, rest, at = os.path.getsize(path) or 1, b"", 0
    with open(path, "rb") as f:
        while True:
            data = f.read(PIECE)
            if stop is not None and stop():
                raise Stopped
            if not data:
                break
            at += len(data)
            data = rest + data
            k = data.rfind(cut) + len(cut)
            if k < len(cut):
                rest = data
                continue
            rest = data[k:]
            yield data[:k]
            if progress is not None:
                progress(at / size)
            time.sleep(0.0005)                    # (the window's turn)
    if rest:
        yield rest


def _read_xml(path, progress, stop):
    rows, now = _Rows(), None
    for piece in _pieces(path, b">", progress, stop):
        which, xyz = [], []
        for m in _POINT.finditer(piece):
            if m.group(2) is not None:
                a = dict(_ATTR.findall(m.group(2)))
                color = _text(a.get(b"color", b""))
                now = rows.marker(_text(a.get(b"name") or a.get(b"type") or b"Marker"), color if re.fullmatch(r"#[0-9A-Fa-f]{6}", color) else None,
                                  _text(a.get(b"type", b"")))
            elif now is not None:                 # (points outside a marker are a contour's)
                p = _XYZ.match(m.group(1))
                if p is not None:
                    got = p.groups()
                else:
                    a = dict(_ATTR.findall(m.group(1)))
                    got = (a.get(b"x", b"nan"), a.get(b"y", b"nan"), a.get(b"z", b"nan"))
                which.append(now)
                xyz.append(got)
        rows.add(which, xyz)
    return rows


def _read_csv(path, progress, stop):
    rows, heads, x, known, seen = _Rows(), [], None, {}, hashlib.sha256()
    for piece in _pieces(path, b"\n", progress, stop):
        seen.update(piece)
        lines = piece.split(b"\n")
        if not lines[-1].strip():
            lines.pop()
        while len(heads) < 2 and lines:
            heads.append([h.strip() for h in next(csv.reader([lines.pop(0).decode("latin-1").lstrip("\u00ef\u00bb\u00bf")]), [])])
            if len(heads) == 2:
                if "Experiment" not in heads[0] or heads[0].index("Experiment") + 2 >= len(heads[1]):
                    raise ValueError("it is not a table of cells from the Section Assembler or NeuroInfo (a _points.csv, with \"Experiment\" columns)")
                x = heads[0].index("Experiment")
        if x is None:
            continue
        which, xyz = [], []
        for line in lines:
            if line[:1] == b'"':                  # (a marker's name with a comma in it)
                p = [v.encode("latin-1") for v in next(csv.reader([line.decode("latin-1")]))]
            else:
                p = line.split(b",", x + 3)
            if len(p) < x + 3:
                continue
            k = known.get(p[0])
            if k is None:
                k = known[p[0]] = rows.marker(p[0].decode("latin-1").strip() or "Marker")
            which.append(k)
            xyz.append((p[x].strip() or b"nan", p[x + 1].strip() or b"nan", p[x + 2].strip() or b"nan"))
        rows.add(which, xyz)
    if x is None:
        raise ValueError("it is not a table of cells from the Section Assembler or NeuroInfo")
    _own_looks(path, seen.hexdigest(), rows)
    return rows


def _own_looks(path, sha, rows):
    """The markers' names, colors and symbols as Step 6 wrote them beside its .csv (see FileConverters/marker_settings), if it is of this very file."""
    beside = re.sub(r"(_points)?\.csv$", "", path, flags=re.I) + "_detection_settings.json"
    try:
        with open(beside, encoding="utf-8") as f:
            d = json.load(f)
        if d.get("points_sha256") != sha:
            return
        for m in d["markers"]:
            name = str(m["name"]).encode("latin-1", "replace").decode("latin-1").strip()
            if name in rows.names:
                k = rows.names.index(name)
                rows.names[k] = str(m["name"])
                if re.fullmatch(r"#[0-9A-Fa-f]{6}", str(m.get("color"))):
                    rows.colors[k] = m["color"]
                rows.symbols[k] = m.get("symbol")
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass


class Marker:
    def __init__(self, name, color, symbol, x, y, starts):
        self.name, self.color, self.shown = name, color, True
        self.symbol = symbol if symbol in SYMBOLS else "OpenCircle"
        self.x, self.y, self.starts = x, y, starts           # (image pixels; section n's are those from starts[n - 1] to starts[n])

    def __len__(self):
        return len(self.x)

    def on(self, n):
        a, b = self.starts[n - 1], self.starts[n]
        return self.x[a:b], self.y[a:b]


class DetectedCells:
    """One file's cells. about: read_head's answer (of the .xml, or of the one beside the .csv), or None; off: cells on no section;
    outside: cells beyond the canvas's edges."""
    def __init__(self, path, markers, about, off, outside, places):
        self.path, self.markers, self.about, self.off, self.outside = path, markers, about, off, outside
        self.places = places             # codestream -> its section (1 = first)

    @property
    def name(self):
        return os.path.basename(self.path)

    def __len__(self):
        return sum(len(m) for m in self.markers)


def about_file(path):
    """read_head of the file, or of the .xml beside a .csv; None if there is none."""
    if path.lower().endswith(".xml"):
        return read_head(path)
    beside = re.sub(r"(_points)?\.csv$", "", path, flags=re.I) + ".xml"
    try:
        if getattr(os.stat(beside), "st_file_attributes", 0) & ONLINE_ONLY:          # (opening it would download all of it)
            return None
        got = read_head(beside)
    except (OSError, ValueError):
        return None
    return None if got["atlas"] else got


def read(path, stack, progress=None, stop=None):
    """The file's cells on the sections of `stack` (a jpx_reader.Stack)."""
    about = about_file(path)
    px = stack.pixel_um
    if not px:
        raise ValueError(f"{os.path.basename(stack.path)} doesn't say its pixel size, so the cells can't be placed")
    if path.lower().endswith(".xml") and (about["atlas"] or about["px"] and abs(about["px"] / px - 1) > 0.5 and about["px"] > 5):
        raise AtlasPlaces("its positions are in the atlas, not in the image stack")
    rows = (_read_xml if path.lower().endswith(".xml") else _read_csv)(path, progress, stop)
    which, xyz = rows.done()
    total = len(stack.sections)
    z0, dz = _geometry(about, stack, xyz[:, 2], os.path.basename(path))
    at = (xyz[:, 2] - z0) / dz + 1
    n = np.where((at >= 0.49) & (at <= total + 0.51), np.clip(np.rint(at), 1, total), np.rint(at)).astype(np.int64)       # (the far faces of the first and last too)
    there = (n >= 1) & (n <= total)
    if not there.any():
        raise ValueError(f"none of its {len(n):,} cells are at the depth of one of this stack's {total} sections, so it is probably another stack's")
    which, n, x, y = which[there], n[there], xyz[there, 0] / px, -xyz[there, 1] / px
    size = np.array([stack.sizes[at][:2] for at, _ in stack.sections])[n - 1]
    outside = int(((x < 0) | (y < 0) | (x > size[:, 0]) | (y > size[:, 1])).sum())
    order = np.lexsort((n, which))
    which, n, x, y = which[order], n[order], x[order].astype(np.float32), y[order].astype(np.float32)
    markers, spare = [], [c for c in COLORS if c not in {str(k).upper() for k in rows.colors}] or COLORS
    for k, name in enumerate(rows.names):
        a, b = np.searchsorted(which, [k, k + 1])
        if b > a:
            markers.append(Marker(name, rows.colors[k] or spare[len(markers) % len(spare)], rows.symbols[k], x[a:b], y[a:b], np.searchsorted(n[a:b], np.arange(1, total + 2))))
    return DetectedCells(path, markers, about, int((~there).sum()), outside, {at: k for k, (at, _) in enumerate(stack.sections, 1)})


def _geometry(about, stack, z, name):
    """(z of the first section, distance to the next: negative)."""
    if about is not None and about["dz"]:
        return about["z0"], about["dz"]
    dz = -abs(stack.spacing_um) if stack.spacing_um else None
    z0 = 0.0
    try:
        beside = read_head(os.path.splitext(stack.path)[0] + ".xml")
        if beside["dz"]:
            z0, dz = beside["z0"], beside["dz"]
    except (OSError, ValueError):
        pass
    depths = np.unique(np.round(z, 2))
    if 1 < len(depths) <= len(stack.sections):    # (each section's own depth, as Step 6 writes them: their step, should it be another than the
        step = float(np.diff(depths).min())       # stack's now, as when the distance was changed since. Two sections' step is no other distance)
        if dz is None or np.abs((depths - z0) / dz - np.rint((depths - z0) / dz)).max() * abs(dz) > max(0.6, abs(dz) * 0.005):
            dz = -step
    if dz is None:
        raise ValueError(f"the distance between this stack's sections isn't known, so {name}'s cells can't be told apart by section.\n\n"
                         "Load the .xml that was exported with it instead, which says it")
    return z0, dz


# --- drawing

def _circle(r=1.0, x=0.0, y=0.0, n=24):
    a = np.arange(n) * 2 * np.pi / n
    return np.column_stack([x + r * np.cos(a), y + r * np.sin(a)])


def _symbols():
    """NeuroInfo's symbols as Step 6 draws them (FileConverters/atlas_page/js/detect.js, symbolPath): name -> (a character like it, filled,
    closed, [its lines: points in a circle of radius 1, y down])."""
    k = np.sqrt(0.5)
    a = -np.pi / 2 + np.arange(10) * np.pi / 5
    star = np.column_stack([np.cos(a), np.sin(a)]) * np.where(np.arange(10) % 2, 0.42, 1.0)[:, None]
    up, square = np.array([(0, -1), (0.866, 0.5), (-0.866, 0.5)]), np.array([(-k, -k), (k, -k), (k, k), (-k, k)])
    spokes = [np.array([(-np.cos(t), -np.sin(t)), (np.cos(t), np.sin(t))]) for t in np.pi / 2 + np.arange(3) * np.pi / 3]
    petals = [_circle(0.4, 0.6 * np.cos(t), 0.6 * np.sin(t), 12) for t in np.arange(6) * np.pi / 3]
    return {"OpenCircle": ("\u25cb", False, True, [_circle()]), "Dot": ("\u25cf", True, True, [_circle()]),
            "Cross": ("\u2715", False, False, [np.array([(-k, -k), (k, k)]), np.array([(k, -k), (-k, k)])]),
            "Plus": ("+", False, False, [np.array([(-1, 0), (1, 0)]), np.array([(0, -1), (0, 1)])]), "SnowFlake": ("\u2733", False, False, spokes),
            "OpenUpTriangle": ("\u25b3", False, True, [up]), "OpenDownTriangle": ("\u25bd", False, True, [-up]),
            "FilledDownTriangle": ("\u25bc", True, True, [-up]), "OpenSquare": ("\u25a1", False, True, [square]), "FilledSquare": ("\u25a0", True, True, [square]),
            "OpenStar": ("\u2606", False, True, [star]), "FilledStar": ("\u2605", True, True, [star]), "Flower": ("\u273f", False, True, petals)}


SYMBOLS = _symbols()


@functools.lru_cache(maxsize=256)
def _offsets(r, symbol):
    """The pixels (dx, dy) of a symbol, or a dot (symbol None), of radius r."""
    k = int(np.ceil(r + 1))
    dy, dx = np.mgrid[-k:k + 1, -k:k + 1]
    if symbol is None:
        on = np.hypot(dx, dy) <= r
    elif symbol == "OpenCircle":
        on = np.abs(np.hypot(dx, dy) - r) <= 0.8
    else:                                         # (drawn 8 times as large, then the pixels that are half covered)
        _, filled, closed, lines = SYMBOLS[symbol]
        im = Image.new("L", ((2 * k + 1) * 8,) * 2)
        d = ImageDraw.Draw(im)
        for p in lines:
            p = [tuple(v) for v in ((p * r + k + 0.5) * 8).tolist()]
            if filled:
                d.polygon(p, fill=255)
            d.line(p + p[:1] if closed else p, fill=255, width=12, joint="curve")
        on = np.asarray(im).reshape(2 * k + 1, 8, 2 * k + 1, 8).mean(axis=(1, 3)) > 110
    return dx[on], dy[on]


def look(marker, before, um_per_screen_px):
    """(radius in screen pixels, its symbol or None: a dot) of a marker's cells. before: the markers drawn before it: one of the same symbol
    would hide it where both are on a cell, so each next one is a little larger."""
    r = min(RING_UM / um_per_screen_px, RING_MAX)
    return (r + 2.5 * (sum(m.symbol == marker.symbol for m in before) % 4), marker.symbol) if r >= DOT_BELOW else (1.5 if r >= 1.2 else 1.0, None)


def stamp(pixels, x, y, color, r, symbol):
    """Draw cells at (x, y) (pixels of the picture `pixels`, h x w x 3, changed in place)."""
    h, w = pixels.shape[:2]
    m = r + 2
    see = (x > -m) & (x < w + m) & (y > -m) & (y < h + m)
    x, y = np.rint(x[see]).astype(np.int64), np.rint(y[see]).astype(np.int64)
    if not len(x):
        return 0
    at = np.unique(y * (w + 4096) + x)            # (zoomed out, many fall on the same pixel; + 4096: so that x can be a little below 0)
    y, x = np.divmod(at + 2048, w + 4096)
    x -= 2048
    flat = pixels.reshape(-1, 3)
    for dx, dy in zip(*_offsets(r, symbol)):
        px, py = x + dx, y + dy
        ok = (px >= 0) & (px < w) & (py >= 0) & (py < h)
        flat[py[ok] * w + px[ok]] = color
    return len(at)

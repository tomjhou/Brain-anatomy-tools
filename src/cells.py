"""The cells marked on an image (Analysis panel > Cells): what is known of each, the file they are kept in, and their measurements.

A cell has an outline in each plane it was found in, in the image's pixels. Cells are kept apart from the image's annotations, in a file
of their own beside it (cells_path), so LAS X's files are never changed by them: there may be thousands, and LAS X has no outlines like
these. No interface here."""
import csv
import json
import os
import re
import shutil

import numpy as np
from PIL import Image, ImageDraw

SUFFIX = ".cells.json"
AUTO, ADDED, DRAWN = "auto", "added", "drawn"        # found by detection; by a click on it; drawn by hand


class Cell:
    """ch: the channel it was found in; z: the plane it is sharpest in; out: {plane: n x 2 array}; src: AUTO, ADDED or DRAWN;
    edited: its outline was changed by hand; ok: looked at and kept; of: how many planes were searched for it. Never changed once made
    (changed() makes another), so Undo only has to keep lists of them."""
    __slots__ = ("id", "ch", "z", "out", "src", "edited", "ok", "of")

    def __init__(self, id, ch, z, out, src=AUTO, edited=False, ok=False, of=1):
        self.id, self.ch, self.z, self.src, self.edited, self.ok, self.of = int(id), int(ch), int(z), src, bool(edited), bool(ok), int(of)
        self.out = {int(k): np.asarray(v, np.float32).reshape(-1, 2) for k, v in out.items()}
        if self.z not in self.out:
            raise ValueError("a cell without an outline in its own plane")

    def changed(self, **new):
        return Cell(**{**{k: getattr(self, k) for k in Cell.__slots__}, **new})

    @property
    def by_hand(self):
        """The user has had a say in it: a new detection leaves it alone."""
        return self.src != AUTO or self.edited or self.ok

    def doubtful(self, min_planes):
        """Found in fewer planes than asked for (or than were searched, if fewer), and not looked at yet."""
        return not self.by_hand and len(self.out) < min(min_planes, self.of)

    @property
    def center(self):
        return centroid(self.out[self.z])

    @property
    def radius(self):
        return float(np.sqrt(polygon_area(self.out[self.z]) / np.pi))

    def to_json(self):
        return {"id": self.id, "ch": self.ch, "z": self.z, "src": self.src, "edited": self.edited, "ok": self.ok, "of": self.of,
                "out": {str(z): [[round(float(x), 1), round(float(y), 1)] for x, y in p] for z, p in self.out.items()}}


# ---- geometry (outlines: n x 2 arrays, not closed) ------------------------------------------------------------------------------

def polygon_area(p):
    x, y = np.asarray(p, float).T
    return abs(float(np.dot(x, np.roll(y, -1)) - np.dot(y, np.roll(x, -1)))) / 2


def centroid(p):
    """The middle of a polygon's area (of its points, if it has no area)."""
    p = np.asarray(p, float)
    q = p - p[0]                                    # (from its first point: exact however far from the image's corner)
    r = np.roll(q, -1, axis=0)
    cross = q[:, 0] * r[:, 1] - r[:, 0] * q[:, 1]
    if abs(cross.sum()) < 1e-6:
        return tuple(p.mean(axis=0))
    return tuple(((q + r) * cross[:, None]).sum(axis=0) / (3 * cross.sum()) + p[0])


def holds(p, x, y):
    """Whether point (x, y) is inside polygon p."""
    a = np.asarray(p, float)
    b = np.roll(a, -1, axis=0)
    crosses = (a[:, 1] > y) != (b[:, 1] > y)
    a, b = a[crosses], b[crosses]
    return bool(np.count_nonzero(x < a[:, 0] + (y - a[:, 1]) * (b[:, 0] - a[:, 0]) / (b[:, 1] - a[:, 1])) % 2)


def hull(points):
    """The convex outline around points."""
    pts = sorted({(float(x), float(y)) for x, y in points})
    if len(pts) < 3:
        return np.array(pts)

    def half(pts):
        out = []
        for p in pts:
            while len(out) > 1 and ((out[-1][0] - out[-2][0]) * (p[1] - out[-2][1])
                                    - (out[-1][1] - out[-2][1]) * (p[0] - out[-2][0])) <= 0:
                out.pop()
            out.append(p)
        return out[:-1]
    return np.array(half(pts) + half(pts[::-1]))


def cut(p, a, b):
    """Polygon p cut along the straight line through a and b: its two sides (one is None where the line misses it)."""
    p = np.asarray(p, float)
    d = (b[0] - a[0]) * (p[:, 1] - a[1]) - (b[1] - a[1]) * (p[:, 0] - a[0])
    sides = []
    for s in (1, -1):
        out = []
        for i in range(len(p)):
            j = (i + 1) % len(p)
            if s * d[i] >= 0:
                out.append(p[i])
            if d[i] * d[j] < 0:
                out.append(p[i] + (p[j] - p[i]) * d[i] / (d[i] - d[j]))
        sides.append(np.array(out) if len(out) >= 3 and polygon_area(out) > 1 else None)
    return sides


# ---- changes to a list of cells ---------------------------------------------------------------------------------------------------

def next_id(cells):
    return max((c.id for c in cells), default=0) + 1


def merge(cells, id):
    """One cell of several: in each plane, the outline around all of theirs."""
    out = {z: hull(np.concatenate([c.out[z] for c in cells if z in c.out])) for z in sorted({z for c in cells for z in c.out})}
    first = max(cells, key=lambda c: polygon_area(c.out[c.z]))
    return first.changed(id=id, out=out, edited=True, ok=True)


def split(cell, a, b, id):
    """The two cells that a line through a and b cuts `cell` into, in every plane it crosses (elsewhere, the outline goes with the side
    its middle is on); None if it misses it in the plane it is sharpest in."""
    if any(side is None for side in cut(cell.out[cell.z], a, b)):
        return None
    parts = [{}, {}]
    for z, p in cell.out.items():
        for part, side in zip(parts, cut(p, a, b)):
            if side is not None:
                part[z] = side
    return [cell.changed(id=id + k, out=part, edited=True, ok=True) for k, part in enumerate(parts)]


class _Near:
    """Which of a list of cells is the same cell as a given one: middles closer than half its radius, in planes that meet."""

    def __init__(self, cells=()):
        self.grid = {}
        for c in cells:
            self.add(c)

    BIN = 64

    def add(self, c):
        x, y = c.center
        self.grid.setdefault((int(x // self.BIN), int(y // self.BIN)), []).append((x, y, c.radius, min(c.out), max(c.out), c))

    def same(self, c):
        (x, y), r, z0, z1 = c.center, c.radius, min(c.out), max(c.out)
        n = int(np.ceil(r / self.BIN)) + 1
        i, j = int(x // self.BIN), int(y // self.BIN)
        for a in range(i - n, i + n + 1):
            for b in range(j - n, j + n + 1):
                for ox, oy, other_r, oz0, oz1, other in self.grid.get((a, b), ()):
                    if oz0 <= z1 and z0 <= oz1 and np.hypot(ox - x, oy - y) < 0.5 * max(r, other_r):
                        return other
        return None


def add_detected(cells, found, ch, covered, planes):
    """The image's cells after a detection in channel ch: its earlier finds there go (those in no other plane than `planes`, whose middle
    covered(x, y) says was searched), except those the user has had a say in; `found` come in, less any that is one of those kept, or
    that was found twice (in two neighbouring tiles: the one seen in more planes stays). Returns (cells, how many came in)."""
    planes = set(planes)
    keep = [c for c in cells if c.ch != ch or c.by_hand or not set(c.out) <= planes or not covered(*c.center)]
    near = _Near(c for c in keep if c.ch == ch)
    new, id = [], next_id(cells)
    for c in sorted(found, key=lambda c: -len(c.out)):
        if near.same(c) is None:
            near.add(c)
            new.append(c.changed(id=id + len(new)))
    return keep + new, len(new)


# ---- the file --------------------------------------------------------------------------------------------------------------------

def cells_path(entry):
    """Where an image's cells are kept: beside its .xlif, or beside the .lif, .vsi or TIFF it is in (which may hold several images)."""
    if entry.lif_block:
        return f"{entry.xlif_path}.{re.sub(r'[^A-Za-z0-9_-]+', '_', str(entry.lif_block))}{SUFFIX}"
    if entry.vsi:
        return f"{entry.vsi[0]}.{entry.vsi[1]}{SUFFIX}"
    return (entry.tiff[0] if entry.tiff else entry.xlif_path) + SUFFIX


def read(path, size=None):
    """The cells in a file made by write; [] if there is no file. ValueError if it can't be read, or is of an image of another size."""
    if not os.path.exists(path):
        return []
    name = os.path.basename(path)
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        cells = [Cell(**c) for c in data["cells"]]
        was = tuple(data["size"])
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise ValueError(f"{name} can't be read: {e}") from e
    if size is not None and was != tuple(size):
        raise ValueError(f"{name} is of an image of {was[0]} x {was[1]} pixels, not {size[0]} x {size[1]}")
    return cells


def write(path, cells, size, channels):
    """Write the cells beside their image, the file before as .bak; to a temporary file first, read back, then moved into place."""
    data = {"about": "Cells marked in the JhouLab XLEF viewer (Analysis panel). Each: ch, its channel (from 0); z, the plane it is sharpest "
                     "in (from 0); out, its outline in each plane, in the image's pixels; ok, checked by eye.",
            "version": 1, "size": list(size), "channels": list(channels), "cells": [c.to_json() for c in cells]}
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
        if len(read(tmp, size)) != len(cells):
            raise ValueError("the cells did not read back as written")
        if os.path.exists(path):
            shutil.copy2(path, path + ".bak")
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


# ---- measurements ----------------------------------------------------------------------------------------------------------------

def inside(p, width, height):
    """(left, top, mask): the pixels of an image whose middles are in polygon p, in the box around it."""
    x0, y0 = np.maximum(np.floor(p.min(axis=0)).astype(int), 0)
    x1, y1 = np.minimum(np.ceil(p.max(axis=0)).astype(int), (width, height))
    if x1 <= x0 or y1 <= y0:
        return 0, 0, np.zeros((0, 0), bool)
    im = Image.new("1", (int(x1 - x0), int(y1 - y0)))
    ImageDraw.Draw(im).polygon([(float(x) - x0 - 0.5, float(y) - y0 - 0.5) for x, y in p], fill=1, outline=1)
    return int(x0), int(y0), np.array(im)


def write_csv(path, cells, entry, min_planes, read_box, progress=None):
    """A row per cell: where and how large it is, and every channel's mean brightness inside its outline, all in the plane it is sharpest
    in. read_box(z, c, x0, y0, x1, y1): that part of a plane. progress(done, of) may raise, to stop."""
    um = entry.pixel_um
    names = [c.name for c in entry.channels]
    head = ["cell", "found in", "x (px)", "y (px)"] + (["x (um)", "y (um)", "area (um2)", "diameter (um)"] if um else ["area (px)"]) + [
        "plane", "planes", "origin", "status"] + [f"mean {n}" for n in names]
    rows = {}
    for k, c in enumerate(sorted(cells, key=lambda c: c.z)):         # (plane by plane: a compressed one is decoded once)
        if progress is not None:
            progress(k, len(cells))
        p = c.out[c.z]
        (x, y), area = c.center, polygon_area(p)
        x0, y0, m = inside(p, entry.width, entry.height)
        means = [float(read_box(c.z, i, x0, y0, x0 + m.shape[1], y0 + m.shape[0])[m].mean()) if m.any() else "" for i in range(len(names))]
        rows[c.id] = [c.id, names[c.ch] if c.ch < len(names) else c.ch, round(x, 1), round(y, 1)] + (
            [round(x * um, 2), round(y * um, 2), round(area * um * um, 2), round(2 * np.sqrt(area / np.pi) * um, 2)] if um else [round(area, 1)]) + [
            c.z + 1, len(c.out), c.src + (", edited" if c.edited else ""), "to check" if c.doubtful(min_planes) else "checked" if c.ok else ""] + [
            m if m == "" else round(m, 1) for m in means]
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", newline="", encoding="utf-8-sig") as f:      # (with a BOM: Excel reads names in it right)
            w = csv.writer(f)
            w.writerow(head)
            w.writerows(rows[c.id] for c in cells)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)

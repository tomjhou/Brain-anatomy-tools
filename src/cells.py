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

import safe_replace

SUFFIX = ".cells.json"
AUTO, ADDED, DRAWN = "auto", "added", "drawn"        # found by detection; by a click on it; drawn by hand


class Cell:
    """ch: the channel it was found in; z: the plane it is sharpest in; out: {plane: n x 2 array}; src: AUTO, ADDED or DRAWN;
    edited: its outline was changed by hand; ok: looked at and kept; of: how many planes were searched for it; same, apart: ids of cells
    of other channels that the user said are the same cell, or are not (see match); bright: channels it was not found in, but is bright in
    (see bright_elsewhere). Never changed once made (changed() makes another), so Undo only has to keep lists of them."""
    __slots__ = ("id", "ch", "z", "out", "src", "edited", "ok", "of", "same", "apart", "bright")

    def __init__(self, id, ch, z, out, src=AUTO, edited=False, ok=False, of=1, same=(), apart=(), bright=()):
        self.same, self.apart, self.bright = tuple(same), tuple(apart), tuple(bright)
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

    @property
    def center(self):
        return centroid(self.out[self.z])

    @property
    def radius(self):
        return float(np.sqrt(polygon_area(self.out[self.z]) / np.pi))

    def to_json(self):
        return {"id": self.id, "ch": self.ch, "z": self.z, "src": self.src, "edited": self.edited, "ok": self.ok, "of": self.of,
                "out": {str(z): [[round(float(x), 1), round(float(y), 1)] for x, y in p] for z, p in self.out.items()},
                **{k: list(getattr(self, k)) for k in ("same", "apart", "bright") if getattr(self, k)}}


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

def changes(before, now, names):
    """How the list `now` differs from `before`, for the user: "3 deleted, 9 kept", or with several channels' cells changed
    "TH: 3 deleted; DAT: 1 added" (a cell labelled in two channels is one in each); "" if it doesn't. names: the channels'."""
    old, new = {c.id: c for c in before or []}, {c.id: c for c in now or []}
    counts = {}

    def add(ch, what):
        of = counts.setdefault(ch, dict.fromkeys(("found", "added", "deleted", "kept", "edited"), 0))
        of[what] += 1
    for id, c in new.items():
        was = old.get(id)
        if was is None or was.ch != c.ch:
            add(c.ch, "found" if c.src == AUTO else "added")
        elif was is not c:
            shape = c.z != was.z or c.out.keys() != was.out.keys() or any(not np.array_equal(p, was.out[z]) for z, p in c.out.items())
            if c.ok and not was.ok and not shape and (c.same, c.apart) == (was.same, was.apart):
                add(c.ch, "kept")
            elif shape or any(getattr(c, k) != getattr(was, k) for k in ("src", "edited", "ok", "same", "apart", "bright")):
                add(c.ch, "edited")
    for id, c in old.items():
        if id not in new or new[id].ch != c.ch:
            add(c.ch, "deleted")
    texts = {ch: ", ".join(f"{n:,} {what}" for what, n in of.items() if n) for ch, of in sorted(counts.items())}
    if len(texts) == 1:
        return next(iter(texts.values()))
    return "; ".join(f"{names[ch] if ch < len(names) else f'channel {ch + 1}'}: {text}" for ch, text in texts.items())


def next_id(cells):
    # (never one a cell still names, though that cell is gone: it would be taken for it)
    return max((i for c in cells for i in (c.id, *c.same, *c.apart)), default=0) + 1


def merge(cells, id):
    """One cell of several: in each plane, the outline around all of theirs."""
    out = {z: hull(np.concatenate([c.out[z] for c in cells if z in c.out])) for z in sorted({z for c in cells for z in c.out})}
    first = max(cells, key=lambda c: polygon_area(c.out[c.z]))
    return first.changed(id=id, out=out, edited=True, ok=True, bright=(), same={i for c in cells for i in c.same},
                         apart={i for c in cells for i in c.apart})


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
    return [cell.changed(id=id + k, out=part, edited=True, ok=True, same=(), apart=(), bright=()) for k, part in enumerate(parts)]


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


# ---- the same cell in several channels -------------------------------------------------------------------------------------------

SAME_CELL = 0.5          # outlines in two channels are of one cell if this much of the smaller one is inside the other
GRID = 24                # (outlines are compared drawn about this many pixels across)


def shared(a, b):
    """How much two cells of different channels overlap: (the part of the smaller one that is in the other, intersection over union), in up
    to three planes that both were found in; or, if there are none, in the two nearest planes, if at most two apart."""
    planes = sorted(set(a.out) & set(b.out), key=lambda z: abs(z - a.z) + abs(z - b.z))[:3]
    pairs = [(z, z) for z in planes]
    if not pairs:
        za, zb = min(((p, q) for p in a.out for q in b.out), key=lambda t: abs(t[0] - t[1]))
        if abs(za - zb) > 2:
            return 0.0, 0.0
        pairs = [(za, zb)]
    both = size_a = size_b = 0
    for za, zb in pairs:
        p, q = a.out[za], b.out[zb]
        corner, far = np.minimum(p.min(axis=0), q.min(axis=0)), np.maximum(p.max(axis=0), q.max(axis=0))
        k = GRID / max(float((far - corner).max()), 1.0)
        drawn = []
        for line in (p, q):
            im = Image.new("L", (GRID + 1, GRID + 1))
            ImageDraw.Draw(im).polygon([tuple(v) for v in ((line - corner) * k).tolist()], fill=1, outline=1)
            drawn.append(np.asarray(im))
        both, size_a, size_b = both + int((drawn[0] & drawn[1]).sum()), size_a + int(drawn[0].sum()), size_b + int(drawn[1].sum())
    return both / max(min(size_a, size_b), 1), both / max(size_a + size_b - both, 1)


def match(cells, chs, seen=None):
    """The cells of channels chs, each once, whichever of them it is labelled in: a list of groups, each a list of one cell per channel, in
    the order of chs. Cells that overlap enough (see shared) are one, those that overlap best first; what the user said (Cell.same and
    apart) goes first. seen: a dict that keeps what was measured from one call to the next."""
    cells = [c for c in cells if c.ch in chs]
    if len(chs) < 2:
        return [[c] for c in cells]
    by_id, group = {c.id: c for c in cells}, {c.id: [c] for c in cells}

    def join(a, b, forced=False):
        g, h = group[a.id], group[b.id]
        if g is h or {c.ch for c in g} & {c.ch for c in h}:
            return
        if not forced and any(x.id in y.apart or y.id in x.apart for x in g for y in h):
            return
        g += h
        for c in h:
            group[c.id] = g
    for c in cells:
        for i in c.same:
            if i in by_id:
                join(c, by_id[i], True)
    size, grid, pairs, measured = 100, {}, [], {}
    spots = {c.id: (np.concatenate([p.min(axis=0) for p in c.out.values()]).reshape(-1, 2).min(axis=0),
                    np.concatenate([p.max(axis=0) for p in c.out.values()]).reshape(-1, 2).max(axis=0)) for c in cells}
    for c in cells:
        (x0, y0), (x1, y1) = spots[c.id]
        near = {}
        for i in range(int(x0 // size), int(x1 // size) + 1):
            for j in range(int(y0 // size), int(y1 // size) + 1):
                box = grid.setdefault((i, j), [])
                near.update((o.id, o) for o in box if o.ch != c.ch)
                box.append(c)
        for o in near.values():
            (ox0, oy0), (ox1, oy1) = spots[o.id]
            if ox0 < x1 and x0 < ox1 and oy0 < y1 and y0 < oy1:
                key = (o, c)
                value = measured[key] = (seen or {}).get(key) or shared(o, c)
                if value[0] >= SAME_CELL:
                    pairs.append((value[1], o.id, c.id))
    for _, a, b in sorted(pairs, reverse=True):
        join(by_id[a], by_id[b])
    if seen is not None:
        seen.clear()
        seen.update(measured)
    out, done = [], set()
    for c in cells:
        g = group[c.id]
        if id(g) not in done:
            done.add(id(g))
            g.sort(key=lambda c: chs.index(c.ch))
            out.append(g)
    return out


def unsure(group, chs, min_planes):
    """Whether a cell (see match) is to be checked by eye, and hasn't been: found in fewer planes than asked for (or than were searched, if
    fewer), or bright in a channel of chs that it was not found in."""
    if any(c.ok for c in group):
        return False
    planes = {z for c in group for z in c.out}
    few = not any(c.by_hand for c in group) and len(planes) < min(min_planes, max(c.of for c in group))
    return few or bool(missed(group, chs))


def missed(group, chs):
    """The channels of chs that a cell was not found in, but is bright in."""
    return [ch for ch in chs if ch not in {c.ch for c in group} and any(ch in c.bright for c in group)]


BRIGHT = 0.5             # ... as this much of the brightness (above the surroundings) usual for the cells found in that channel


def _contrast(c, ch, read_box, width, height):
    """How much brighter channel ch is inside cell c than just around it, in the plane the cell is sharpest in; None at the image's edge."""
    p = c.out[c.z]
    middle = np.array(c.center, np.float32)
    x0, y0, wide = inside(middle + (p - middle) * 1.8, width, height)
    if not wide.any():
        return None
    a = np.asarray(read_box(c.z, ch, x0, y0, x0 + wide.shape[1], y0 + wide.shape[0]), float)

    def part(scale):
        px, py, m = inside(middle + (p - middle) * scale, width, height)
        full = np.zeros(wide.shape, bool)
        full[py - y0:py - y0 + m.shape[0], px - x0:px - x0 + m.shape[1]] = m
        return full
    cell, ring = part(1.0), wide & ~part(1.25)
    return float(a[cell].mean() - np.median(a[ring])) if cell.any() and ring.any() else None


def bright_elsewhere(groups, chs, read_box, width, height, progress=None):
    """For each cell not found in all of chs: the channels it is bright in all the same ({id: channels}, for the cells of those groups):
    detection may have missed it there. Judged against the cells that were found in that channel, if there are at least 5."""
    found = {ch: [c for g in groups for c in g if c.ch == ch] for ch in chs}
    jobs = [(c, c.ch, None) for ch in chs for c in found[ch][::max(1, len(found[ch]) // 200)]]
    jobs += [(g[0], ch, k) for k, g in enumerate(groups) for ch in chs if ch not in {c.ch for c in g}]
    usual, values = {ch: [] for ch in chs}, []
    for n, (c, ch, k) in enumerate(sorted(jobs, key=lambda j: (j[0].z, j[1]))):     # (plane by plane: a compressed one is decoded once)
        if progress is not None:
            progress(n, len(jobs))
        v = _contrast(c, ch, read_box, width, height)
        if v is not None:
            usual[ch].append(v) if k is None else values.append((k, ch, v))
    out = {c.id: () for g in groups for c in g}
    for k, ch, v in values:
        if len(usual[ch]) >= 5 and v >= BRIGHT * max(float(np.median(usual[ch])), 1.0):
            for c in groups[k]:
                out[c.id] += (ch,)
    return out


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
        safe_replace.replace(tmp, path)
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


def write_csv(path, cells, entry, chs, groups, min_planes, read_box, progress=None):
    """A row per cell: where and how large it is, and every channel's mean brightness inside its outline, all in the plane it is sharpest
    in. chs, groups: the channels compared (see match), if more than one: two columns more, a number that a cell's rows in the different
    channels share, and the channels it is labelled in. read_box(z, c, x0, y0, x1, y1): that part of a plane. progress(done, of) may raise, to stop."""
    um = entry.pixel_um
    names = [c.name for c in entry.channels]
    head = ["cell", "found in", "x (px)", "y (px)"] + (["x (um)", "y (um)", "area (um2)", "diameter (um)"] if um else ["area (px)"]) + [
        "plane", "planes", "origin", "status"] + ["same cell", "labelled in"] * (len(chs) > 1) + [f"mean {n}" for n in names]
    rows, mine = {}, {c.id: g for g in groups for c in g}
    for k, c in enumerate(sorted(cells, key=lambda c: c.z)):         # (plane by plane: a compressed one is decoded once)
        if progress is not None:
            progress(k, len(cells))
        p = c.out[c.z]
        (x, y), area, g = c.center, polygon_area(p), mine.get(c.id, [c])
        x0, y0, m = inside(p, entry.width, entry.height)
        means = [float(read_box(c.z, i, x0, y0, x0 + m.shape[1], y0 + m.shape[0])[m].mean()) if m.any() else "" for i in range(len(names))]
        rows[c.id] = [c.id, names[c.ch] if c.ch < len(names) else c.ch, round(x, 1), round(y, 1)] + (
            [round(x * um, 2), round(y * um, 2), round(area * um * um, 2), round(2 * np.sqrt(area / np.pi) * um, 2)] if um else [round(area, 1)]) + [
            c.z + 1, len(c.out), c.src + (", edited" if c.edited else ""), "to check" if unsure(g, chs, min_planes) else "checked" if any(o.ok for o in g) else ""] + (
            [] if len(chs) < 2 else [min(o.id for o in g), " + ".join(names[o.ch] for o in g)] if c.id in mine else ["", ""]) + [
            m if m == "" else round(m, 1) for m in means]
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", newline="", encoding="utf-8-sig") as f:      # (with a BOM: Excel reads names in it right)
            w = csv.writer(f)
            w.writerow(head)
            w.writerows(rows[c.id] for c in cells)
        safe_replace.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)

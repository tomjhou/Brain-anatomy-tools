"""Where each section of a .jpx stack came from, for the XLEF viewer: what is marked on a source image (a LAS X image, a scene of a .czi) put
where it is in the stack (see XlefViewer.load_source_annotations), or back (send_annotations). Only works for stacks the Section Assembler wrote: they record each
section's source image and how it was moved (FileConverters/neuroinfo_stack.stack_json, Section.effective and piece_effective: the same sums
are here, as that module can't be imported by the viewer). Nothing here reads a picture.

  - The stack's um: x = column * pixel size, y = -row * pixel size, from the middle of the first pixel. A source image's "um" are its columns
    and rows times the STACK's pixel size (one source pixel is one stack pixel, whatever size each says), or of its copy at 1/source_reduction.
  - Here, pixels are measured from the image's top left corner (the middle of the first pixel is at 0.5), as the viewer's annotations are."""
import json
import math
import os
import re

import numpy as np

FLIP_X = np.diag([-1.0, 1.0])


def _rot(deg):
    a = math.radians(deg)
    return np.array([[math.cos(a), -math.sin(a)], [math.sin(a), math.cos(a)]])


def inside(points, p):
    """Whether p is inside the closed outline."""
    a, b = np.asarray(points, float), np.roll(np.asarray(points, float), -1, axis=0)
    cross = (a[:, 1] > p[1]) != (b[:, 1] > p[1])
    a, b = a[cross], b[cross]
    return bool((p[0] < a[:, 0] + (p[1] - a[:, 1]) * (b[:, 0] - a[:, 0]) / (b[:, 1] - a[:, 1])).sum() % 2)


def _distance(points, p):
    """From p to the nearest corner of the outline."""
    return float(np.hypot(*(np.asarray(points, float) - p).T).min()) if len(points) else math.inf


class Section:
    """One section: frame (its codestream), name, source (the file, "" if it has none), and its moves."""
    def __init__(self, d, number, doc, folder):
        self.number, self.name = number, str(d.get("name") or "")
        self.frame = d["frame"] if isinstance(d.get("frame"), int) and d["frame"] >= 0 else number - 1
        self.recorded = str(d.get("source_absolute") or "")
        self.source = "" if d.get("placeholder") else _find(folder, self.name, str(d.get("source_relative") or ""), self.recorded)
        self.um, self.n = float(doc["pixel_um"]), max(int(doc.get("source_reduction") or 1), 1)
        self.origin = tuple(float(v) for v in d["czi_origin"]) if d.get("czi_origin") else (0.0, 0.0)
        self.outline = np.array(d.get("case_points") or [], float).reshape(-1, 2)
        R, t = np.array(d["base_R"], float), np.array(d["base_t"], float)
        pivot = d.get("pivot_src")
        pivot = np.array(pivot, float) if pivot is not None else self.outline.mean(axis=0) if len(self.outline) else np.zeros(2)
        e = d.get("edit") or {}
        E = _rot(float(e.get("rotation_deg", 0))) @ (FLIP_X if e.get("flip") else np.eye(2))
        c = R @ pivot + t
        self.R, self.t = E @ R, c + E @ (t - c) + (float(e.get("dx_um", 0)), float(e.get("dy_um", 0)))
        self.pieces = []                                          # (outline, R, t, hidden), those moved or hidden
        for p in d.get("pieces") or []:
            turn, move, hidden = float(p.get("rotation_deg", 0)), (float(p.get("dx_um", 0)), float(p.get("dy_um", 0))), bool(p.get("hidden"))
            if p.get("pivot_src") is not None and (hidden or abs(turn) > 1e-9 or abs(move[0]) > 1e-9 or abs(move[1]) > 1e-9):
                E, c = _rot(turn), self.R @ np.array(p["pivot_src"], float) + self.t
                self.pieces.append((np.array(p["points"], float).reshape(-1, 2), E @ self.R, c + E @ (self.t - c) + move, hidden))

    def _um(self, p):
        """A point of the source (pixels from its corner; of a .czi: of the slide's grid) in the source's um."""
        col, row = ((p[k] - self.origin[k]) / self.n - 0.5 for k in (0, 1))
        return np.array([col * self.um, -row * self.um])

    def holds(self, p):
        return len(self.outline) >= 3 and inside(self.outline, self._um(p))

    def far(self, p):
        return _distance(self.outline, self._um(p))

    def move(self, p):
        """What moves something of the source whose middle is at p: (M, v) with M @ point + v its place on the section's canvas (pixels from
        the corner, both); None if it is on a piece that was hidden."""
        R, t = self.R, self.t
        for outline, Rp, tp, hidden in reversed(self.pieces):     # (the last one lies on top)
            if len(outline) >= 3 and inside(outline, self._um(p)):
                if hidden:
                    return None
                R, t = Rp, tp
                break
        return self._on_canvas(R, t)

    def back(self, p):
        """The other way, for something on the section's canvas whose middle is at p: (M, v) with M @ point + v its place on the source. None where
        no tissue of the section is: a piece that was there was moved away or hidden."""
        for R, t in [(Rp, tp) for _, Rp, tp, hidden in reversed(self.pieces) if not hidden] + [(self.R, self.t)]:
            M, v = self._on_canvas(R, t)
            I = np.linalg.inv(M)
            got = self.move(I @ (np.asarray(p, float) - v))
            if got is not None and np.allclose(got[0], M) and np.allclose(got[1], v):     # (what is there did come this way)
                return I, -I @ v
        return None

    def _on_canvas(self, R, t):
        """The source's um -> the stack's um, as pixels -> pixels."""
        Y = np.diag([1.0, -1.0])                                  # (rows go down, um up)
        M = Y @ R @ Y / self.n
        return M, 0.5 + Y @ t / self.um - M @ np.array(self.origin) - Y @ R @ Y @ (0.5, 0.5)

    def fits(self, width, height):
        """Whether its outline is inside a source image of this size (if not, it isn't its source)."""
        if not len(self.outline):
            return True
        px = np.column_stack([self.outline[:, 0], -self.outline[:, 1]]) / self.um * self.n
        return bool((px > (-0.01 * width, -0.01 * height)).all() and (px < (1.01 * width, 1.01 * height)).all())


def _find(folder, name, relative, absolute):
    """The source file, where it was or beside the stack; "" if it isn't there. (As neuroinfo_stack.resolve_source, less its guesses.)"""
    for c in ([os.path.join(folder, relative)] if relative else []) + ([absolute] if absolute else []) + ([os.path.join(folder, name)] if name else []):
        if os.path.isfile(c):
            return os.path.normpath(c)
    return ""


def sections(stack):
    """The stack's (jpx_reader.Stack) sections as Section; None if it doesn't say where they came from."""
    if not stack.aligner:
        return None
    try:
        doc = json.loads(stack.aligner.decode("utf-8"))
        folder = os.path.dirname(os.path.abspath(stack.path))
        return [Section(d, k, doc, folder) for k, d in enumerate(doc["sections"], 1)]
    except (ValueError, KeyError, TypeError, AttributeError):
        return None


def owner(those, p):
    """Which of `those` sections, all made from the same image, something at p of it is on: the one whose outline it is in, else the nearest."""
    return those[0] if len(those) == 1 else next((s for s in those if s.holds(p)), None) or min(those, key=lambda s: s.far(p))


def _plain(text):
    return re.sub(r"[^a-z0-9]+", "", text.lower())


def match(those, images):
    """{section: image} by name, for sections whose source is another copy of these images (a .jp2 made from them; the .xlef moved, ...).
    images: [(image, its name, its folder's name, width, height)]. Only those that only one image can be."""
    out = {}
    for s in those:
        path = (s.source or s.recorded or s.name).replace("\\", "/")
        stems = {_plain(os.path.splitext(os.path.basename(v.replace("\\", "/")))[0]) for v in (path, s.name) if v} - {""}
        parts = {_plain(v) for v in path.split("/")[:-1]}
        found = [(im, _plain(folder)) for im, name, folder, w, h in images
                 if {_plain(name), _plain(folder + name)} & stems and s.fits(w, h)]
        if len(found) > 1:
            found = [f for f in found if f[1] in parts] or found
        if len(found) == 1:
            out[s] = found[0][0]
    return out

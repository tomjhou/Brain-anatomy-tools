"""stack_view: a z-stack in a window of its own (the xlef viewer's "Z-stack view..."), in two modes.

Slices: the plane at the chosen depth, with a side view along each edge: on the right the stack cut through the chosen point from top to
bottom (y against z), below it cut from left to right (x against z), each as deep as the stack is in micrometres (planes further apart
than pixels are stretched). Click or drag in any of the three to move the point; the wheel moves through the planes. They can show the
images, the 3D view's surfaces (below) cut through there, solid, or the images with those surfaces outlined.

3D: the whole stack, see-through, turned with the mouse (drag), the wheel zooming, in perspective (nearer parts larger). Drawn here (no graphics card needed): rays cast
through a copy of the stack of at most VOLUME_3D voxels a side, compiled with numba when it is installed (several pictures a second),
else with numpy (slower). While the mouse moves, a coarser picture; a sharper one once it stops. Two ways of drawing it:
    translucent        each voxel as bright as it is and as opaque as it is bright: brighter structures hide what is behind them
    surfaces           solid: each channel's surface where it gets brighter than its threshold (a slider each), in a copy blurred by
                       Smoothing; shaded by the surface's slant, lit from the eye. Where a surface is cut by the stack's edge, flat.

Sharpen: per channel an unsharp mask (the plane plus Amount times its detail, the plane less a Gaussian blur of Radius um), each
plane on its own (x and y; z is left as it is, as ImageJ's Unsharp Mask does a stack), made in the background into a copy of that
channel; everything (the slices, the 3D view, surfaces, Analysis) then uses the sharpened copy.

Its settings (all but the viewer's levels: channels shown, Brightness, the mode and drawing, Sharpen, Surface levels, Range, the
point, the 3D view's turn and zoom, which groups are open, the distances window's choices) are saved as they change, in a
"<name>.project3d" file next to the .xlef (JSON, one entry per image in it), and put back when the image's z-stack view opens again.

The window is given what it needs from the viewer (how to read a plane, its colour maps), so that it does not import the viewer.
The stack is read once, whole, into memory (STACK_BUDGET bytes at most: a bigger one is shrunk in x and y as it is read)."""

import json
import math
import os
import threading
import time
import tkinter as tk
from tkinter import font as tkfont
from tkinter import ttk

import numpy as np
from PIL import Image, ImageTk

try:
    import numba
except ImportError:                 # (installed with the ABC atlas browser's packages; without it, numpy draws the 3D view, slower)
    numba = None

STACK_BUDGET = 1.0e9      # bytes of the stack (16-bit) kept in memory; a bigger one is binned in x and y as it is read
VOLUME_3D = 256           # longest side (x or y) of the copy the 3D view is drawn from, in voxels
FOV = 40                  # the perspective view's angle (degrees) across the stack's bounding sphere, unzoomed
PREVIEW_SCALE = 0.5       # the 3D picture's size while the mouse moves, of the full one
SETTLE_MS = 120           # the sharper 3D picture is drawn this long after the mouse stops
CROSS = "#ffd040"         # the chosen point's lines
BOX = "#808080"           # the 3D view's outline of the stack
SELECTED = (1.0, 0.82, 0.25)   # surfaces: the colour of selected pieces (clicked in the slices), in both views
BRICK = 8                # surfaces: rays skip through blocks of this many voxels a side where no channel reaches its threshold
BG = "#000000"
MAX_RANGE = 10            # slices: the most planes either side that Range shows faintly over the plane
SHARPEN_AMOUNT = (0.0, 5.0, 1.0)      # Sharpen: Amount slider (from, to, start): how much of the detail (image less its blur) is added
SHARPEN_RADIUS = (0.2, 10.0, 1.0)     # ... Radius slider, um: the blur's Gaussian sigma (detail finer than this is boosted)
NEAR_ALPHA = 0.5          # ... the nearest one's strength (screen blend); farther ones fall off in steps to 0 past the range
SAVE_MS = 1500            # settings are saved to the .project3d file this long after the last change
PROJECT3D = ".project3d"


def project3d_path(source):
    """The settings file of the z-stack views of the images in `source` (an .xlef, .lif or .vsi): beside it, the same name."""
    return os.path.splitext(source)[0] + PROJECT3D if source else None


def read_project3d(path):
    """The settings file as a dict ({"version", "stacks": {image name: settings}}); empty if it isn't there or can't be read."""
    try:
        with open(path, encoding="utf-8") as f:
            doc = json.load(f)
        return doc if isinstance(doc, dict) and isinstance(doc.get("stacks"), dict) else {}
    except (OSError, ValueError):
        return {}


def write_project3d(path, name, settings):
    """Image `name`'s settings into the file (the other images' as they are there now), written whole and then swapped in."""
    doc = read_project3d(path) or {"version": 1, "stacks": {}}
    doc["stacks"][name] = settings
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(doc, f, indent=1)
    os.replace(tmp, path)


# ------------------------------------------------------------------------------------------------------------------------------ data

class StackData:
    """The stack of an ImageEntry, read into memory: vol[c, z, y, x] (uint16), binned by `bin` in x and y when it would be bigger than
    STACK_BUDGET. px_um, z_um: the size of a (binned) pixel and the step between planes (z_um None if the metadata doesn't say)."""

    def __init__(self, entry, read_plane):
        self.entry, self.read_plane = entry, read_plane
        nc, nz, w, h = len(entry.channels), entry.nz, entry.width, entry.height
        self.bin = max(1, math.ceil(math.sqrt(nc * nz * w * h * 2 / STACK_BUDGET)))
        self.w, self.h = w // self.bin, h // self.bin
        self.vol = np.zeros((nc, nz, self.h, self.w), np.uint16)
        self.px_um = (entry.pixel_um or 1.0) * self.bin
        self.z_um = getattr(entry, "z_um", None)
        self.loaded = 0                 # planes read so far
        self.total = nc * nz
        self.error = None
        self.cancel = threading.Event()

    @property
    def z_ratio(self):
        """How many (binned) pixels one step between planes is: the side views' stretch in z (1 when the step is not known)."""
        return self.z_um / self.px_um if self.z_um and self.px_um else 1.0

    def load(self):
        """Read every plane (in a thread: see StackWindow). Stops when cancel is set; an error is kept in self.error."""
        b = self.bin
        try:
            for z in range(self.entry.nz):
                for c in range(len(self.entry.channels)):
                    if self.cancel.is_set():
                        return
                    a = np.asarray(self.read_plane(self.entry, z, c))
                    if a.ndim == 3:                         # (a colour plane: its first sample)
                        a = a[..., 0]
                    a = a[:self.h * b, :self.w * b]
                    if b > 1:
                        a = a.reshape(self.h, b, self.w, b).mean(axis=(1, 3))
                    self.vol[c, z] = np.clip(a, 0, 65535).astype(np.uint16) if a.dtype != np.uint16 else a
                    self.loaded += 1
        except Exception as e:
            self.error = e


def volume_8bit(vol, levels, side=VOLUME_3D):
    """The 3D view's copy: (nc, nz, h, w) uint8, each channel through its black/white levels (lo, hi; None: off, all 0), binned in x
    and y to at most `side`. vol: (nc, nz, h, w), or a list of the channels' (nz, h, w). Returns (copy, the binning)."""
    nc = len(vol)
    nz, h, w = vol[0].shape
    b = max(1, math.ceil(max(w, h) / side))
    h2, w2 = h // b, w // b
    out = np.zeros((nc, nz, h2, w2), np.uint8)
    for c in range(nc):
        if levels[c] is None:
            continue
        lo, hi = levels[c]
        hi = max(hi, lo + 1)
        for z in range(nz):
            a = vol[c][z, :h2 * b, :w2 * b].astype(np.float32)
            if b > 1:
                a = a.reshape(h2, b, w2, b).mean(axis=(1, 3))
            out[c, z] = np.clip((a - lo) * (255.0 / (hi - lo)), 0, 255).astype(np.uint8)
    return out, b


# --------------------------------------------------------------------------------------------------------------------------- 3D rays

def _camera(rot, shape, spacing, out_w, out_h, zoom, perspective=False):
    """The rays of the 3D picture, one per pixel (column j, row i): it starts at origin + j * du + i * dv (voxel coordinates x, y, z) and
    goes along dir0 + j * ddu + i * ddv (um, not normalised), in steps of step_um, at most `steps`. The stack is centred, seen along the
    view's z (into the screen) after `rot` (3 x 3, world -> view). spacing: (x, y, z) size of a voxel in um. Without perspective the rays
    are parallel (each its own start); with it they all start at the eye, FOV degrees across the stack's bounding sphere at zoom 1.
    Returns (origin, du, dv, dir0, ddu, ddv, to_vox, steps, step_um, project): project(points um, relative to the stack's centre,
    (n, 3)) -> picture (column, row), for the outline."""
    nz, h, w = shape
    sx, sy, sz = spacing
    half = np.array([(w - 1) * sx, (h - 1) * sy, (nz - 1) * sz]) / 2
    r = float(np.linalg.norm(half)) or 1.0                  # (the bounding sphere's radius, um)
    inv = rot.T                                             # view -> world
    to_vox = np.array([1 / sx, 1 / sy, 1 / sz])
    right, down, ahead = inv[:, 0], inv[:, 1], inv[:, 2]
    cx, cy = out_w / 2, out_h / 2
    step_um = min(sx, sy, sz) * 0.8
    if perspective:
        dist = r / math.sin(math.radians(FOV / 2))          # (the eye from the centre: the sphere just fits the view at zoom 1)
        f = zoom * min(cx, cy) / math.tan(math.radians(FOV / 2))   # (picture pixels per unit of tangent)
        eye = half - ahead * dist
        origin, du, dv = eye * to_vox, np.zeros(3), np.zeros(3)
        dir0, ddu, ddv = ahead - right * cx / f - down * cy / f, right / f, down / f
        steps = int((dist + r) / step_um) + 2

        def project(p):
            v = p @ rot.T
            depth = np.maximum(v[:, 2] + dist, 1e-6)
            return np.stack([cx + f * v[:, 0] / depth, cy + f * v[:, 1] / depth], axis=1)
    else:
        ppu = zoom * min(cx, cy) / r                        # (picture pixels per um)
        corner = -right * cx / ppu - down * cy / ppu - ahead * r
        origin, du, dv = (corner + half) * to_vox, right / ppu * to_vox, down / ppu * to_vox
        dir0, ddu, ddv = ahead.copy(), np.zeros(3), np.zeros(3)
        steps = int(2 * r / step_um) + 2

        def project(p):
            v = p @ rot.T
            return np.stack([cx + ppu * v[:, 0], cy + ppu * v[:, 1]], axis=1)
    return origin, du, dv, dir0, ddu, ddv, to_vox, steps, step_um, project


def _render_numpy(vol, colors, cam, out_w, out_h, mode, density):
    """As _render_numba, with numpy: every ray at once, a step at a time (nearest voxel)."""
    origin, du, dv, dir0, ddu, ddv, to_vox, steps, step_um, _ = cam
    nc, nz, h, w = vol.shape
    jj, ii = np.meshgrid(np.arange(out_w, dtype=np.float64), np.arange(out_h, dtype=np.float64))
    p = origin[None, None, :] + jj[..., None] * du + ii[..., None] * dv
    d = dir0[None, None, :] + jj[..., None] * ddu + ii[..., None] * ddv
    dt = d / np.linalg.norm(d, axis=2, keepdims=True) * step_um * to_vox
    acc = np.zeros((out_h, out_w, 3), np.float32)
    trans = np.ones((out_h, out_w), np.float32)
    best = np.zeros((nc, out_h, out_w), np.float32)
    flat = vol.reshape(nc, -1)
    for _ in range(steps):
        xi, yi, zi = (np.rint(p[..., 0]).astype(np.int32), np.rint(p[..., 1]).astype(np.int32), np.rint(p[..., 2]).astype(np.int32))
        inside = (xi >= 0) & (xi < w) & (yi >= 0) & (yi < h) & (zi >= 0) & (zi < nz)
        if inside.any():
            idx = (np.clip(zi, 0, nz - 1) * h + np.clip(yi, 0, h - 1)) * w + np.clip(xi, 0, w - 1)
            s = flat[:, idx].astype(np.float32) / 255 * inside
            if mode == 0:
                emit = np.tensordot(s, colors, axes=([0], [0]))
                alpha = 1 - np.exp(-density * s.sum(axis=0) * step_um)
                acc += (trans * alpha)[..., None] * emit
                trans *= 1 - alpha
            else:
                np.maximum(best, s, out=best)
        p += dt
    if mode != 0:
        acc = np.tensordot(best, colors, axes=([0], [0]))
    return np.clip(acc * 255, 0, 255).astype(np.uint8)


if numba is not None:
    @numba.njit(parallel=True, fastmath=True, cache=True, nogil=True)
    def _render_numba(vol, colors, origin, du, dv, dir0, ddu, ddv, to_vox, steps, out_w, out_h, mode, density, step_um, smooth):
        """The 3D picture (out_h, out_w, 3) uint8: a ray per pixel through vol (nc, nz, h, w uint8), as _camera gives them. mode 0:
        translucent (front to back: a sample's colour is its channels' colours by their brightness, its opacity
        1 - exp(-density * total brightness * step)); 1: maximum intensity. colors: (nc, 3), 0-1. smooth: trilinear samples, else the
        nearest voxel."""
        nc, nz, h, w = vol.shape
        out = np.zeros((out_h, out_w, 3), np.uint8)
        for i in numba.prange(out_h):
            best = np.zeros(nc, np.float32)
            s = np.zeros(nc, np.float32)
            dt = np.zeros(3)
            for j in range(out_w):
                px = origin[0] + j * du[0] + i * dv[0]
                py = origin[1] + j * du[1] + i * dv[1]
                pz = origin[2] + j * du[2] + i * dv[2]
                ex = dir0[0] + j * ddu[0] + i * ddv[0]
                ey = dir0[1] + j * ddu[1] + i * ddv[1]
                ez = dir0[2] + j * ddu[2] + i * ddv[2]
                n = math.sqrt(ex * ex + ey * ey + ez * ez)
                dt[0] = ex / n * step_um * to_vox[0]
                dt[1] = ey / n * step_um * to_vox[1]
                dt[2] = ez / n * step_um * to_vox[2]
                # (where the ray is inside the stack: the slabs of x, y and z)
                t0, t1 = 0.0, float(steps)
                for a in range(3):
                    p0 = px if a == 0 else (py if a == 1 else pz)
                    d = dt[a]
                    hi = (w if a == 0 else (h if a == 1 else nz)) - 1.0
                    if abs(d) < 1e-12:
                        if p0 < -0.5 or p0 > hi + 0.5:
                            t1 = -1.0
                    else:
                        ta = (-0.5 - p0) / d
                        tb = (hi + 0.5 - p0) / d
                        if ta > tb:
                            ta, tb = tb, ta
                        t0 = max(t0, ta)
                        t1 = min(t1, tb)
                r = g = b = 0.0
                trans = 1.0
                for c in range(nc):
                    best[c] = 0.0
                k = int(math.ceil(t0))
                while k <= t1:
                    x = px + k * dt[0]
                    y = py + k * dt[1]
                    z = pz + k * dt[2]
                    total = 0.0
                    if smooth:
                        x0 = min(max(int(math.floor(x)), 0), w - 1)
                        y0 = min(max(int(math.floor(y)), 0), h - 1)
                        z0 = min(max(int(math.floor(z)), 0), nz - 1)
                        x1, y1, z1 = min(x0 + 1, w - 1), min(y0 + 1, h - 1), min(z0 + 1, nz - 1)
                        fx = min(max(x - x0, 0.0), 1.0)
                        fy = min(max(y - y0, 0.0), 1.0)
                        fz = min(max(z - z0, 0.0), 1.0)
                        for c in range(nc):
                            v = ((vol[c, z0, y0, x0] * (1 - fx) + vol[c, z0, y0, x1] * fx) * (1 - fy)
                                 + (vol[c, z0, y1, x0] * (1 - fx) + vol[c, z0, y1, x1] * fx) * fy) * (1 - fz) \
                                + ((vol[c, z1, y0, x0] * (1 - fx) + vol[c, z1, y0, x1] * fx) * (1 - fy)
                                   + (vol[c, z1, y1, x0] * (1 - fx) + vol[c, z1, y1, x1] * fx) * fy) * fz
                            s[c] = v / 255.0
                            total += s[c]
                    else:
                        xi = min(max(int(x + 0.5), 0), w - 1)
                        yi = min(max(int(y + 0.5), 0), h - 1)
                        zi = min(max(int(z + 0.5), 0), nz - 1)
                        for c in range(nc):
                            s[c] = vol[c, zi, yi, xi] / 255.0
                            total += s[c]
                    if mode == 0:
                        if total > 0:
                            f = trans * (1.0 - math.exp(-density * total * step_um))     # (this sample's opacity, as seen)
                            for c in range(nc):
                                r += f * s[c] * colors[c, 0]
                                g += f * s[c] * colors[c, 1]
                                b += f * s[c] * colors[c, 2]
                            trans *= math.exp(-density * total * step_um)
                            if trans < 0.004:
                                break
                    else:
                        for c in range(nc):
                            if s[c] > best[c]:
                                best[c] = s[c]
                    k += 1
                if mode != 0:
                    for c in range(nc):
                        r += best[c] * colors[c, 0]
                        g += best[c] * colors[c, 1]
                        b += best[c] * colors[c, 2]
                out[i, j, 0] = min(255, int(r * 255))
                out[i, j, 1] = min(255, int(g * 255))
                out[i, j, 2] = min(255, int(b * 255))
        return out


# ------------------------------------------------------------------------------------------------------------------------- surfaces

def smoothed(vol, sigma_um, spacing):
    """vol (nc, nz, h, w uint8) blurred by a Gaussian of sigma_um (the same in um along x, y and z), for smoother surfaces. Without
    scipy, or sigma 0: vol itself."""
    if sigma_um <= 0:
        return vol
    try:
        from scipy import ndimage
    except ImportError:
        return vol
    sx, sy, sz = spacing
    sig = (sigma_um / sz, sigma_um / sy, sigma_um / sx)
    out = np.zeros_like(vol)
    for c in range(vol.shape[0]):
        if vol[c].any():
            out[c] = np.clip(np.rint(ndimage.gaussian_filter(vol[c].astype(np.float32), sig, mode="nearest")), 0, 255)
    return out


def unsharp(stack, amount, radius_px, cancel=None):
    """Sharpen: stack (nz, h, w uint16) through an unsharp mask, each plane on its own: plane + amount * (plane - its Gaussian blur of
    sigma radius_px), clipped to 0-65535. A new array; None if cancel (an Event) is set meanwhile, or without scipy."""
    try:
        from scipy import ndimage
    except ImportError:
        return None
    out = np.empty_like(stack)
    for z in range(stack.shape[0]):
        if cancel is not None and cancel.is_set():
            return None
        a = stack[z].astype(np.float32)
        a += amount * (a - ndimage.gaussian_filter(a, radius_px, mode="nearest"))
        out[z] = np.clip(a + 0.5, 0, 65535).astype(np.uint16)
    return out


def bricks(vol, b=BRICK):
    """Per channel, the brightest voxel of each block of b x b x b and of the next block along each axis (a sample between two voxels
    reads both): (nc, ceil(nz / b), ceil(h / b), ceil(w / b)) uint8. A ray skips a block where no channel reaches its threshold."""
    nc, nz, h, w = vol.shape
    pz, py, px = -nz % b, -h % b, -w % b
    v = np.pad(vol, ((0, 0), (0, pz), (0, py), (0, px)))
    m = v.reshape(nc, (nz + pz) // b, b, (h + py) // b, b, (w + px) // b, b).max(axis=(2, 4, 6))
    for ax in (1, 2, 3):
        a = np.moveaxis(m, ax, 0)
        a[:-1] = np.maximum(a[:-1], a[1:])
    return np.ascontiguousarray(m)


def _shade(color, lam, entry):
    """A surface point's colour: lit from the eye, lam the cosine between the surface and the view (entry: a cut face, flat)."""
    lam = np.where(entry, 0.55, lam)
    return color[None, :] * (0.2 + 0.8 * lam)[:, None] + (0.3 * np.where(entry, 0.0, lam) ** 24)[:, None]


def _surface_numpy(vol, colors, thr, cam, out_w, out_h, sel=None, sel_color=None):
    """As _surface_numba, with numpy: every ray at once, a step at a time (nearest voxel). sel: its marks, or None."""
    origin, du, dv, dir0, ddu, ddv, to_vox, steps, step_um, _ = cam
    nc, nz, h, w = vol.shape
    jj, ii = np.meshgrid(np.arange(out_w, dtype=np.float64), np.arange(out_h, dtype=np.float64))
    p = origin[None, None, :] + jj[..., None] * du + ii[..., None] * dv
    d = dir0[None, None, :] + jj[..., None] * ddu + ii[..., None] * ddv
    u = d / np.linalg.norm(d, axis=2, keepdims=True)
    dt = u * step_um * to_vox
    hit_c = np.full((out_h, out_w), -1, np.int16)
    hit_p = np.zeros((out_h, out_w, 3))
    entry = np.zeros((out_h, out_w), bool)
    seen = np.zeros((out_h, out_w), bool)
    flat = vol.reshape(nc, -1)
    for _ in range(steps):
        xi, yi, zi = (np.rint(p[..., 0]).astype(np.int32), np.rint(p[..., 1]).astype(np.int32), np.rint(p[..., 2]).astype(np.int32))
        inside = (xi >= 0) & (xi < w) & (yi >= 0) & (yi < h) & (zi >= 0) & (zi < nz)
        todo = inside & (hit_c < 0)
        if todo.any():
            idx = (np.clip(zi, 0, nz - 1) * h + np.clip(yi, 0, h - 1)) * w + np.clip(xi, 0, w - 1)
            for c in range(nc):
                if thr[c] > 255:
                    continue
                new = todo & (flat[c, idx] >= thr[c])
                hit_c[new], hit_p[new], entry[new] = c, p[new], ~seen[new]
                todo &= ~new
        seen |= inside
        p += dt
    out = np.zeros((out_h, out_w, 3), np.float32)
    for c in range(nc):
        m = hit_c == c
        if not m.any():
            continue
        q = np.rint(hit_p[m]).astype(np.int64)
        x, y, z = np.clip(q[:, 0], 0, w - 1), np.clip(q[:, 1], 0, h - 1), np.clip(q[:, 2], 0, nz - 1)
        v = vol[c].astype(np.float32)
        g = np.stack([(v[z, y, np.minimum(x + 1, w - 1)] - v[z, y, np.maximum(x - 1, 0)]) * 0.5 * to_vox[0],
                      (v[z, np.minimum(y + 1, h - 1), x] - v[z, np.maximum(y - 1, 0), x]) * 0.5 * to_vox[1],
                      (v[np.minimum(z + 1, nz - 1), y, x] - v[np.maximum(z - 1, 0), y, x]) * 0.5 * to_vox[2]], axis=1)
        gn = np.linalg.norm(g, axis=1)
        lam = np.abs((g * u[m]).sum(axis=1)) / np.maximum(gn, 1e-9)
        out[m] = _shade(colors[c], lam, entry[m] | (gn < 1e-9))
        if sel is not None:                                 # (marks: 1 selected, 2 under the mouse)
            mk = sel[c, z, y, x]
            flat_ = entry[m] | (gn < 1e-9)
            base = np.where((mk & 1)[:, None] > 0, np.asarray(sel_color, np.float32)[None, :], colors[c][None, :])
            base = np.where((mk & 2)[:, None] > 0, base * 0.45 + 0.55, base)
            lam_ = np.where(flat_, 0.55, lam)
            out[m] = base * (0.2 + 0.8 * lam_)[:, None] + (0.3 * np.where(flat_, 0.0, lam_) ** 24)[:, None]
    return np.clip(out * 255, 0, 255).astype(np.uint8)


if numba is not None:
    @numba.njit(fastmath=True, cache=True, nogil=True)
    def _tri(vol, c, x, y, z):
        """Channel c of vol (nc, nz, h, w) at voxel coordinates (x, y, z), trilinear, clamped to the stack."""
        nz, h, w = vol.shape[1], vol.shape[2], vol.shape[3]
        x = min(max(x, 0.0), w - 1.0)
        y = min(max(y, 0.0), h - 1.0)
        z = min(max(z, 0.0), nz - 1.0)
        x0, y0, z0 = int(x), int(y), int(z)
        x1, y1, z1 = min(x0 + 1, w - 1), min(y0 + 1, h - 1), min(z0 + 1, nz - 1)
        fx, fy, fz = x - x0, y - y0, z - z0
        return (((vol[c, z0, y0, x0] * (1 - fx) + vol[c, z0, y0, x1] * fx) * (1 - fy)
                 + (vol[c, z0, y1, x0] * (1 - fx) + vol[c, z0, y1, x1] * fx) * fy) * (1 - fz)
                + ((vol[c, z1, y0, x0] * (1 - fx) + vol[c, z1, y0, x1] * fx) * (1 - fy)
                   + (vol[c, z1, y1, x0] * (1 - fx) + vol[c, z1, y1, x1] * fx) * fy) * fz)

    @numba.njit(fastmath=True, cache=True, nogil=True)
    def _march(vol, brick, thr, px, py, pz, dt, steps, prev):
        """One ray, from voxel coordinates (px, py, pz) in steps of dt (voxels), at most `steps`: where a channel first reaches its
        threshold (thr: per channel, 0-255; above 255 none), placed between the two samples it lies between. Returns (channel, t in
        steps, entry: the ray starts inside, where the stack's edge cuts a surface); channel -1: none. prev: scratch, a float per
        channel. brick: as bricks(vol), to skip blocks that no channel reaches."""
        nc, nz, h, w = vol.shape
        t0, t1 = 0.0, float(steps)
        for a in range(3):
            p0 = px if a == 0 else (py if a == 1 else pz)
            d = dt[a]
            hi = (w if a == 0 else (h if a == 1 else nz)) - 1.0
            if abs(d) < 1e-12:
                if p0 < -0.5 or p0 > hi + 0.5:
                    t1 = -1.0
            else:
                ta = (-0.5 - p0) / d
                tb = (hi + 0.5 - p0) / d
                if ta > tb:
                    ta, tb = tb, ta
                t0 = max(t0, ta)
                t1 = min(t1, tb)
        for c in range(nc):
            prev[c] = -1.0                  # (-1: no sample before, the ray's first; -2: below, in a skipped block, not read)
        k = int(math.ceil(t0))
        while k <= t1:
            x = px + k * dt[0]
            y = py + k * dt[1]
            z = pz + k * dt[2]
            bx = min(max(int(x), 0), w - 1) // BRICK
            by = min(max(int(y), 0), h - 1) // BRICK
            bz = min(max(int(z), 0), nz - 1) // BRICK
            near = False
            for c in range(nc):
                if brick[c, bz, by, bx] >= thr[c]:
                    near = True
            if not near:
                for c in range(nc):
                    prev[c] = -2.0
                k += 1
                continue
            best_t, best_c, best_entry = 1e30, -1, False
            for c in range(nc):
                if thr[c] > 255:
                    continue
                v = _tri(vol, c, x, y, z)
                if v >= thr[c]:
                    p = prev[c]
                    if p == -2.0:
                        p = _tri(vol, c, x - dt[0], y - dt[1], z - dt[2])
                    if p < 0:
                        tt, ent = float(k), True
                    else:
                        tt, ent = k - 1 + ((thr[c] - p) / (v - p) if v > p else 1.0), False
                    if tt < best_t:
                        best_t, best_c, best_entry = tt, c, ent
                prev[c] = v
            if best_c >= 0:
                return best_c, best_t, best_entry
            k += 1
        return -1, 0.0, False

    @numba.njit(parallel=True, fastmath=True, cache=True, nogil=True)
    def _surface_numba(vol, brick, colors, thr, origin, du, dv, dir0, ddu, ddv, to_vox, steps, out_w, out_h, step_um, marks,
                       has_marks, sel_color):
        """The surfaces picture (out_h, out_w, 3) uint8: each ray (as _camera gives them) stops where _march says; the point is that
        channel's colour, as lit from the eye: by the cosine between the brightness gradient there and the ray, with a highlight; flat
        where the stack's edge cuts a surface. has_marks: marks (nc, nz, h, w uint8) per voxel, 1 in a selected piece, 2 in the piece
        under the mouse (3 both): a point between voxels any of which is marked (in its channel) is sel_color if selected, and lighter
        if under the mouse."""
        nc, nz, h, w = vol.shape
        out = np.zeros((out_h, out_w, 3), np.uint8)
        for i in numba.prange(out_h):
            prev = np.zeros(nc)
            dt = np.zeros(3)
            for j in range(out_w):
                px = origin[0] + j * du[0] + i * dv[0]
                py = origin[1] + j * du[1] + i * dv[1]
                pz = origin[2] + j * du[2] + i * dv[2]
                ex = dir0[0] + j * ddu[0] + i * ddv[0]
                ey = dir0[1] + j * ddu[1] + i * ddv[1]
                ez = dir0[2] + j * ddu[2] + i * ddv[2]
                n = math.sqrt(ex * ex + ey * ey + ez * ez)
                ux, uy, uz = ex / n, ey / n, ez / n
                dt[0] = ux * step_um * to_vox[0]
                dt[1] = uy * step_um * to_vox[1]
                dt[2] = uz * step_um * to_vox[2]
                c, hit_t, entry = _march(vol, brick, thr, px, py, pz, dt, steps, prev)
                if c < 0:
                    continue
                lam = 0.55
                x = px + hit_t * dt[0]
                y = py + hit_t * dt[1]
                z = pz + hit_t * dt[2]
                cr, cg, cb = colors[c, 0], colors[c, 1], colors[c, 2]
                if has_marks:
                    x0 = int(min(max(x, 0.0), w - 1.0))
                    y0 = int(min(max(y, 0.0), h - 1.0))
                    z0 = int(min(max(z, 0.0), nz - 1.0))
                    m = 0
                    for zz in (z0, min(z0 + 1, nz - 1)):
                        for yy in (y0, min(y0 + 1, h - 1)):
                            for xx in (x0, min(x0 + 1, w - 1)):
                                m |= marks[c, zz, yy, xx]
                    if m & 1:
                        cr, cg, cb = sel_color[0], sel_color[1], sel_color[2]
                    if m & 2:
                        cr, cg, cb = cr * 0.45 + 0.55, cg * 0.45 + 0.55, cb * 0.45 + 0.55
                if not entry:
                    gx = (_tri(vol, c, x + 1, y, z) - _tri(vol, c, x - 1, y, z)) * 0.5 * to_vox[0]
                    gy = (_tri(vol, c, x, y + 1, z) - _tri(vol, c, x, y - 1, z)) * 0.5 * to_vox[1]
                    gz = (_tri(vol, c, x, y, z + 1) - _tri(vol, c, x, y, z - 1)) * 0.5 * to_vox[2]
                    g = math.sqrt(gx * gx + gy * gy + gz * gz)
                    if g > 1e-9:
                        lam = abs(gx * ux + gy * uy + gz * uz) / g
                    else:
                        entry = True
                shade = 0.2 + 0.8 * lam
                spec = 0.0 if entry else 0.3 * lam ** 24
                out[i, j, 0] = min(255, int((cr * shade + spec) * 255))
                out[i, j, 1] = min(255, int((cg * shade + spec) * 255))
                out[i, j, 2] = min(255, int((cb * shade + spec) * 255))
        return out

    @numba.njit(fastmath=True, cache=True, nogil=True)
    def _pick_numba(vol, brick, thr, p, dt, steps):
        prev = np.zeros(vol.shape[0])
        c, t, _entry = _march(vol, brick, thr, p[0], p[1], p[2], dt, steps, prev)
        return c, p[0] + t * dt[0], p[1] + t * dt[1], p[2] + t * dt[2]


def _camera_on(rot, shape, spacing, out_w, out_h, zoom, perspective, canvas=None):
    """As _camera, for a picture of out_w x out_h that will be stretched to canvas (cw, ch) (a smaller one, drawn while the mouse
    moves): its pixels' rays are those through the same places as the full picture's, so that the two line up exactly. Its pixel j
    covers the canvas from j * cw / out_w to (j + 1) * cw / out_w: its centre is the canvas's pixel (j + 0.5) * cw / out_w - 0.5
    (as PIL stretches). canvas None, or the same size: _camera itself."""
    if canvas is None or tuple(canvas) == (out_w, out_h):
        return _camera(rot, shape, spacing, out_w, out_h, zoom, perspective)
    cw, ch = canvas
    origin, du, dv, dir0, ddu, ddv, to_vox, steps, step_um, project = _camera(rot, shape, spacing, cw, ch, zoom, perspective)
    ax, ay = cw / out_w, ch / out_h
    bx, by = 0.5 * ax - 0.5, 0.5 * ay - 0.5
    return (origin + bx * du + by * dv, du * ax, dv * ay, dir0 + bx * ddu + by * ddv, ddu * ax, ddv * ay, to_vox, steps, step_um,
            project)


def render_surface(vol, brick, colors, thr, rot, spacing, out_w, out_h, zoom=1.0, perspective=True, marks=None, canvas=None):
    """The surfaces picture of vol (as smoothed() gives it), (out_h, out_w, 3) uint8: see _surface_numba. thr: per channel, 0-255.
    marks: None, or (nc, nz, h, w) uint8: 1 selected pieces (drawn SELECTED), 2 the piece under the mouse (lighter). canvas: see
    _camera_on."""
    cam = _camera_on(rot, vol.shape[1:], spacing, out_w, out_h, zoom, perspective, canvas)
    colors = np.ascontiguousarray(colors, np.float32)
    thr = np.ascontiguousarray(thr, np.float32)
    sel_color = np.array(SELECTED, np.float32)
    if numba is not None:
        origin, du, dv, dir0, ddu, ddv, to_vox, steps, step_um, _ = cam
        f8 = lambda a: np.ascontiguousarray(a, np.float64)        # noqa: E731
        return _surface_numba(vol, brick, colors, thr, f8(origin), f8(du), f8(dv), f8(dir0), f8(ddu), f8(ddv), f8(to_vox), steps,
                              out_w, out_h, float(step_um), marks if marks is not None else np.zeros((1, 1, 1, 1), np.uint8),
                              marks is not None, sel_color)
    return _surface_numpy(vol, colors, thr, cam, out_w, out_h, marks, sel_color)


def pick_surface(vol, brick, thr, rot, spacing, out_w, out_h, zoom, sx, sy, perspective=True):
    """The surface point seen at picture pixel (sx, sy) of render_surface(... out_w, out_h, zoom): (channel, (x, y, z) voxel
    coordinates, between voxels) or None."""
    origin, du, dv, dir0, ddu, ddv, to_vox, steps, step_um, _ = _camera(rot, vol.shape[1:], spacing, out_w, out_h, zoom, perspective)
    p = origin + sx * du + sy * dv
    e = dir0 + sx * ddu + sy * ddv
    dt = e / np.linalg.norm(e) * step_um * to_vox
    thr = np.ascontiguousarray(thr, np.float32)
    if numba is not None:
        c, x, y, z = _pick_numba(vol, brick, thr, np.ascontiguousarray(p, np.float64), np.ascontiguousarray(dt, np.float64), steps)
        return None if c < 0 else (int(c), (x, y, z))
    nc, nz, h, w = vol.shape
    for k in range(steps):                  # (without numba: nearest voxels, a step at a time)
        x, y, z = p + k * dt
        xi, yi, zi = int(round(x)), int(round(y)), int(round(z))
        if 0 <= xi < w and 0 <= yi < h and 0 <= zi < nz:
            for c in range(nc):
                if thr[c] <= 255 and vol[c, zi, yi, xi] >= thr[c]:
                    return c, (x, y, z)
    return None


def pieces(mask):
    """The connected pieces of mask (nz, h, w bool), voxels joined through their faces: (labels int32, 0 outside, 1.. each piece;
    each piece's voxel count, by label). None without scipy."""
    try:
        from scipy import ndimage
    except ImportError:
        return None
    labels, _n = ndimage.label(mask)
    return labels, np.bincount(labels.ravel())


def nearest_distances(target_labels, other_mask, spacing, min_voxels=1):
    """Analysis: for each piece of target_labels (nz, h, w int, 0 outside), the gap in um from its nearest point to the nearest point
    of other_mask (nz, h, w bool), voxels taken as boxes of spacing (x, y, z) um: 0 where they touch (share a face, an edge or a
    corner) or overlap, never less. Pieces of fewer than min_voxels voxels are left out. Returns (piece labels, their gaps um, their
    voxel counts), or None without scipy; gaps are inf when other_mask is empty.
    (Each target voxel's nearest other voxel is the nearest by centre (an exact Euclidean distance transform); the gap between the two
    boxes is then, per axis, the steps between them less one, times the voxel's size there.)"""
    try:
        from scipy import ndimage
    except ImportError:
        return None
    sizes = np.bincount(target_labels.ravel())
    ids = np.nonzero(sizes >= max(1, min_voxels))[0]
    ids = ids[ids > 0]
    if not other_mask.any():
        return ids, np.full(len(ids), np.inf), sizes[ids]
    sx, sy, sz = spacing
    where = np.nonzero(np.isin(target_labels, ids))
    if not len(where[0]):
        return ids, np.zeros(0), sizes[ids]
    _d, near = ndimage.distance_transform_edt(~other_mask, sampling=(sz, sy, sx), return_indices=True)
    steps = [np.maximum(np.abs(near[a][where] - where[a]) - 1, 0) * s for a, s in enumerate((sz, sy, sx))]
    del near, _d
    gap = np.sqrt(steps[0] ** 2 + steps[1] ** 2 + steps[2] ** 2)
    lab = target_labels[where]
    best = np.full(int(lab.max()) + 1, np.inf)
    np.minimum.at(best, lab, gap)
    return ids, best[ids], sizes[ids]


def render(vol, colors, rot, spacing, out_w, out_h, zoom=1.0, mode=0, density=1.0, smooth=True, perspective=True, canvas=None):
    """The 3D picture of vol (nc, nz, h, w uint8) seen after rotation `rot` (world -> view), (out_h, out_w, 3) uint8. spacing: a
    voxel's (x, y, z) size in um. mode 0 translucent, 1 maximum intensity. canvas: see _camera_on."""
    cam = _camera_on(rot, vol.shape[1:], spacing, out_w, out_h, zoom, perspective, canvas)
    colors = np.ascontiguousarray(colors, np.float32)
    if numba is not None:
        origin, du, dv, dir0, ddu, ddv, to_vox, steps, step_um, _ = cam
        f8 = lambda a: np.ascontiguousarray(a, np.float64)        # noqa: E731
        return _render_numba(vol, colors, f8(origin), f8(du), f8(dv), f8(dir0), f8(ddu), f8(ddv), f8(to_vox), steps, out_w, out_h,
                             mode, float(density), float(step_um), bool(smooth))
    return _render_numpy(vol, colors, cam, out_w, out_h, mode, density)


def box_lines(rot, shape, spacing, out_w, out_h, zoom=1.0, perspective=True):
    """The stack's outline in the 3D picture: 12 lines ((x0, y0), (x1, y1)) in picture pixels; the first 4 those of plane 1's face."""
    project = _camera(rot, shape, spacing, out_w, out_h, zoom, perspective)[-1]
    nz, h, w = shape
    half = np.array([(w - 1) * spacing[0], (h - 1) * spacing[1], (nz - 1) * spacing[2]]) / 2
    keys = [(x, y, z) for x in (0, 1) for y in (0, 1) for z in (0, 1)]
    pts = project(np.array([[(2 * x - 1), (2 * y - 1), (2 * z - 1)] for x, y, z in keys], float) * half)
    at = {k: tuple(p) for k, p in zip(keys, pts)}
    edges = [((0, 0, 0), (1, 0, 0)), ((1, 0, 0), (1, 1, 0)), ((1, 1, 0), (0, 1, 0)), ((0, 1, 0), (0, 0, 0)),
             ((0, 0, 1), (1, 0, 1)), ((1, 0, 1), (1, 1, 1)), ((1, 1, 1), (0, 1, 1)), ((0, 1, 1), (0, 0, 1)),
             ((0, 0, 0), (0, 0, 1)), ((1, 0, 0), (1, 0, 1)), ((1, 1, 0), (1, 1, 1)), ((0, 1, 0), (0, 1, 1))]
    return [(at[a], at[b]) for a, b in edges]


def turn(rot, dx, dy, speed=0.01):
    """`rot` turned by a mouse drag of (dx, dy) screen pixels: about the screen's vertical axis for dx, its horizontal for dy. The near
    side follows the mouse (dragging right brings the left side forward), as if grabbing the front of the stack."""
    a, b = -dx * speed, dy * speed
    yaw = np.array([[math.cos(a), 0, math.sin(a)], [0, 1, 0], [-math.sin(a), 0, math.cos(a)]])
    pitch = np.array([[1, 0, 0], [0, math.cos(b), -math.sin(b)], [0, math.sin(b), math.cos(b)]])
    return pitch @ yaw @ rot


# ---------------------------------------------------------------------------------------------------------------------------- window

class StackWindow:
    """The window. viewer: what it needs from the xlef viewer: read_plane(entry, z, c), make_luts(channels, settings) and
    composite(arrays, luts) (its 2D drawing), color(lut name) -> (r, g, b) 0-1, and place(window) (on the viewer's monitor).
    settings: per channel {"on", "lo", "hi"}, as the viewer shows it now. z: the plane to start at. source: the .xlef (or .lif, .vsi)
    the image is in: its .project3d file keeps this window's settings (None: not kept)."""

    def __init__(self, parent, entry, settings, z, read_plane, make_luts, composite, color, place, source=None):
        self.entry, self.make_luts, self.composite, self.color = entry, make_luts, composite, color
        self.data = StackData(entry, read_plane)
        self.win = tk.Toplevel(parent)
        self.win.title(f"Z-stack: {entry.name}")
        self.win.geometry(f"1340x820+{parent.winfo_rootx() + 80}+{parent.winfo_rooty() + 60}")
        place(self.win)
        self.win.protocol("WM_DELETE_WINDOW", self.close)
        nc = len(entry.channels)
        self.on = [tk.BooleanVar(value=bool(s["on"])) for s in settings]
        self.levels = [(float(s["lo"]), float(s["hi"])) for s in settings]
        self.gain = tk.DoubleVar(value=0.0)                 # brightness, as a power of 2 (white level / 2 ** gain)
        self.mode = tk.StringVar(value="slices")
        self.style = tk.StringVar(value="translucent")
        self.fine = tk.BooleanVar(value=True)               # 3D: drawn from a copy twice as detailed in x and y (when the stack is that big)
        self.density = tk.DoubleVar(value=0.0)              # translucent: how much light is absorbed, as a power of 2
        self.thresh = [tk.DoubleVar(value=0.5) for _ in range(nc)]   # surfaces: each channel's, of its white level (0-1)
        self.smooth_um = tk.DoubleVar(value=0.5)            # surfaces: the blur (Gaussian sigma, um) before thresholding
        self.surf = None                                    # (surfaces: (key, smoothed copy, its blocks))
        self.slice_show = tk.StringVar(value="images")      # slices: images, surfaces (cut through, solid) or both (images, outlined)
        self.show_images = tk.BooleanVar(value=True)        # (slice_show's two checkboxes)
        self.show_surfaces = tk.BooleanVar(value=False)
        self.sharp_on = [tk.BooleanVar(value=False) for _ in range(nc)]              # Sharpen: per channel, on,
        self.sharp_amount = [tk.DoubleVar(value=SHARPEN_AMOUNT[2]) for _ in range(nc)]   # its Amount
        self.sharp_radius = [tk.DoubleVar(value=SHARPEN_RADIUS[2]) for _ in range(nc)]   # and Radius (um)
        self.sharp = {}                                     # (per channel: (settings, its sharpened copy (nz, h, w) uint16))
        self.sharp_jobs = {}                                # (per channel: (settings, cancel Event) of the copy being made)
        self.near_range = tk.StringVar(value="1")           # slices, Surfaces only: planes either side shown faintly (_near_planes)
        self.labels = {}                                    # (surfaces: per channel (key, its pieces' labels, their sizes))
        self.hover = None                                   # (slices: the piece under the mouse, (channel, label))
        self.selected = []                                  # (selected pieces: (channel, a voxel of it (z, y, x) in the 3D copy))
        self.sel_cache = None                               # (3D: (key, the selected pieces' voxels))
        self.pending_pick = None                            # (slices: a press on a piece, a click if the mouse doesn't move)
        self.press_at = (0, 0)
        self.press_shift = False
        self.point = [entry.width // (2 * self.data.bin), entry.height // (2 * self.data.bin), min(max(z, 0), entry.nz - 1)]
        self.rot = self._start_rotation()
        self.zoom = 1.0
        self.vol8 = None                                    # (the 3D view's copy: made when first needed, again when levels change)
        self.vol8_key = None
        self.luts = None
        self.photo = None
        self.layout = None                                  # slices: where each panel is on the canvas
        self.drag = None
        self.render_gen = 0
        self.settle_job = None
        self.closed = False
        self.analysis = None                                # (the Analysis group's distances window, while open)
        self.analysis_saved = {}                            # (its choices, kept for when it opens again)
        self.project_path = project3d_path(source)
        self.save_job = None
        self.saved_text = None                              # (the settings as last read or written: unchanged ones are not written)
        self.save_error = None
        loaded = self._load_settings()
        self._build(nc)
        self._restore_folds(loaded)
        self.saved_text = json.dumps(self._settings(), sort_keys=True)
        self._watch_settings()
        threading.Thread(target=self.data.load, daemon=True).start()
        self._poll_load()

    # --- the controls

    def _build(self, nc):
        top = self.top_bar = ttk.Frame(self.win, padding=(6, 4))
        top.pack(side=tk.TOP, fill=tk.X)
        for text, value in (("Slices", "slices"), ("3D", "3d")):
            ttk.Radiobutton(top, text=text, value=value, variable=self.mode, command=self._mode_changed).pack(side=tk.LEFT, padx=(0, 6))

        self.sl_bar = ttk.Frame(self.win, padding=(6, 0, 6, 4))
        ttk.Label(self.sl_bar, text="Show").pack(side=tk.LEFT, padx=(0, 6))
        # (both: the images with the surfaces outlined; surfaces alone: cut through, solid; at least one is always on)
        for text, var, other in (("Images", self.show_images, self.show_surfaces), ("Surfaces", self.show_surfaces, self.show_images)):
            ttk.Checkbutton(self.sl_bar, text=text, variable=var,
                            command=lambda var=var, other=other: self._show_changed(var, other)).pack(side=tk.LEFT, padx=(0, 6))
        self.clear_button = ttk.Button(self.sl_bar, text="Clear selection", command=self.clear_selection)
        self.clear_button.pack(side=tk.LEFT, padx=(12, 0))
        ttk.Label(self.sl_bar, text="Click a surface: select it, with all that joins it; Shift+click: several", style="Muted.TLabel").pack(side=tk.LEFT,
                                                                                                               padx=(12, 0))

        self.d3_bar = ttk.Frame(self.win, padding=(6, 0, 6, 4))
        for text, value in (("Translucent", "translucent"), ("Surfaces", "surface")):
            ttk.Radiobutton(self.d3_bar, text=text, value=value, variable=self.style, command=self.redraw).pack(side=tk.LEFT, padx=(0, 6))
        self.density_label = ttk.Label(self.d3_bar, text="Opacity")
        self.density_label.pack(side=tk.LEFT, padx=(8, 0))
        self.density_scale = ttk.Scale(self.d3_bar, from_=-4, to=4, variable=self.density, length=120, command=lambda _v: self.redraw())
        self.density_scale.pack(side=tk.LEFT)
        can_fine = max(self.data.w, self.data.h) > VOLUME_3D
        self.fine_check = ttk.Checkbutton(self.d3_bar, text="Finer detail (slower)" if can_fine else "Finer detail (already full)",
                                          variable=self.fine, command=self._levels_changed, state=tk.NORMAL if can_fine else tk.DISABLED)
        self.fine_check.pack(side=tk.LEFT, padx=(12, 0))
        ttk.Button(self.d3_bar, text="Reset view", command=self.reset_view).pack(side=tk.LEFT, padx=(12, 0))
        ttk.Label(self.d3_bar, text="Drag to turn, wheel to zoom, click to select" +("" if numba is not None else
                  "   (numba is not installed: drawn more slowly)"), style="Muted.TLabel").pack(side=tk.LEFT, padx=(12, 0))

        self.win.update_idletasks()             # (the Slices and 3D rows as tall as each other: switching doesn't resize the picture)
        tall = max(self.sl_bar.winfo_reqheight(), self.d3_bar.winfo_reqheight())
        for bar in (self.sl_bar, self.d3_bar):
            bar.config(height=tall)
            bar.pack_propagate(False)

        self.status = ttk.Label(self.win, text="", anchor=tk.W, padding=(6, 2))
        self.status.pack(side=tk.BOTTOM, fill=tk.X)
        self.progress = ttk.Progressbar(self.win, maximum=max(1, self.data.total))
        self.progress.pack(side=tk.BOTTOM, fill=tk.X, padx=6)
        self._build_panel()
        self.canvas = tk.Canvas(self.win, bg=BG, highlightthickness=0, cursor="crosshair")
        self.canvas.pack(side=tk.TOP, fill=tk.BOTH, expand=True)
        self.canvas.bind("<Configure>", lambda _e: self.redraw())
        self.canvas.bind("<ButtonPress-1>", self._press)
        self.canvas.bind("<B1-Motion>", self._motion)
        self.canvas.bind("<ButtonRelease-1>", self._release)
        self.canvas.bind("<Motion>", self._hover_at)
        self.canvas.bind("<Leave>", lambda _e: self.hover is not None and self._hover_at(_e))
        self.canvas.bind("<MouseWheel>", self._wheel)
        self.win.bind("<Up>", lambda _e: self.step_z(-1))
        self.win.bind("<Down>", lambda _e: self.step_z(1))
        self.win.bind("<Prior>", lambda _e: self.step_z(-1))
        self.win.bind("<Next>", lambda _e: self.step_z(1))

    def _group(self, parent, title):
        """A boxed group in the right-hand panel whose title (with a fold triangle: pointing down open, right closed) opens and
        closes it. Returns the frame its contents go in."""
        box = ttk.Labelframe(parent, padding=(8, 4, 8, 8))
        if not hasattr(self, "bold"):
            self.bold = tkfont.nametofont("TkDefaultFont").copy()
            self.bold.configure(weight="bold")
        head = ttk.Label(box, text="▼ " + title, cursor="hand2", font=self.bold)
        box.configure(labelwidget=head)
        box.pack(side=tk.TOP, fill=tk.X, pady=(0, 8))
        body = ttk.Frame(box)
        body.pack(fill=tk.X)
        spacer = ttk.Frame(box, height=1)                   # (closed, the box keeps a sliver below its title)

        def fold(_e=None):
            if body.winfo_manager():
                body.pack_forget()
                spacer.pack(fill=tk.X)
                head.config(text="▶ " + title)
            else:
                spacer.pack_forget()
                body.pack(fill=tk.X)
                head.config(text="▼ " + title)
        head.bind("<Button-1>", fold)
        head.bind("<ButtonRelease-1>", lambda _e: self._save_soon(), add="+")
        self.folds[title] = fold
        self.fold_open[title] = lambda: bool(body.winfo_manager())
        return body

    def _build_panel(self):
        """The panel on the right: Display (which channels are shown, Brightness) and Surface levels (per channel its surface
        threshold, a fraction of its white level as shown, and the smoothing: for the surfaces in 3D and in the slices alike; greyed
        while no surfaces are shown). Each a box that its title opens and closes. Its width stays the same either way, so that the
        picture doesn't change size."""
        panel = self.panel = ttk.Frame(self.win, padding=(0, 6, 8, 6))
        panel.pack(side=tk.RIGHT, fill=tk.Y)
        self.folds = {}
        self.fold_open = {}
        width = 240

        disp = self._group(panel, "Display")
        for c, ch in enumerate(self.entry.channels):
            r, g, b = (int(v * 255) for v in self.color(ch.lut))
            row = ttk.Frame(disp)
            row.pack(fill=tk.X, pady=1)
            tk.Frame(row, width=12, height=12, bg=f"#{r:02x}{g:02x}{b:02x}").pack(side=tk.LEFT, padx=(0, 6))
            ttk.Checkbutton(row, text=ch.name, variable=self.on[c], command=self._levels_changed).pack(side=tk.LEFT)
        ttk.Label(disp, text="Brightness").pack(anchor=tk.W, pady=(8, 0))
        ttk.Scale(disp, from_=-2, to=4, variable=self.gain, length=width,
                  command=lambda _v: self._levels_changed()).pack(fill=tk.X)
        row = ttk.Frame(disp)
        row.pack(fill=tk.X, pady=(8, 0))
        self.range_label = ttk.Label(row, text="Range (planes either side)")
        self.range_label.pack(side=tk.LEFT)
        self.range_spin = ttk.Spinbox(row, from_=0, to=MAX_RANGE, increment=1, textvariable=self.near_range, width=4,
                                      command=self._range_changed)
        self.range_spin.pack(side=tk.RIGHT)
        self.range_spin.bind("<Return>", lambda _e: self._range_changed())
        self.range_spin.bind("<FocusOut>", lambda _e: self._range_changed())
        self.range_note = ttk.Label(disp, text="Slices, Surfaces only: the nearby planes' surfaces shown faintly over the plane, fainter the "
                                               "farther, as out of focus", style="Muted.TLabel", wraplength=width, justify=tk.LEFT)
        self.range_note.pack(anchor=tk.W, pady=(2, 0))

        sh = self._group(panel, "Sharpen")
        ttk.Label(sh, text="Unsharp mask: each plane plus Amount times its detail finer than Radius.", style="Muted.TLabel",
                  wraplength=width, justify=tk.LEFT).pack(anchor=tk.W, pady=(0, 2))
        self.sharp_widgets = []
        for c, ch in enumerate(self.entry.channels):
            r, g, b = (int(v * 255) for v in self.color(ch.lut))
            row = ttk.Frame(sh)
            row.pack(fill=tk.X, pady=(6, 0))
            tk.Frame(row, width=12, height=12, bg=f"#{r:02x}{g:02x}{b:02x}").pack(side=tk.LEFT, padx=(0, 6))
            ttk.Checkbutton(row, text=ch.name, variable=self.sharp_on[c], command=lambda c=c: self._sharpen_changed(c)).pack(side=tk.LEFT)
            widgets = []
            for text, var, (lo, hi, _start), fmt in (("Amount", self.sharp_amount[c], SHARPEN_AMOUNT, "{:.1f}"),
                                                      ("Radius", self.sharp_radius[c], SHARPEN_RADIUS, "{:.1f} um")):
                line = ttk.Frame(sh)
                line.pack(fill=tk.X)
                name = ttk.Label(line, text=text, width=7)
                name.pack(side=tk.LEFT)
                val = ttk.Label(line, text=fmt.format(var.get()), width=7, anchor=tk.E)
                val.pack(side=tk.RIGHT)
                scale = ttk.Scale(line, from_=lo, to=hi, variable=var, command=lambda _v, val=val, var=var, fmt=fmt: val.config(
                    text=fmt.format(var.get())))
                scale.pack(side=tk.LEFT, fill=tk.X, expand=True)
                scale.bind("<ButtonRelease-1>", lambda _e, c=c: self._sharpen_changed(c))   # (made again once let go: it takes a moment)
                widgets += [name, val, scale]
            self.sharp_widgets.append(widgets)
        self._sharpen_greying()

        lev = self._group(panel, "Surface levels")
        self.surf_widgets, self.surf_swatches, self.surf_chan = [], [], []
        lab = ttk.Label(lev, text="A surface where each channel is brighter than:", wraplength=width, justify=tk.LEFT)
        lab.pack(anchor=tk.W, pady=(0, 4))
        self.surf_widgets.append(lab)
        for c, ch in enumerate(self.entry.channels):
            r, g, b = (int(v * 255) for v in self.color(ch.lut))
            row = ttk.Frame(lev)
            row.pack(fill=tk.X, pady=(4, 0))
            box = tk.Frame(row, width=12, height=12, bg=f"#{r:02x}{g:02x}{b:02x}")
            box.pack(side=tk.LEFT, padx=(0, 6))
            self.surf_swatches.append((box, f"#{r:02x}{g:02x}{b:02x}", f"#{r // 3:02x}{g // 3:02x}{b // 3:02x}"))
            name = ttk.Label(row, text=ch.name)
            name.pack(side=tk.LEFT)
            val = ttk.Label(row, text=f"{self.thresh[c].get():.0%}", anchor=tk.E)
            val.pack(side=tk.RIGHT)

            def moved(_v, c=c, val=val):
                val.config(text=f"{self.thresh[c].get():.0%}")
                self._moved()
            scale = ttk.Scale(lev, from_=0.02, to=0.98, variable=self.thresh[c], length=width, command=moved)
            scale.pack(fill=tk.X)
            self.surf_chan.append([name, val, scale])       # (greyed too while its channel is off under Display: redraw)
        row = ttk.Frame(lev)
        row.pack(fill=tk.X, pady=(10, 0))
        lab = ttk.Label(row, text="Smoothing")
        lab.pack(side=tk.LEFT)
        self.smooth_label = ttk.Label(row, text=f"{self.smooth_um.get():.1f} um", anchor=tk.E)
        self.smooth_label.pack(side=tk.RIGHT)
        smooth = ttk.Scale(lev, from_=0, to=2, variable=self.smooth_um, length=width,
                           command=lambda _v: self.smooth_label.config(text=f"{self.smooth_um.get():.1f} um"))
        smooth.pack(fill=tk.X)
        smooth.bind("<ButtonRelease-1>", lambda _e: self._showing_surfaces() and self.redraw())   # (blurring takes a moment: once let go)
        note = ttk.Label(lev, text="For 3D Surfaces and the slices' Surfaces. Smoothing dims the brightest parts: lower the levels "
                                   "with it.", style="Muted.TLabel", wraplength=width, justify=tk.LEFT)
        note.pack(anchor=tk.W, pady=(8, 0))
        self.surf_widgets += [lab, self.smooth_label, smooth, note]

        ana = self._group(panel, "Analysis")
        ttk.Button(ana, text="Distances between objects...", command=self.open_analysis).pack(fill=tk.X)
        ttk.Label(ana, text="Objects: each channel's surfaces' connected pieces, at the Surface levels above.", style="Muted.TLabel",
                  wraplength=width, justify=tk.LEFT).pack(anchor=tk.W, pady=(6, 0))

        panel.update_idletasks()                           # (fixed width: folding a group doesn't widen the picture)
        panel.config(width=panel.winfo_reqwidth())
        panel.pack_propagate(False)
        self.folds["Sharpen"]()                             # (Sharpen starts closed: the panel is tall enough already)

    def _poll_load(self):
        if self.closed:
            return
        d = self.data
        self.progress["value"] = d.loaded
        if d.error is not None:
            self.status.config(text=f"The stack could not be read: {d.error}")
            self.progress.pack_forget()
            return
        if d.loaded < d.total:
            self.status.config(text=f"Reading the stack: plane {d.loaded} of {d.total} ...")
            self.win.after(100, self._poll_load)
            return
        self.progress.pack_forget()
        self.redraw()
        for c in range(len(self.entry.channels)):          # (ticked while the stack was being read)
            if self._sharp_settings(c) is not None:
                self._sharpen_changed(c)

    @property
    def ready(self):
        return self.data.loaded >= self.data.total and self.data.error is None

    # --- sharpen

    def _sharpen_greying(self):
        for c, widgets in enumerate(self.sharp_widgets):
            for wdg in widgets:
                wdg.state(["!disabled"] if self.sharp_on[c].get() else ["disabled"])

    def _sharp_settings(self, c):
        """Channel c's Sharpen now: (amount, radius um), or None (off, or nothing to add)."""
        amount = round(float(self.sharp_amount[c].get()), 1)
        if not self.sharp_on[c].get() or amount <= 0:
            return None
        return amount, round(float(self.sharp_radius[c].get()), 1)

    def _sharp_used(self, c):
        """Channel c's Sharpen settings if its sharpened copy is made for them (and so used), else None."""
        got, want = self.sharp.get(c), self._sharp_settings(c)
        return want if got is not None and want is not None and got[0] == want else None

    def _chan(self, c):
        """Channel c's stack (nz, h, w) as it is used: its sharpened copy when Sharpen is on for it and made, else as read."""
        return self.sharp[c][1] if self._sharp_used(c) is not None else self.data.vol[c]

    def _channels(self):
        return [self._chan(c) for c in range(self.data.vol.shape[0])]

    def _sharpen_changed(self, c):
        """Channel c's Sharpen ticked, or a slider let go: its copy made again in the background (an earlier one for it given up),
        then everything drawn from the new one; ticked off, the stack as read at once."""
        self._sharpen_greying()
        want = self._sharp_settings(c)
        job = self.sharp_jobs.pop(c, None)
        if job is not None:
            job[1].set()
        if want is None or (c in self.sharp and self.sharp[c][0] == want):
            self._data_changed()
            return
        if not self.ready:                      # (made once the stack is in: _poll_load)
            return
        amount, radius = want
        cancel = threading.Event()
        self.sharp_jobs[c] = (want, cancel)
        stack, px = self.data.vol[c], self.data.px_um
        out = {}

        def work():
            out["a"] = unsharp(stack, amount, radius / px, cancel)

        th = threading.Thread(target=work, daemon=True)
        th.start()
        self.status.config(text=f"Sharpening {self.entry.channels[c].name} ...")

        def poll():
            if self.closed or cancel.is_set():
                return
            if th.is_alive():
                self.win.after(100, poll)
                return
            self.sharp_jobs.pop(c, None)
            if out.get("a") is not None:
                self.sharp[c] = (want, out["a"])
            self._data_changed()
        self.win.after(100, poll)

    def _data_changed(self):
        """The channels' stacks changed (Sharpen): the 3D copy, its surfaces and pieces made again from them, and drawn."""
        self.vol8_key = None
        self.hover = None
        self.near_cache = None
        self.redraw()

    def _levels_changed(self):
        self.luts = None
        self.hover = None
        self.vol8_key = None
        self.redraw()

    def _shown_levels(self):
        """Per channel (lo, hi) after Brightness, or None for a channel switched off."""
        g = 2 ** float(self.gain.get())
        return [(lo, lo + (hi - lo) / g) if self.on[c].get() else None for c, (lo, hi) in enumerate(self.levels)]

    # --- the settings file (.project3d)

    def _settings(self):
        """This window's settings, as saved (see the module's docstring)."""
        a = self.analysis
        if a is not None and not a.closed:
            self.analysis_saved = a.settings()
        b = self.data.bin
        return {"channels": [ch.name for ch in self.entry.channels],
                "on": [bool(v.get()) for v in self.on], "brightness": round(float(self.gain.get()), 3),
                "mode": self.mode.get(), "style": self.style.get(), "finer": bool(self.fine.get()),
                "opacity": round(float(self.density.get()), 3), "slice_show": self.slice_show.get(),
                "surface_levels": [round(float(v.get()), 4) for v in self.thresh], "smoothing_um": round(float(self.smooth_um.get()), 2),
                "sharpen": [{"on": bool(o.get()), "amount": round(float(a_.get()), 1), "radius_um": round(float(r.get()), 1)}
                            for o, a_, r in zip(self.sharp_on, self.sharp_amount, self.sharp_radius)],
                "range": self.near_range.get(),
                "point": [int(self.point[0] * b), int(self.point[1] * b), int(self.point[2])],      # (x, y in the image's pixels; z plane)
                "rotation": [[round(float(v), 6) for v in row] for row in np.asarray(self.rot)], "zoom": round(float(self.zoom), 4),
                "open_groups": [t for t, is_open in self.fold_open.items() if is_open()] if self.fold_open else None,
                "analysis": dict(self.analysis_saved)}

    def _load_settings(self):
        """The settings saved for this image, put into the controls before they are made. Returns them ({} if none)."""
        if not self.project_path:
            return {}
        st = read_project3d(self.project_path).get("stacks", {}).get(self.entry.saved_name if hasattr(self.entry, "saved_name")
                                                                       else self.entry.name)
        if not isinstance(st, dict):
            return {}
        try:
            same = st.get("channels") == [ch.name for ch in self.entry.channels]

            def put(var, key, kind=float):
                if key in st:
                    var.set(kind(st[key]))
            put(self.gain, "brightness")
            put(self.mode, "mode", str)
            put(self.style, "style", str)
            put(self.fine, "finer", bool)
            put(self.density, "opacity")
            put(self.smooth_um, "smoothing_um")
            put(self.near_range, "range", str)
            if st.get("slice_show") in ("images", "surfaces", "both"):
                self._set_show(st["slice_show"])
            if same:                                         # (per channel: only if the channels are the ones saved)
                for v, x in zip(self.on, st.get("on", [])):
                    v.set(bool(x))
                for v, x in zip(self.thresh, st.get("surface_levels", [])):
                    v.set(float(x))
                for c, sh in enumerate(st.get("sharpen", [])[:len(self.sharp_on)]):
                    self.sharp_on[c].set(bool(sh.get("on", False)))
                    self.sharp_amount[c].set(float(sh.get("amount", SHARPEN_AMOUNT[2])))
                    self.sharp_radius[c].set(float(sh.get("radius_um", SHARPEN_RADIUS[2])))
                if isinstance(st.get("analysis"), dict):
                    self.analysis_saved = dict(st["analysis"])
            pt, b = st.get("point"), self.data.bin
            if isinstance(pt, list) and len(pt) == 3:
                self.point = [min(max(int(pt[0]) // b, 0), self.data.w - 1), min(max(int(pt[1]) // b, 0), self.data.h - 1),
                              min(max(int(pt[2]), 0), self.entry.nz - 1)]
            rot = np.array(st.get("rotation", []), dtype=np.float64)
            if rot.shape == (3, 3) and np.all(np.isfinite(rot)):
                self.rot = rot
            if "zoom" in st:
                self.zoom = min(max(float(st["zoom"]), 0.3), 12)
        except (TypeError, ValueError, tk.TclError):
            pass                                             # (what could be read is kept; the rest as it starts)
        return st

    def _restore_folds(self, st):
        groups = st.get("open_groups") if st else None
        if isinstance(groups, list):
            for title, is_open in self.fold_open.items():
                if is_open() != (title in groups):
                    self.folds[title]()
        self._sharpen_greying()

    def _watch_settings(self):
        """Every setting's change saves them (a moment later, see _save_soon)."""
        for v in [self.gain, self.mode, self.style, self.fine, self.density, self.smooth_um, self.near_range, self.slice_show,
                  *self.on, *self.thresh, *self.sharp_on, *self.sharp_amount, *self.sharp_radius]:
            v.trace_add("write", lambda *_a: self._save_soon())

    def _save_soon(self):
        if self.closed or not self.project_path:
            return
        if self.save_job is not None:
            self.win.after_cancel(self.save_job)
        self.save_job = self.win.after(SAVE_MS, self._save)

    def _save(self):
        """The settings into the .project3d file, if they changed since last read or written."""
        self.save_job = None
        if not self.project_path:
            return
        st = self._settings()
        text = json.dumps(st, sort_keys=True)
        if text == self.saved_text:
            return
        try:
            write_project3d(self.project_path, self.entry.saved_name if hasattr(self.entry, "saved_name") else self.entry.name, st)
            self.saved_text, self.save_error = text, None
        except OSError as e:
            if self.save_error is None and not self.closed:   # (said once, not at every change)
                self.status.config(text=f"The settings could not be saved in {os.path.basename(self.project_path)}: {e}")
            self.save_error = e

    def open_analysis(self):
        """The Analysis group's button: the distances window (one; brought to the front if it is open)."""
        if self.analysis is not None and self.analysis.win.winfo_exists():
            self.analysis.win.deiconify()
            self.analysis.win.lift()
            return
        self.analysis = DistanceWindow(self)

    def close(self):
        if self.save_job is not None:
            self.win.after_cancel(self.save_job)
        self._save()                                         # (before the distances window closes: its choices too)
        self.closed = True
        if self.analysis is not None:
            self.analysis.close()
        self.data.cancel.set()
        self.render_gen += 1
        self.win.destroy()

    # --- drawing

    def redraw(self):
        if self.closed:
            return
        if self.mode.get() == "3d":
            self.sl_bar.pack_forget()
            self.d3_bar.pack(side=tk.TOP, fill=tk.X, after=self.top_bar)
            state = tk.NORMAL if self.style.get() == "translucent" else tk.DISABLED
            self.density_scale.state(["!disabled"] if state == tk.NORMAL else ["disabled"])
            self.canvas.config(cursor="fleur")
            bar = self.d3_bar
        else:
            self.d3_bar.pack_forget()
            self.sl_bar.pack(side=tk.TOP, fill=tk.X, after=self.top_bar)
            self.canvas.config(cursor="crosshair")
            bar = self.sl_bar
        near = self.mode.get() == "slices" and self.slice_show.get() == "surfaces"   # (Range: only for the slices' surfaces alone)
        for wdg in (self.range_label, self.range_spin, self.range_note):
            wdg.state(["!disabled"] if near else ["disabled"])
        using = self._showing_surfaces()                    # (the Surface levels window: greyed when no surfaces are shown)
        for wdg in self.surf_widgets:
            wdg.state(["!disabled"] if using else ["disabled"])
        for c, ((box, on, off), widgets) in enumerate(zip(self.surf_swatches, self.surf_chan)):
            live = using and self.on[c].get()               # (a channel switched off under Display has no surface: its level greyed)
            box.config(bg=on if live else off)
            for wdg in widgets:
                wdg.state(["!disabled"] if live else ["disabled"])
        if not self.ready:
            return
        if self.mode.get() == "3d":
            self.draw_3d(final=True)
        else:
            self.draw_slices()

    def _mode_changed(self):
        """Slices <-> 3D: looking at surfaces in one, the other shows them too (3D: Surfaces; slices: Surfaces (cut), unless outlined)."""
        self.hover = None
        if self.mode.get() == "3d" and self.slice_show.get() != "images":
            self.style.set("surface")
        elif self.mode.get() == "slices" and self.style.get() == "surface" and self.slice_show.get() == "images":
            self._set_show("surfaces")
        self.redraw()

    def _show_changed(self, var, other):
        """Slices, the Images or Surfaces checkbox: one of them is always on (unticking the last one ticks the other)."""
        if not var.get() and not other.get():
            other.set(True)
        self.slice_show.set("both" if self.show_images.get() and self.show_surfaces.get() else
                            ("images" if self.show_images.get() else "surfaces"))
        self.redraw()

    def _set_show(self, value):
        """Slices: show "images", "surfaces" or "both", ticking the checkboxes to match."""
        self.slice_show.set(value)
        self.show_images.set(value in ("images", "both"))
        self.show_surfaces.set(value in ("surfaces", "both"))

    def _showing_surfaces(self):
        if self.mode.get() == "3d":
            return self.style.get() == "surface"
        return self.slice_show.get() != "images"

    def _thresholds(self):
        """Per channel, its surface threshold on the 3D copy's 0-255 scale (999: none, the channel off)."""
        return [float(t.get()) * 255 if on.get() else 999.0 for t, on in zip(self.thresh, self.on)]

    def _pieces(self, c):
        """Channel c's surfaces split into connected pieces (in the smoothed 3D copy, at its threshold now): (labels (nz, h, w), sizes)
        or None (the channel off, or no scipy). Found again when the copy, smoothing or threshold changes."""
        thr = self._thresholds()[c]
        if thr > 255:
            return None
        svol, _ = self._surface(self._volume(), self._spacing())
        key = (self.surf[0], round(thr, 2))
        got = self.labels.get(c)
        if got is None or got[0] != key:
            self.labels.pop(c, None)
            self.status.config(text=f"Finding the connected pieces of {self.entry.channels[c].name} ...")
            self.win.update_idletasks()
            found = pieces(svol[c] >= thr)
            if found is None:
                return None
            self.labels[c] = (key, *found)
        return self.labels[c][1], self.labels[c][2]

    def _selected_ids(self, c):
        """The labels (as _pieces(c) now numbers them) of the selected pieces of channel c."""
        got = self._pieces(c) if any(sc == c for sc, _ in self.selected) else None
        if got is None:
            return set()
        lab = got[0]
        return {int(lab[v]) for sc, v in self.selected if sc == c} - {0}

    def _marks(self):
        """3D: per voxel of the copy (nc, nz, h, w uint8), 1 in a selected piece, 2 in the one under the mouse (3 both); None if
        neither."""
        nc = len(self.entry.channels)
        sel = None
        if self.selected:
            ids = [frozenset(self._selected_ids(c)) for c in range(nc)]
            key = (self.surf[0], tuple(self.labels[c][0] if c in self.labels else None for c in range(nc)), tuple(ids))
            if self.sel_cache is None or self.sel_cache[0] != key:
                s = np.zeros(self.surf[1].shape, np.uint8)
                for c in range(nc):
                    if ids[c]:
                        s[c] = np.isin(self.labels[c][1], list(ids[c]))
                self.sel_cache = (key, s if s.any() else None)
            sel = self.sel_cache[1]
        if self.hover is None or self.hover[0] not in self.labels:
            return sel
        c, label = self.hover
        marks = sel.copy() if sel is not None else np.zeros(self.surf[1].shape, np.uint8)
        marks[c] |= (self.labels[c][1] == label).view(np.uint8) << 1
        return marks

    def _piece_at_3d(self, ex, ey):
        """3D Surfaces: the piece (channel, label, voxel (z, y, x) in the 3D copy) seen at canvas (ex, ey), or None."""
        if self.mode.get() != "3d" or self.style.get() != "surface" or not self.ready:
            return None
        vol = self._volume()
        spacing = self._spacing()
        svol, brick = self._surface(vol, spacing)
        cw, ch = max(10, self.canvas.winfo_width()), max(10, self.canvas.winfo_height())
        hit = pick_surface(svol, brick, self._thresholds(), self.rot, spacing, cw, ch, self.zoom, ex, ey)
        if hit is None:
            return None
        c, (x, y, z) = hit
        got = self._pieces(c)
        if got is None:
            return None
        lab = got[0]
        nc, nz, h8, w8 = svol.shape
        best = None                         # (of the voxels around the point, the one most inside the surface that has a piece)
        x0, y0, z0 = (int(min(max(x, 0), w8 - 1)), int(min(max(y, 0), h8 - 1)), int(min(max(z, 0), nz - 1)))
        for zz in (z0, min(z0 + 1, nz - 1)):
            for yy in (y0, min(y0 + 1, h8 - 1)):
                for xx in (x0, min(x0 + 1, w8 - 1)):
                    if lab[zz, yy, xx] and (best is None or svol[c, zz, yy, xx] > svol[(c, *best)]):
                        best = (zz, yy, xx)
        return None if best is None else (c, int(lab[best]), best)

    def _coords_at(self, name, x, y):
        """Slices: canvas (x, y) in view `name` as (x, y, z) in the stack (pixels of the plane, planes), the other one the point's."""
        d, s = self.data, self.layout["s"]
        px, py, _, _ = self.layout[name]
        u, v = (x - px) / s, (y - py) / s                    # (in pixels of the plane)
        per_z = self.layout["xz"][3] / s / d.entry.nz          # (pixels of the plane per plane, as the strips are drawn)
        clamp = lambda a, n: min(max(a, 0), n - 1)          # noqa: E731
        X, Y, Z = self.point
        if name == "xy":
            return clamp(u, d.w), clamp(v, d.h), Z
        if name == "yz":
            return X, clamp(v, d.h), clamp(u / per_z, d.entry.nz)
        return clamp(u, d.w), Y, clamp(v / per_z, d.entry.nz)

    def _piece_at(self, ex, ey):
        """Slices: the surface piece (channel, label, voxel (z, y, x) in the 3D copy) under canvas (ex, ey), or None."""
        if self.mode.get() != "slices" or not self._showing_surfaces() or not self.ready or not self.layout:
            return None
        name = self._panel_at(ex, ey)
        if name is None:
            return None
        x, y, z = self._coords_at(name, ex, ey)
        svol, _ = self._surface(self._volume(), self._spacing())
        nc, nz, h8, w8 = svol.shape
        b = self.vol8_bin
        v = (min(int(z), nz - 1), min(int(y / b), h8 - 1), min(int(x / b), w8 - 1))
        thr = self._thresholds()
        best = None
        for c in range(nc):
            if thr[c] <= 255 and svol[c][v] >= thr[c] and (best is None or svol[c][v] - thr[c] > svol[best][v] - thr[best]):
                best = c
        if best is None:
            return None
        got = self._pieces(best)
        if got is None or got[0][v] == 0:
            return None
        return best, int(got[0][v]), v

    def _hover_at(self, e):
        if self.drag is not None or not self.ready:
            return
        in3d = self.mode.get() == "3d"
        hit = self._piece_at_3d(e.x, e.y) if in3d else self._piece_at(e.x, e.y)
        hover = hit[:2] if hit else None
        if hover != self.hover:
            self.hover = hover
            if in3d:
                if self.style.get() == "surface":
                    self.draw_3d(final=False)
                    self._settle()
            else:
                self.draw_slices()

    def _click_piece(self, hit, add):
        """A click on piece `hit` (channel, label, voxel; None: on no piece). add (Shift held): select it, or unselect it if it is,
        keeping the others. Without: select only it, or if it is the only one selected, unselect it; a click on no piece unselects all."""
        if hit is None:
            if not add and self.selected:
                self.selected = []
                self.redraw()
            return
        c, label, v = hit
        lab = self._pieces(c)[0]
        mine = [(sc, sv) for sc, sv in self.selected if sc == c and lab[sv] == label]
        if add:
            if mine:
                self.selected = [p for p in self.selected if p not in mine]
            else:
                self.selected.append((c, v))
        elif mine and len(mine) == len(self.selected):
            self.selected = []
        else:
            self.selected = [(c, v)]
        self.redraw()

    def clear_selection(self):
        self.selected = []
        self.redraw()

    def _cuts(self, sizes):
        """Slices: the surfaces cut through the point, as the plane and the two side views show it. sizes: their (width, height) on
        the canvas. Per view, per channel, (mask, selected, hovered): masks (height, width) bool of where the channel is inside its
        surface, and of those parts of it in a selected piece or the one under the mouse (None: no surface / nothing). The mask is the
        smoothed 3D copy, cut there (between its voxels, linearly), stretched to the view's size (bilinearly) and thresholded."""
        d, (x, y, z) = self.data, self.point
        vol = self._volume()
        svol, _ = self._surface(vol, self._spacing())
        nc, nz, h8, w8 = svol.shape
        b = self.vol8_bin

        def between(a, axis, at, n):         # (the cut at copy coordinate `at` along `axis`, between the two nearest voxels)
            at = min(max(at, 0.0), n - 1.0)
            i0 = int(at)
            i1, f = min(i0 + 1, n - 1), at - int(at)
            return np.take(a, i0, axis=axis).astype(np.float32) * (1 - f) + np.take(a, i1, axis=axis).astype(np.float32) * f

        def stretch(a, size):
            return np.asarray(Image.fromarray(np.ascontiguousarray(a, np.float32)).resize(size, Image.BILINEAR))

        thr = self._thresholds()
        x8, y8 = min(int(x / b), w8 - 1), min(int(y / b), h8 - 1)
        out = {}
        for name, size in zip(("xy", "yz", "xz"), sizes):
            masks = []
            for c in range(nc):
                if thr[c] > 255:
                    masks.append((None, None, None))
                    continue
                if name == "xy":
                    a = svol[c, z].astype(np.float32)                                   # (rows y, columns x)
                elif name == "yz":
                    a = between(svol[c], 2, (x + 0.5) / b - 0.5, w8).T                 # (rows y, columns z)
                else:
                    a = between(svol[c], 1, (y + 0.5) / b - 0.5, h8)                   # (rows z, columns x)
                m = stretch(a, size) >= thr[c]
                ids = self._selected_ids(c)
                hov = self.hover[1] if self.hover and self.hover[0] == c else None
                sel = hv = None
                if ids or hov:
                    lab = self._pieces(c)[0]
                    lab = lab[z] if name == "xy" else (lab[:, :, x8].T if name == "yz" else lab[:, y8, :])
                    if ids:
                        sel = m & (stretch(np.isin(lab, list(ids)), size) >= 0.5)
                    if hov:
                        hv = m & (stretch(lab == hov, size) >= 0.5)
                masks.append((m, sel, hv))
            out[name] = masks
        return out

    def _paint_cut(self, img, masks, solid):
        """img (h, w, 3) uint8 with the channels' surfaces in it: solid (filled with their colours, where channels overlap mixed
        lighter) or as outlines (a pixel wide, lighter than the channel's colour) over the picture. masks: per channel, as _cuts.
        Selected pieces are SELECTED (filled, also over the picture); the piece under the mouse lighter (selected or not)."""
        colors = self._colors()
        gold = np.array(SELECTED, np.float32)
        if solid:
            out = np.zeros(img.shape, np.float32)
            for c, (m, _sel, _hv) in enumerate(masks):
                if m is not None:
                    out[m] = np.maximum(out[m], colors[c] * 0.9)
        else:
            out = img.astype(np.float32) / 255
            for c, (m, _sel, _hv) in enumerate(masks):
                if m is None or not m.any():
                    continue
                edge = m.copy()
                inner = m[1:-1, 1:-1] & m[:-2, 1:-1] & m[2:, 1:-1] & m[1:-1, :-2] & m[1:-1, 2:]
                edge[1:-1, 1:-1] &= ~inner
                out[edge] = colors[c] * 0.5 + 0.5
        for c, (m, sel, hv) in enumerate(masks):
            if sel is not None:
                out[sel] = gold if solid else out[sel] * 0.35 + gold * 0.65
            if hv is not None:
                out[hv] = out[hv] * 0.45 + 0.55                 # (lighter, towards white)
        return np.clip(out * 255, 0, 255).astype(np.uint8)

    def _spacing(self):
        """The 3D copy's voxel size (x, y, z), um."""
        return (self.data.px_um * self.vol8_bin, self.data.px_um * self.vol8_bin, self.data.z_um or self.data.px_um * self.vol8_bin)

    def _composite(self, arrays):
        if self.luts is None:
            levels = self._shown_levels()
            self.luts = self.make_luts(self.entry.channels, [{"on": lv is not None, "lo": lv[0] if lv else 0, "hi": lv[1] if lv else 1}
                                                             for lv in levels])
        return self.composite(arrays, self.luts)

    def draw_slices(self):
        d, (x, y, z) = self.data, self.point
        cw, ch = max(10, self.canvas.winfo_width()), max(10, self.canvas.winfo_height())
        depth = d.entry.nz * d.z_ratio                       # (the side views' depth, in pixels of the plane)
        gap = 6
        s = min((cw - gap) / (d.w + depth), (ch - gap) / (d.h + depth))
        W, H, Z = max(1, round(d.w * s)), max(1, round(d.h * s)), max(1, round(depth * s))
        ox, oy = max(0, (cw - W - gap - Z) // 2), max(0, (ch - H - gap - Z) // 2)
        self.layout = {"s": s, "xy": (ox, oy, W, H), "yz": (ox + W + gap, oy, Z, H), "xz": (ox, oy + H + gap, W, Z)}
        vol = self._channels()                              # (Sharpen's copies where it is on)
        xy = self._composite([v[z] for v in vol])
        yz = self._composite([np.ascontiguousarray(v[:, :, x].T) for v in vol])    # (rows y, columns z)
        xz = self._composite([v[:, y, :] for v in vol])                            # (rows z, columns x)
        big = Image.new("RGB", (cw, ch))
        smooth = Image.BILINEAR if s < 1 else Image.NEAREST
        sizes = ((W, H), (Z, H), (W, Z))
        views = [np.asarray(Image.fromarray(a).resize(size, smooth)) for a, size in zip((xy, yz, xz), sizes)]
        show = self.slice_show.get()
        if show != "images":
            cuts = self._cuts(sizes)
            views = [self._paint_cut(v, cuts[name], show == "surfaces") for v, name in zip(views, ("xy", "yz", "xz"))]
            if show == "surfaces":                          # (Range: the nearby planes' surfaces faintly, as out of focus)
                views[0] = self._near_planes(views[0], z)
        for v, at in zip(views, ((ox, oy), self.layout["yz"][:2], self.layout["xz"][:2])):
            big.paste(Image.fromarray(v), at)
        self.photo = ImageTk.PhotoImage(big)
        c = self.canvas
        c.delete("all")
        c.create_image(0, 0, anchor=tk.NW, image=self.photo)
        px, py = ox + (x + 0.5) * s, oy + (y + 0.5) * s
        pz = (z + 0.5) * Z / d.entry.nz
        yx0, yy0 = self.layout["yz"][:2]
        zx0, zy0 = self.layout["xz"][:2]
        for line in (((ox, py), (ox + W, py)), ((px, oy), (px, oy + H)),            # the plane: the point's row and column
                     ((yx0, py), (yx0 + Z, py)), ((yx0 + pz, oy), (yx0 + pz, oy + H)),   # right: its row, and the plane's depth
                     ((px, zy0), (px, zy0 + Z)), ((ox, zy0 + pz), (ox + W, zy0 + pz))):  # below: its column, and the depth
            c.create_line(*line[0], *line[1], fill=CROSS, dash=(4, 3))
        um = d.px_um
        self.status.config(text=f"Plane {z + 1} of {d.entry.nz}   x {x * um:.1f} um, y {y * um:.1f} um"
                           + (f", z {z * d.z_um:.2f} um" if d.z_um else "")
                           + (f"   (shown binned {d.bin} x {d.bin}: the stack is large)" if d.bin > 1 else "")
                           + self._pieces_text()
                           + "   Click or drag to move the point; wheel or Up/Down: planes")

    def _range(self):
        try:
            return min(max(int(float(self.near_range.get())), 0), MAX_RANGE)
        except ValueError:
            return 0

    def _range_changed(self):
        n = self._range()
        if self.near_range.get() != str(n):
            self.near_range.set(str(n))
        if self.ready and self.mode.get() == "slices":
            self.draw_slices()

    def _near_planes(self, xy, z):
        """Slices, Surfaces only: the surfaces of the planes within Range either side of z laid faintly over plane z's (xy: its
        picture as drawn, (h, w, 3) uint8), as if out of focus: a screen blend (it lightens, never past white), the nearest at
        NEAR_ALPHA, each step farther weaker (n = 3: 1/2, 1/3, 1/6). Those planes' surfaces in their channels' colours (no
        selection or hover marks: those are the plane's own). The nearby planes' layer is made at the 3D copy's size (far fewer
        pixels than the view's), stretched once, and kept (self.near_cache) until the plane, Range, the levels, Smoothing or the
        view's size change: a hover or a click (which draw the slices again) reuse it."""
        n = self._range()
        if n == 0:
            return xy
        svol, _ = self._surface(self._volume(), self._spacing())
        nc, nz = svol.shape[:2]
        thr = self._thresholds()
        size = (xy.shape[1], xy.shape[0])
        key = (self.surf[0], tuple(round(t, 2) for t in thr), z, n, size)
        if getattr(self, "near_cache", None) is None or self.near_cache[0] != key:
            colors = self._colors() * 0.9
            keep = np.ones(svol.shape[2:] + (3,), np.float32)          # (the screen blend: 1 - the product of (1 - w * paint))
            for k in range(1, n + 1):
                w = NEAR_ALPHA * (n + 1 - k) / n
                for zz in (z - k, z + k):
                    if not 0 <= zz < nz:
                        continue
                    paint = np.zeros_like(keep)
                    for c in range(nc):
                        if thr[c] <= 255:
                            m = svol[c, zz] >= thr[c]
                            paint[m] = np.maximum(paint[m], colors[c])
                    keep *= 1 - w * paint
            small = np.clip((1 - keep) * 255 + 0.5, 0, 255).astype(np.uint8)
            layer = np.asarray(Image.fromarray(small).resize(size, Image.BILINEAR)).astype(np.float32) / 255
            self.near_cache = (key, layer)
        layer = self.near_cache[1]
        out = 1 - (1 - xy.astype(np.float32) / 255) * (1 - layer)
        return np.clip(out * 255 + 0.5, 0, 255).astype(np.uint8)

    def _pieces_text(self):
        """Status (slices and 3D): the piece under the mouse (its size), and how many are selected."""
        if not self._showing_surfaces():
            return ""
        text = ""
        if self.hover is not None and self.hover[0] in self.labels:
            c, label = self.hover
            sx, sy, sz = self._spacing()
            n = int(self.labels[c][2][label])
            text += f"   {self.entry.channels[c].name} piece: {n * sx * sy * sz:.1f} um3 ({n} voxels)" + \
                    (", selected" if label in self._selected_ids(c) else "")
        n_sel = sum(len(self._selected_ids(c)) for c in range(len(self.entry.channels)))
        if n_sel:
            text += f"   {n_sel} piece{'s' if n_sel > 1 else ''} selected"
        return text

    def _volume(self):
        levels = self._shown_levels()
        fine = bool(self.fine.get())
        key = (tuple(levels), fine, tuple(self._sharp_used(c) for c in range(len(levels))))
        if self.vol8 is None or self.vol8_key != key:
            self.vol8 = None                                # (free the old copy first: the fine one is 4 times the size)
            self.vol8, self.vol8_bin = volume_8bit(self._channels(), levels, VOLUME_3D * (2 if fine else 1))
            self.vol8_key = key
        return self.vol8

    def _surface(self, vol, spacing):
        """Surfaces: the 3D copy blurred by Smoothing, and its blocks (bricks()); made again when the copy or Smoothing changes."""
        sigma = round(float(self.smooth_um.get()), 1)
        key = (self.vol8_key, sigma)
        if self.surf is None or self.surf[0] != key:
            self.surf = None
            self.hover = None                               # (its pieces will be numbered afresh)
            self.status.config(text=f"Smoothing ({sigma:.1f} um) ...")
            self.win.update_idletasks()
            svol = smoothed(vol, sigma, spacing)
            self.surf = (key, svol, bricks(svol))
        return self.surf[1], self.surf[2]

    def _moved(self):
        """A surface threshold moved: in 3D a coarse picture now, the sharp one once it stops; slices are quick to draw again."""
        if not self.ready or self.closed or not self._showing_surfaces():
            return
        self.hover = None                                   # (the pieces will be numbered afresh at the new threshold)
        if self.mode.get() == "3d":
            self.draw_3d(final=False)
            self._settle()
        else:
            self.draw_slices()

    def _colors(self):
        return np.array([self.color(ch.lut) for ch in self.entry.channels], np.float32)

    def draw_3d(self, final):
        """Draw the 3D picture: coarse at once (final False: the mouse is moving), or sharp in a thread (final True)."""
        vol = self._volume()
        cw, ch = max(10, self.canvas.winfo_width()), max(10, self.canvas.winfo_height())
        spacing = self._spacing()
        mode = 0                                            # (translucent; render() can also draw maximum intensity, 1, unused)
        size = np.array(vol.shape[:0:-1]) * np.array(spacing)
        density = 32 * 2 ** float(self.density.get()) / float(np.linalg.norm(size))   # (per um: a fully bright voxel opaque in 1/32 of the way across)
        rot, zoom, colors, persp = self.rot.copy(), self.zoom, self._colors(), True
        if self.style.get() == "surface":
            svol, brick = self._surface(vol, spacing)
            thr = self._thresholds()
            marks = self._marks()

            def draw(w, h, smooth):
                return render_surface(svol, brick, colors, thr, rot, spacing, w, h, zoom, perspective=persp, marks=marks,
                                      canvas=(cw, ch))
        else:
            def draw(w, h, smooth):
                return render(vol, colors, rot, spacing, w, h, zoom, mode, density, smooth=smooth, perspective=persp, canvas=(cw, ch))
        self.render_gen += 1
        gen = self.render_gen
        if not final:
            w, h = max(8, int(cw * PREVIEW_SCALE)), max(8, int(ch * PREVIEW_SCALE))
            t0 = time.perf_counter()
            img = draw(w, h, False)
            self._show_3d(img, cw, ch, rot, spacing, zoom, persp, time.perf_counter() - t0, False)
            return

        done = {}

        def work():                     # (in a thread: Tk is not called from it, the picture is picked up by poll)
            t0 = time.perf_counter()
            done["img"] = draw(cw, ch, True)
            done["took"] = time.perf_counter() - t0

        def poll():
            if self.closed or gen != self.render_gen:
                return
            if "img" not in done:
                self.win.after(15, poll)
                return
            self._show_3d(done["img"], cw, ch, rot, spacing, zoom, persp, done["took"], True)
        threading.Thread(target=work, daemon=True).start()
        self.win.after(15, poll)

    def _show_3d(self, img, cw, ch, rot, spacing, zoom, persp, took, final):
        if self.closed:
            return
        pic = Image.fromarray(img)
        if pic.size != (cw, ch):
            pic = pic.resize((cw, ch), Image.BILINEAR)
        self.photo = ImageTk.PhotoImage(pic)
        c = self.canvas
        c.delete("all")
        c.create_image(0, 0, anchor=tk.NW, image=self.photo)
        for k, (a, b) in enumerate(box_lines(rot, self.vol8.shape[1:], spacing, cw, ch, zoom, persp)):
            c.create_line(*a, *b, fill="#c08040" if k < 4 else BOX)
        d = self.data
        self.status.config(text=f"{d.w * d.px_um:.0f} x {d.h * d.px_um:.0f} x {(d.entry.nz - 1) * (d.z_um or d.px_um):.0f} um, "
                           f"drawn from {self.vol8.shape[3]} x {self.vol8.shape[2]} x {self.vol8.shape[1]} voxels in {took * 1000:.0f} ms"
                           + ("" if final else " (coarse while moving)") + "   Orange edges: plane 1" + self._pieces_text())

    # --- the mouse and keys

    def _start_rotation(self):
        """Looking at the stack a little from the side and above, plane 1 at the top."""
        return turn(turn(np.eye(3), -math.radians(30) / 0.01, 0), 0, -math.radians(25) / 0.01)

    def reset_view(self):
        self.rot, self.zoom = self._start_rotation(), 1.0
        self.redraw()
        self._save_soon()

    def _panel_at(self, x, y):
        if not self.layout:
            return None
        for name in ("xy", "yz", "xz"):
            px, py, w, h = self.layout[name]
            if px - 4 <= x <= px + w + 4 and py - 4 <= y <= py + h + 4:
                return name
        return None

    def _set_point_from(self, name, x, y):
        d, s = self.data, self.layout["s"]
        px, py, _, _ = self.layout[name]
        u, v = (x - px) / s, (y - py) / s                    # (in pixels of the plane)
        per_z = self.layout["xz"][3] / s / d.entry.nz          # (pixels of the plane per plane, as the strips are drawn)
        clamp = lambda a, n: int(min(max(a, 0), n - 1))     # noqa: E731
        if name == "xy":
            self.point[0], self.point[1] = clamp(u, d.w), clamp(v, d.h)
        elif name == "yz":
            self.point[2], self.point[1] = clamp(u / per_z, d.entry.nz), clamp(v, d.h)
        else:
            self.point[0], self.point[2] = clamp(u, d.w), clamp(v / per_z, d.entry.nz)
        self.draw_slices()
        self._save_soon()

    def _press(self, e):
        if not self.ready:
            return
        self.press_at = (e.x, e.y)
        self.press_shift = bool(getattr(e, "state", 0) & 0x0001)
        if self.mode.get() == "3d":
            # (a click, the mouse not moving: selects pieces, as in the slices; a drag turns the stack)
            self.drag = (e.x, e.y)
            self.pending_pick = "3d"
            return
        name = self._panel_at(e.x, e.y)
        self.drag = name
        # (on a surface piece: a click selects or unselects it, and doesn't move the point; a drag still moves it)
        self.pending_pick = self._piece_at(e.x, e.y)
        if name and self.pending_pick is None:
            self._set_point_from(name, e.x, e.y)

    def _motion(self, e):
        if not self.ready or self.drag is None:
            return
        if self.mode.get() == "3d":
            if self.pending_pick is not None:
                if abs(e.x - self.press_at[0]) + abs(e.y - self.press_at[1]) <= 3:
                    return
                self.pending_pick = None
                self.hover = None
            x0, y0 = self.drag
            self.rot = turn(self.rot, e.x - x0, e.y - y0)
            self.drag = (e.x, e.y)
            self.draw_3d(final=False)
            self._settle()
        else:
            if self.pending_pick is not None:
                if abs(e.x - self.press_at[0]) + abs(e.y - self.press_at[1]) <= 3:
                    return
                self.pending_pick = None
            self._set_point_from(self.drag, e.x, e.y)

    def _release(self, _e):
        self.drag = None
        pick, self.pending_pick = self.pending_pick, None
        if pick is None:
            return
        if self.mode.get() == "slices":
            self._click_piece(pick, self.press_shift)
        elif pick == "3d" and self.style.get() == "surface":
            self._click_piece(self._piece_at_3d(*self.press_at), self.press_shift)

    def _settle(self):
        if self.settle_job is not None:
            self.win.after_cancel(self.settle_job)
        self.settle_job = self.win.after(SETTLE_MS, self._settled)

    def _settled(self):
        self.settle_job = None
        self._save_soon()                                    # (the turn or zoom)
        if not self.closed and self.mode.get() == "3d":
            self.draw_3d(final=True)

    def _wheel(self, e):
        if not self.ready:
            return
        if self.mode.get() == "3d":
            self.zoom = min(max(self.zoom * (1.15 if e.delta > 0 else 1 / 1.15), 0.3), 12)
            self.draw_3d(final=False)
            self._settle()
        else:
            self.step_z(-1 if e.delta > 0 else 1)

    def step_z(self, dz):
        if not self.ready or self.mode.get() != "slices":
            return
        self.point[2] = min(max(self.point[2] + dz, 0), self.data.entry.nz - 1)
        self.draw_slices()
        self._save_soon()


# -------------------------------------------------------------------------------------------------------------------------- analysis

class DistanceWindow:
    """The Analysis group's "Distances between objects...": a floating window. For each object (a connected piece of a channel's
    surfaces, as Surface levels and Smoothing make them, in the 3D copy) of the Target channel, the distance from its nearest point to
    the nearest point of any object of the Adjacent channel: 0 where they touch or overlap (nearest_distances). A histogram of them,
    a summary, and Save CSV (one row per object). Calculated when asked (Calculate), with the levels as they are then."""

    def __init__(self, owner):
        self.owner = owner
        self.result = None                  # (the last calculation: dict, see _calculated)
        self.busy = False
        self.closed = False
        win = self.win = tk.Toplevel(owner.win)
        win.title("Distances between objects")
        win.transient(owner.win)
        win.protocol("WM_DELETE_WINDOW", self.close)
        owner.win.update_idletasks()
        win.geometry(f"640x560+{owner.win.winfo_rootx() + max(0, owner.win.winfo_width() - 700)}+{owner.win.winfo_rooty() + 60}")
        names = [ch.name for ch in owner.entry.channels]
        nc = len(names)
        self.names = names
        top = ttk.Frame(win, padding=(10, 8, 10, 4))
        top.pack(side=tk.TOP, fill=tk.X)
        saved = owner.analysis_saved
        self.target = tk.StringVar(value=saved.get("target") if saved.get("target") in names else names[0])
        self.adjacent = tk.StringVar(value=saved.get("adjacent") if saved.get("adjacent") in names else
                                     (names[min(2, nc - 1)] if nc > 1 else names[0]))
        for col, (text, var, tip) in enumerate((("Target", self.target, "each of its objects is measured"),
                                                ("Adjacent", self.adjacent, "to the nearest of its objects"))):
            ttk.Label(top, text=text).grid(row=0, column=2 * col, sticky=tk.W, padx=(0 if col == 0 else 16, 6))
            cb = ttk.Combobox(top, textvariable=var, values=names, state="readonly", width=18)
            cb.grid(row=0, column=2 * col + 1, sticky=tk.W)
        row = ttk.Frame(win, padding=(10, 2, 10, 4))
        row.pack(side=tk.TOP, fill=tk.X)
        ttk.Label(row, text="Leave out target objects smaller than").pack(side=tk.LEFT)
        self.min_um3 = tk.StringVar(value=str(saved.get("min_um3", "0")))
        ttk.Spinbox(row, from_=0, to=1e6, increment=1, textvariable=self.min_um3, width=7).pack(side=tk.LEFT, padx=4)
        ttk.Label(row, text="um3").pack(side=tk.LEFT)
        ttk.Label(row, text="Bins").pack(side=tk.LEFT, padx=(24, 4))
        self.log_bins = tk.BooleanVar(value=bool(saved.get("log_bins", False)))
        for text, val in (("Linear", False), ("Log", True)):
            ttk.Radiobutton(row, text=text, variable=self.log_bins, value=val,
                            command=self._redraw).pack(side=tk.LEFT, padx=(0, 6))
        buttons = ttk.Frame(win, padding=(10, 4, 10, 4))
        buttons.pack(side=tk.TOP, fill=tk.X)
        self.calc_button = ttk.Button(buttons, text="Calculate", command=self.calculate)
        self.calc_button.pack(side=tk.LEFT)
        self.save_button = ttk.Button(buttons, text="Save CSV...", command=self.save_csv, state=tk.DISABLED)
        self.save_button.pack(side=tk.LEFT, padx=(8, 0))
        self.summary = ttk.Label(win, text="Choose the channels, then Calculate. Objects are each channel's surfaces' connected pieces "
                                           "at its Surface level (and the Smoothing), as the slices' and 3D view's Surfaces show them.",
                                 wraplength=610, justify=tk.LEFT, padding=(10, 4))
        self.summary.pack(side=tk.TOP, fill=tk.X)
        self.plot_host = ttk.Frame(win, padding=(6, 0, 6, 6))
        self.plot_host.pack(side=tk.TOP, fill=tk.BOTH, expand=True)
        self.figure = self.plot = None
        for v in (self.target, self.adjacent, self.min_um3, self.log_bins):
            v.trace_add("write", lambda *_a: owner._save_soon())

    def settings(self):
        return {"target": self.target.get(), "adjacent": self.adjacent.get(), "min_um3": self.min_um3.get(),
                "log_bins": bool(self.log_bins.get())}

    def close(self):
        if not self.closed:
            self.owner.analysis_saved = self.settings()
        self.closed = True
        try:
            self.win.destroy()
        except tk.TclError:
            pass

    def _channel(self, name):
        return self.names.index(name)

    def calculate(self):
        o = self.owner
        if self.busy:
            return
        if not o.ready:
            self.summary.config(text="The stack is still being read: try again once it is in.")
            return
        t, a = self._channel(self.target.get()), self._channel(self.adjacent.get())
        if t == a:
            self.summary.config(text="Choose two different channels.")
            return
        off = [self.names[c] for c in (t, a) if not o.on[c].get()]
        if off:
            self.summary.config(text=f"{' and '.join(off)} {'is' if len(off) == 1 else 'are'} switched off: tick "
                                     f"{'it' if len(off) == 1 else 'them'} under Display first.")
            return
        try:
            min_um3 = max(0.0, float(self.min_um3.get() or 0))
        except ValueError:
            self.summary.config(text="The smallest size is not a number.")
            return
        self.win.config(cursor="watch")
        self.summary.config(text="Finding the objects ...")
        self.win.update_idletasks()
        try:
            got_t, got_a = o._pieces(t), o._pieces(a)
        finally:
            self.win.config(cursor="")
        if got_t is None or got_a is None:
            self.summary.config(text="Objects can't be found without scipy.")
            return
        spacing = o._spacing()
        voxel = spacing[0] * spacing[1] * spacing[2]
        labels, other = got_t[0], got_a[0] > 0
        settings = {"target": self.names[t], "adjacent": self.names[a], "target_level": float(o.thresh[t].get()),
                    "adjacent_level": float(o.thresh[a].get()), "smoothing_um": round(float(o.smooth_um.get()), 1),
                    "voxel_um": spacing, "min_um3": min_um3, "n_adjacent": int(len(got_a[1]) - 1)}
        min_vox = max(1, math.ceil(min_um3 / voxel - 1e-9))
        self.busy = True
        self.calc_button.state(["disabled"])
        self.win.config(cursor="watch")
        self.summary.config(text="Measuring the distances ...")
        out = {}

        def work():                          # (a thread: no Tk here)
            try:
                res = nearest_distances(labels, other, spacing, min_vox)
                if res is not None:
                    from scipy import ndimage
                    ids = res[0]
                    out["centres"] = np.array(ndimage.center_of_mass(np.ones_like(labels, np.uint8), labels, ids)) \
                        if len(ids) else np.zeros((0, 3))
                out["res"] = res
            except Exception as e:           # (e.g. out of memory on a very large copy)
                out["error"] = e

        th = threading.Thread(target=work, daemon=True)
        th.start()

        def poll():
            if self.closed:
                return
            if th.is_alive():
                self.win.after(100, poll)
                return
            self.busy = False
            self.calc_button.state(["!disabled"])
            self.win.config(cursor="")
            if "error" in out:
                self.summary.config(text=f"The distances could not be measured: {out['error']}")
                return
            if out["res"] is None:
                self.summary.config(text="Distances can't be measured without scipy.")
                return
            ids, gaps, sizes = out["res"]
            self._calculated(dict(settings, ids=ids, gaps=gaps, voxels=sizes, volume_um3=sizes * voxel, centres=out["centres"]))
        self.win.after(100, poll)

    def _calculated(self, r):
        self.result = r
        gaps, n = r["gaps"], len(r["gaps"])
        sx, sy, sz = r["voxel_um"]
        head = (f"{r['target']} objects: {n}" + (f" (of at least {r['min_um3']:g} um3)" if r["min_um3"] > 0 else "") +
                f"; {r['adjacent']} objects: {r['n_adjacent']}.")
        if n == 0:
            self.summary.config(text=head + " Nothing to measure: lower the target's Surface level or the smallest size.")
        elif not np.isfinite(gaps).any():
            self.summary.config(text=head + f" No {r['adjacent']} objects at its Surface level: nothing to measure to.")
        else:
            touch = int((gaps == 0).sum())
            self.summary.config(text=head + f"  Touching or overlapping (0 um): {touch} ({touch / n:.0%}).  Median {np.median(gaps):.2f} um, "
                                f"mean {gaps.mean():.2f} um, largest {gaps.max():.2f} um.\nLevels {r['target']} {r['target_level']:.0%}, "
                                f"{r['adjacent']} {r['adjacent_level']:.0%}; smoothing {r['smoothing_um']:.1f} um; voxels "
                                f"{sx:.2f} x {sy:.2f} x {sz:.2f} um (distances are to about a voxel).")
        self.save_button.state(["!disabled"] if n else ["disabled"])
        self._draw(r)

    def _redraw(self):
        if self.result is not None:
            self._draw(self.result)

    def _draw(self, r):
        from matplotlib.figure import Figure
        from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
        style = ttk.Style()
        def rgb(name, default):              # (a Tk colour, "SystemButtonFace" too, as matplotlib takes it)
            try:
                return tuple(v / 65535 for v in self.win.winfo_rgb(name or default))
            except tk.TclError:
                return default
        bg = rgb(style.lookup("TFrame", "background"), "#ffffff")
        fg = rgb(style.lookup("TLabel", "foreground"), "#000000")
        if self.figure is None:
            self.figure = Figure(figsize=(6, 3.6), dpi=96)
            self.plot = FigureCanvasTkAgg(self.figure, master=self.plot_host)
            self.plot.get_tk_widget().pack(fill=tk.BOTH, expand=True)
        fig = self.figure
        fig.clear()
        fig.set_facecolor(bg)
        ax = fig.add_subplot(111)
        ax.set_facecolor(bg)
        for side in ax.spines.values():
            side.set_color(fg)
        ax.tick_params(colors=fg)
        gaps = r["gaps"][np.isfinite(r["gaps"])]
        color = self.owner.color(self.owner.entry.channels[self._channel(r["target"])].lut)
        if self.log_bins.get():
            # (0 um, touching or overlapping, has no place on a log axis: it is counted in a note instead)
            pos = gaps[gaps > 0]
            if len(pos):
                lo, hi = float(pos.min()), float(pos.max())
                if hi <= lo:
                    lo, hi = lo / 1.5, hi * 1.5
                n_bins = int(np.clip(len(np.histogram_bin_edges(np.log10(pos), bins="auto")) - 1, 5, 60))
                ax.hist(pos, bins=np.geomspace(lo, hi, n_bins + 1), color=color, edgecolor=bg, linewidth=0.5)
            ax.set_xscale("log")
            from matplotlib.ticker import FuncFormatter
            plain = FuncFormatter(lambda v, _: f"{v:g}")
            ax.xaxis.set_major_formatter(plain)
            ax.xaxis.set_minor_formatter(FuncFormatter(    # (minor ticks: only 2, 3 and 5 in each decade, to keep clear)
                lambda v, _: f"{v:g}" if v > 0 and round(v / 10 ** math.floor(math.log10(v) + 1e-9)) in (2, 3, 5) else ""))
            touch = int((gaps == 0).sum())
            if touch:
                ax.text(0.99, 0.97, f"{touch} touching (0 um) not shown", transform=ax.transAxes,
                        ha="right", va="top", color=fg, fontsize=8)
        else:
            if len(gaps):
                hi = float(gaps.max())
                edges = np.histogram_bin_edges(gaps, bins="auto", range=(0, hi if hi > 0 else 1))
                if len(edges) > 61:
                    edges = np.linspace(0, hi, 61)
                ax.hist(gaps, bins=edges, color=color, edgecolor=bg, linewidth=0.5)
            ax.set_xlim(left=0)
        ax.set_xlabel(f"Distance to the nearest {r['adjacent']} object (um)", color=fg)
        ax.set_ylabel(f"{r['target']} objects", color=fg)
        fig.tight_layout()
        self.plot.draw()

    def save_csv(self):
        r = self.result
        if r is None:
            return
        from tkinter import filedialog
        import csv
        stem = f"{self.owner.entry.name}_{r['target']}_to_{r['adjacent']}_distances".replace("/", "-").replace("\\", "-")
        path = filedialog.asksaveasfilename(parent=self.win, title="Save the distances", defaultextension=".csv",
                                            initialfile=stem + ".csv", filetypes=[("CSV", "*.csv")])
        if not path:
            return
        sx, sy, sz = r["voxel_um"]
        with open(path, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["object", "voxels", "volume_um3", "centre_x_um", "centre_y_um", "centre_z_um",
                        f"distance_to_{r['adjacent']}_um"])
            for i, (lab, vox, vol, (cz, cy, cx), gap) in enumerate(zip(r["ids"], r["voxels"], r["volume_um3"], r["centres"], r["gaps"])):
                w.writerow([i + 1, int(vox), f"{vol:.3f}", f"{cx * sx:.2f}", f"{cy * sy:.2f}", f"{cz * sz:.2f}",
                            "" if not np.isfinite(gap) else f"{gap:.3f}"])
        self.summary.config(text=self.summary.cget("text").split("\nSaved")[0] + f"\nSaved {path}")

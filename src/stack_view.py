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
                       The thresholds are either % of display (of each channel's shown levels) or x noise (noises above its
                       background, both measured after Sharpen and Smoothing: the viewer's levels then don't matter; noise_copy).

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
NOISE_K = (1.0, 30.0, 5.0)            # Surface levels in "x noise": the slider (from, to, start), noises above the background
NOISE_SPAN = (3.0, 40.0)              # ... the surfaces' copy then spans the background less 3 noises to the background plus 40
NEAR_ALPHA = 0.5          # ... the nearest one's strength (screen blend); farther ones fall off in steps to 0 past the range
SAVE_MS = 1500            # settings are saved to the .project3d file this long after the last change
STALE_CHECK_MS = 400      # the distances window checks this often whether its numbers are still those of the settings now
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

def view_px_per_um(shape, spacing, out_w, out_h, zoom, perspective):
    """Picture pixels per um at the depth of the point the view is aimed at (the middle of the picture; everywhere without
    perspective)."""
    nz, h, w = shape
    r = float(np.linalg.norm(np.array([(w - 1) * spacing[0], (h - 1) * spacing[1], (nz - 1) * spacing[2]]) / 2)) or 1.0
    m = min(out_w, out_h) / 2
    if perspective:
        return zoom * m / math.tan(math.radians(FOV / 2)) / (r / math.sin(math.radians(FOV / 2)))
    return zoom * m / r


def clamp_pan(pan, shape, spacing):
    """pan (um, from the stack's centre) kept within the stack's bounding sphere: the eye then stays outside it."""
    nz, h, w = shape
    r = float(np.linalg.norm(np.array([(w - 1) * spacing[0], (h - 1) * spacing[1], (nz - 1) * spacing[2]]) / 2)) or 1.0
    pan = np.asarray(pan, float)
    n = float(np.linalg.norm(pan))
    return pan * (r / n) if n > r else pan


def _camera(rot, shape, spacing, out_w, out_h, zoom, perspective=False, pan=None):
    """The rays of the 3D picture, one per pixel (column j, row i): it starts at origin + j * du + i * dv (voxel coordinates x, y, z) and
    goes along dir0 + j * ddu + i * ddv (um, not normalised), in steps of step_um, at most `steps`. The stack is centred, seen along the
    view's z (into the screen) after `rot` (3 x 3, world -> view). spacing: (x, y, z) size of a voxel in um. Without perspective the rays
    are parallel (each its own start); with it they all start at the eye, FOV degrees across the stack's bounding sphere at zoom 1.
    pan: (x, y, z) um, where the view is aimed (the middle of the picture, and what turning turns about) from the stack's centre;
    None: the centre. Returns (origin, du, dv, dir0, ddu, ddv, to_vox, steps, step_um, project): project(points um, relative to the stack's centre,
    (n, 3)) -> picture (column, row), for the outline."""
    nz, h, w = shape
    sx, sy, sz = spacing
    half = np.array([(w - 1) * sx, (h - 1) * sy, (nz - 1) * sz]) / 2
    r = float(np.linalg.norm(half)) or 1.0                  # (the bounding sphere's radius, um)
    pan = np.zeros(3) if pan is None else np.asarray(pan, float)
    aim = half + pan                                        # (the point aimed at, um from voxel 0's centre)
    reach = r + float(np.linalg.norm(pan))                  # (from there, the farthest part of the stack)
    inv = rot.T                                             # view -> world
    to_vox = np.array([1 / sx, 1 / sy, 1 / sz])
    right, down, ahead = inv[:, 0], inv[:, 1], inv[:, 2]
    cx, cy = out_w / 2, out_h / 2
    step_um = min(sx, sy, sz) * 0.8
    if perspective:
        dist = r / math.sin(math.radians(FOV / 2))          # (the eye from the centre: the sphere just fits the view at zoom 1)
        f = zoom * min(cx, cy) / math.tan(math.radians(FOV / 2))   # (picture pixels per unit of tangent)
        eye = aim - ahead * dist
        origin, du, dv = eye * to_vox, np.zeros(3), np.zeros(3)
        dir0, ddu, ddv = ahead - right * cx / f - down * cy / f, right / f, down / f
        steps = int((dist + reach) / step_um) + 2

        def project(p):
            v = (p - pan) @ rot.T
            depth = np.maximum(v[:, 2] + dist, 1e-6)
            return np.stack([cx + f * v[:, 0] / depth, cy + f * v[:, 1] / depth], axis=1)
    else:
        ppu = zoom * min(cx, cy) / r                        # (picture pixels per um)
        corner = -right * cx / ppu - down * cy / ppu - ahead * reach
        origin, du, dv = (corner + aim) * to_vox, right / ppu * to_vox, down / ppu * to_vox
        dir0, ddu, ddv = ahead.copy(), np.zeros(3), np.zeros(3)
        steps = int(2 * reach / step_um) + 2

        def project(p):
            v = (p - pan) @ rot.T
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


def background_noise(values, floor=None):
    """The background and noise of intensities (any shape): the background the median, the noise a Gaussian's sigma from the spread
    of the values below it (1.4826 times their median distance below it); both found again among the values no more than 3 noises
    above the background, until that settles, so that bright structure, however much of it, isn't counted. Whole-number values
    are first spread evenly within +-0.5 (whole numbers bias the spread). Where the background is clipped (a quarter or more of the
    values at the lowest one, e.g. 0) the noise comes from the spread above the background instead. floor: that fraction if known
    (from the stack before it was smoothed: smoothing hides it). Returns (background, noise, floor) (floor high: clipped, and the
    numbers less sure)."""
    v = np.asarray(values, np.float32).ravel()
    if v.size > 4_000_000:                                  # (a regular sample is plenty, and quicker)
        v = v[::v.size // 2_000_000]
    if not v.size:
        return 0.0, 1.0, 0.0
    if floor is None:
        floor = float(np.mean(v <= v.min()))
    if np.array_equal(v, np.rint(v)):
        v = v + np.random.default_rng(RANDOM_SEED).uniform(-0.5, 0.5, v.size).astype(np.float32)
    upper = floor >= 0.25
    keep, bg, noise = v, 0.0, 0.0
    for _ in range(10):
        bg = float(np.median(keep))
        side = keep[keep > bg] - bg if upper else bg - keep[keep < bg]
        noise = 1.4826 * float(np.median(side)) if side.size else 0.0
        if noise <= 0:
            break
        new = v[v <= bg + 3 * noise]
        if new.size == keep.size:
            break
        keep = new
    if noise <= 0:
        noise = float(v.std()) or 1.0
    return bg, noise, floor


def noise_copy(stack, b, h2, w2, sigma_um, spacing):
    """Surfaces in "x noise": one channel's stack (nz, h, w), binned b x b in x and y to (nz, h2, w2) as the 3D copy is, blurred by
    Smoothing (as smoothed() does), its background and noise measured (background_noise) after both, and put on a 0-255 scale
    from the background less NOISE_SPAN[0] noises to the background plus NOISE_SPAN[1]: (copy uint8, background, noise, floor), the
    background and noise in the stack's own units. A level of k noises is then (k + NOISE_SPAN[0]) * 255 / sum(NOISE_SPAN) there,
    whatever the stack's brightness or the viewer's levels."""
    nz = stack.shape[0]
    sample = stack[:, ::4, ::4]
    floor = float(np.mean(sample <= sample.min())) if sample.size else 0.0      # (clipped background: as read, before blurring)
    a = np.empty((nz, h2, w2), np.float32)
    for z in range(nz):
        p = stack[z, :h2 * b, :w2 * b].astype(np.float32)
        a[z] = p.reshape(h2, b, w2, b).mean(axis=(1, 3)) if b > 1 else p
    if sigma_um > 0:
        try:
            from scipy import ndimage
            sx, sy, sz = spacing
            a = ndimage.gaussian_filter(a, (sigma_um / sz, sigma_um / sy, sigma_um / sx), mode="nearest")
        except ImportError:
            pass
    bg, noise, floor = background_noise(a, floor)
    lo, span = bg - NOISE_SPAN[0] * noise, (NOISE_SPAN[0] + NOISE_SPAN[1]) * noise
    a -= lo
    a *= 255.0 / span
    np.clip(a, 0, 255, out=a)
    return np.rint(a).astype(np.uint8), bg, noise, floor


def noise_threshold(k):
    """A level of k noises above the background, on noise_copy()'s 0-255 scale."""
    return (float(k) + NOISE_SPAN[0]) * 255.0 / (NOISE_SPAN[0] + NOISE_SPAN[1])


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


def _camera_on(rot, shape, spacing, out_w, out_h, zoom, perspective, canvas=None, pan=None):
    """As _camera, for a picture of out_w x out_h that will be stretched to canvas (cw, ch) (a smaller one, drawn while the mouse
    moves): its pixels' rays are those through the same places as the full picture's, so that the two line up exactly. Its pixel j
    covers the canvas from j * cw / out_w to (j + 1) * cw / out_w: its centre is the canvas's pixel (j + 0.5) * cw / out_w - 0.5
    (as PIL stretches). canvas None, or the same size: _camera itself."""
    if canvas is None or tuple(canvas) == (out_w, out_h):
        return _camera(rot, shape, spacing, out_w, out_h, zoom, perspective, pan)
    cw, ch = canvas
    origin, du, dv, dir0, ddu, ddv, to_vox, steps, step_um, project = _camera(rot, shape, spacing, cw, ch, zoom, perspective, pan)
    ax, ay = cw / out_w, ch / out_h
    bx, by = 0.5 * ax - 0.5, 0.5 * ay - 0.5
    return (origin + bx * du + by * dv, du * ax, dv * ay, dir0 + bx * ddu + by * ddv, ddu * ax, ddv * ay, to_vox, steps, step_um,
            project)


def render_surface(vol, brick, colors, thr, rot, spacing, out_w, out_h, zoom=1.0, perspective=True, marks=None, canvas=None,
                   pan=None):
    """The surfaces picture of vol (as smoothed() gives it), (out_h, out_w, 3) uint8: see _surface_numba. thr: per channel, 0-255.
    marks: None, or (nc, nz, h, w) uint8: 1 selected pieces (drawn SELECTED), 2 the piece under the mouse (lighter). canvas: see
    _camera_on."""
    cam = _camera_on(rot, vol.shape[1:], spacing, out_w, out_h, zoom, perspective, canvas, pan)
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


def pick_surface(vol, brick, thr, rot, spacing, out_w, out_h, zoom, sx, sy, perspective=True, pan=None):
    """The surface point seen at picture pixel (sx, sy) of render_surface(... out_w, out_h, zoom): (channel, (x, y, z) voxel
    coordinates, between voxels) or None."""
    origin, du, dv, dir0, ddu, ddv, to_vox, steps, step_um, _ = _camera(rot, vol.shape[1:], spacing, out_w, out_h, zoom, perspective, pan)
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


N_RANDOM = 10000          # random points measured for the distances' chance comparison (see centroid_distances)
RANDOM_SEED = 0
CHANCE_DRAWS = 2000         # (samples of as many random points as objects, for the chance curve's 95% band)           # always the same points: the same stack and levels give the same numbers each time


def _box_distances(points, mask, spacing):
    """The distance in um from each point ((n, 3) z, y, x in voxels, continuous), none of them inside mask, to the nearest of mask's
    voxels, taken as boxes of spacing (x, y, z) um; inf when mask is empty.
    (Exact: only mask's outer voxels can be nearest to a point outside it; the nearest of those by centre is found with a k-d tree,
    and every box whose centre is within that distance plus half a voxel's diagonal is then measured as a box.)"""
    from scipy import ndimage
    from scipy.spatial import cKDTree
    if not len(points):
        return np.zeros(0)
    if not mask.any():
        return np.full(len(points), np.inf)
    sx, sy, sz = spacing
    s = np.array([sz, sy, sx], float)
    shell = np.argwhere(mask & ~ndimage.binary_erosion(mask))
    tree = cKDTree(shell * s)
    near, _ = tree.query(points * s)
    out = np.empty(len(points))
    for k, cand in enumerate(tree.query_ball_point(points * s, near + 0.5 * np.linalg.norm(s))):
        box = np.maximum(np.abs(shell[cand] - points[k]) - 0.5, 0) * s
        out[k] = np.sqrt((box ** 2).sum(1)).min()
    return out


def _point_distances(points, other_mask, spacing):
    """The signed distance in um from each point ((n, 3) z, y, x in voxels, continuous) to the surface of other_mask (nz, h, w bool),
    its voxels taken as boxes of spacing (x, y, z) um: outside it, the distance to its nearest point (positive); inside it (the
    voxel the point is in is one of its), minus the distance to the nearest voxel that is not (how deep inside: negative). inf when
    other_mask is empty (-inf inside one filling the stack). Needs scipy."""
    points = np.asarray(points, float).reshape(-1, 3)
    out = np.empty(len(points))
    if not len(points):
        return out
    vox = np.clip(np.floor(points + 0.5).astype(int), 0, np.array(other_mask.shape) - 1)     # (the voxel each point is in)
    inside = other_mask[vox[:, 0], vox[:, 1], vox[:, 2]]
    out[~inside] = _box_distances(points[~inside], other_mask, spacing)
    if inside.any():
        out[inside] = -_box_distances(points[inside], ~other_mask, spacing)
    return out


def random_anywhere(shape, n, seed=RANDOM_SEED):
    """n points ((n, 3) z, y, x in voxels, continuous) placed evenly at random anywhere in a stack of `shape` (nz, h, w); the same
    ones for the same seed."""
    return np.random.default_rng(seed).random((max(0, n), 3)) * np.array(shape) - 0.5


def random_jittered(centres, shape, spacing, n, radius_um, seed=RANDOM_SEED, avoid=None):
    """n points ((n, 3) z, y, x in voxels, continuous), each a target centre ((m, 3) z, y, x in voxels) picked at random, moved by
    a random offset evenly spread within a ball of radius_um; those landing outside the stack (or inside `avoid`, a bool mask) drawn
    again. So chance follows where the targets actually are, not empty parts of the stack. The same ones for the same seed and
    inputs; none if there are no centres (or nowhere to put them)."""
    centres = np.asarray(centres, float).reshape(-1, 3)
    rng = np.random.default_rng(seed)
    out = np.zeros((0, 3))
    if n <= 0 or not len(centres):
        return out
    sx, sy, sz = spacing
    s = np.array([sz, sy, sx], float)
    hi = np.array(shape) - 0.5
    for _ in range(200):                    # (drawn in batches until there are enough; gives up only if almost all are rejected)
        need = n - len(out)
        if need <= 0:
            break
        k = need * 2 + 16
        d = rng.normal(size=(k, 3))
        d /= np.linalg.norm(d, axis=1, keepdims=True)
        pts = centres[rng.integers(0, len(centres), k)] + d * (radius_um * rng.random((k, 1)) ** (1 / 3)) / s
        good = ((pts >= -0.5) & (pts < hi)).all(1)
        if avoid is not None:
            vox = np.clip(np.floor(pts + 0.5).astype(int), 0, np.array(shape) - 1)
            good &= ~avoid[vox[:, 0], vox[:, 1], vox[:, 2]]
        out = np.concatenate([out, pts[good]])
    return out[:n]


def _random_outside(other_mask, n, seed=RANDOM_SEED):
    """n points ((n, 3) z, y, x in voxels, continuous) placed evenly at random in the stack but never inside other_mask (a point is in
    the voxel it rounds to); the same ones for the same seed and mask. Fewer (none) only if other_mask fills the stack."""
    rng = np.random.default_rng(seed)
    shape = np.array(other_mask.shape)
    out = np.zeros((0, 3))
    if n <= 0 or other_mask.all():
        return out
    while len(out) < n:                     # (drawn in batches, those inside other_mask dropped, until there are enough)
        need = n - len(out)
        free = max(1e-3, 1.0 - float(other_mask.mean()))
        pts = rng.random((int(need / free * 1.1) + 16, 3)) * shape - 0.5
        vox = np.clip(np.floor(pts + 0.5).astype(int), 0, shape - 1)
        out = np.concatenate([out, pts[~other_mask[vox[:, 0], vox[:, 1], vox[:, 2]]]])
    return out[:n]


def centroid_distances(target_labels, other_mask, spacing, min_voxels=1, n_random=0, seed=RANDOM_SEED):
    """Analysis: for each piece of target_labels (nz, h, w int, 0 outside), the distance in um from its centroid (the mean of its
    voxels' centres: a point, so that it moves little when the target's level changes how far the piece reaches) to the nearest point
    of other_mask (nz, h, w bool), its voxels taken as boxes of spacing (x, y, z) um: negative where the centroid is inside one (how deep). Pieces of
    fewer than min_voxels voxels are left out. And the same for n_random points placed at random (evenly, anywhere in the stack
    outside other_mask; the same ones for the same seed): what chance alone gives with this other_mask, so that a lower adjacent
    level, which brings every distance down, brings these down with them. Returns (piece labels, their distances um, their voxel counts, their centroids
    (z, y, x) in voxels, the random points' distances um), or None without scipy; distances are inf when other_mask is empty."""
    try:
        from scipy import ndimage
    except ImportError:
        return None
    sizes = np.bincount(target_labels.ravel())
    ids = np.nonzero(sizes >= max(1, min_voxels))[0]
    ids = ids[ids > 0]
    centres = (np.array(ndimage.center_of_mass(target_labels > 0, target_labels, ids), float).reshape(-1, 3) if len(ids)
               else np.zeros((0, 3)))
    random_points = _random_outside(other_mask, n_random, seed)
    both = _point_distances(np.concatenate([centres, random_points]), other_mask, spacing)
    return ids, both[:len(ids)], sizes[ids], centres, both[len(ids):]


def chance_comparison(gaps, random_gaps):
    """How the objects' distances compare with the random points': dict of
      percentiles: each object's place among the random points (the fraction of them nearer, ties counted half): even between 0 and 1
                   by chance, low where objects lie nearer than chance;
      median_ratio: the objects' median over the random points' (None when the random median is 0);
      inside, inside_random: the fraction inside an adjacent object (below 0 um), objects and random points;
      p_closer: one-sided Mann-Whitney p that the objects lie nearer than random points (None without scipy.stats or data)."""
    gaps, rnd = np.asarray(gaps, float), np.sort(np.asarray(random_gaps, float))
    rnd = rnd[np.isfinite(rnd)]
    out = {"percentiles": np.full(len(gaps), np.nan), "median_ratio": None, "inside": None, "inside_random": None, "p_closer": None}
    ok = np.isfinite(gaps)
    if not len(rnd) or not ok.any():
        return out
    below = np.searchsorted(rnd, gaps[ok], "left")
    same = np.searchsorted(rnd, gaps[ok], "right") - below
    out["percentiles"][ok] = (below + 0.5 * same) / len(rnd)
    med_r = float(np.median(rnd))
    med_o = float(np.median(gaps[ok]))
    out["median_ratio"] = med_o / med_r if med_r > 0 and med_o >= 0 else None      # (a ratio only of two distances outside)
    out["inside"], out["inside_random"] = float((gaps[ok] < 0).mean()), float((rnd < 0).mean())
    try:
        from scipy.stats import mannwhitneyu
        out["p_closer"] = float(mannwhitneyu(gaps[ok], rnd, alternative="less").pvalue)
    except Exception:                       # (no scipy.stats, or all values the same)
        pass
    return out


def render(vol, colors, rot, spacing, out_w, out_h, zoom=1.0, mode=0, density=1.0, smooth=True, perspective=True, canvas=None,
           pan=None):
    """The 3D picture of vol (nc, nz, h, w uint8) seen after rotation `rot` (world -> view), (out_h, out_w, 3) uint8. spacing: a
    voxel's (x, y, z) size in um. mode 0 translucent, 1 maximum intensity. canvas: see _camera_on."""
    cam = _camera_on(rot, vol.shape[1:], spacing, out_w, out_h, zoom, perspective, canvas, pan)
    colors = np.ascontiguousarray(colors, np.float32)
    if numba is not None:
        origin, du, dv, dir0, ddu, ddv, to_vox, steps, step_um, _ = cam
        f8 = lambda a: np.ascontiguousarray(a, np.float64)        # noqa: E731
        return _render_numba(vol, colors, f8(origin), f8(du), f8(dv), f8(dir0), f8(ddu), f8(ddv), f8(to_vox), steps, out_w, out_h,
                             mode, float(density), float(step_um), bool(smooth))
    return _render_numpy(vol, colors, cam, out_w, out_h, mode, density)


def box_lines(rot, shape, spacing, out_w, out_h, zoom=1.0, perspective=True, pan=None):
    """The stack's outline in the 3D picture: 12 lines ((x0, y0), (x1, y1)) in picture pixels; the first 4 those of plane 1's face."""
    project = _camera(rot, shape, spacing, out_w, out_h, zoom, perspective, pan)[-1]
    nz, h, w = shape
    half = np.array([(w - 1) * spacing[0], (h - 1) * spacing[1], (nz - 1) * spacing[2]]) / 2
    keys = [(x, y, z) for x in (0, 1) for y in (0, 1) for z in (0, 1)]
    pts = project(np.array([[(2 * x - 1), (2 * y - 1), (2 * z - 1)] for x, y, z in keys], float) * half)
    at = {k: tuple(p) for k, p in zip(keys, pts)}
    edges = [((0, 0, 0), (1, 0, 0)), ((1, 0, 0), (1, 1, 0)), ((1, 1, 0), (0, 1, 0)), ((0, 1, 0), (0, 0, 0)),
             ((0, 0, 1), (1, 0, 1)), ((1, 0, 1), (1, 1, 1)), ((1, 1, 1), (0, 1, 1)), ((0, 1, 1), (0, 0, 1)),
             ((0, 0, 0), (0, 0, 1)), ((1, 0, 0), (1, 0, 1)), ((1, 1, 0), (1, 1, 1)), ((0, 1, 0), (0, 1, 1))]
    return [(at[a], at[b]) for a, b in edges]


def nice_length(x):
    """The smallest of 1, 2, 5 x 10^k at least x (x > 0)."""
    p = 10.0 ** math.floor(math.log10(x))
    return next(m * p for m in (1, 2, 5, 10) if m * p >= x * (1 - 1e-9))


def scale_marks(rot, shape, spacing, out_w, out_h, zoom=1.0, perspective=True, bar_frac=0.2, tick_px=40, pan=None):
    """The 3D picture's scale: a bar, true at the depth of the view's middle (in perspective nearer parts look larger, farther
    smaller), and um ticks along the three edges of the outline that meet at its near corner nearest the bottom left, counted from
    that corner. The ticks are placed in 3D and drawn in the picture, so they shrink with depth as everything else does.
    Returns {"bar_um", "bar_px", "step_um", "corner" (+-1, +-1, +-1 for x, y, z), "ticks": [(x0, y0, x1, y1, major)],
    "labels": [(x, y, text)]}, in picture pixels."""
    nz, h, w = shape
    half = np.array([(w - 1) * spacing[0], (h - 1) * spacing[1], (nz - 1) * spacing[2]]) / 2
    project = _camera(rot, shape, spacing, out_w, out_h, zoom, perspective, pan)[-1]
    ppu = view_px_per_um(shape, spacing, out_w, out_h, zoom, perspective)     # (at the depth aimed at: the picture's middle)
    want = max(bar_frac * out_w / ppu, 1e-6)
    bar_um = nice_length(want)
    if bar_um > want * 1.01:                                   # (the round length at most about bar_frac of the width)
        bar_um = nice_length(bar_um * 0.4) if nice_length(bar_um * 0.4) <= want else nice_length(bar_um * 0.5)
    out ={"bar_um": bar_um, "bar_px": bar_um * ppu, "ticks": [], "labels": []}
    # (the corner: of the four nearer the eye, the one lowest and leftmost on screen)
    corners = np.array([[x, y, z] for x in (-1, 1) for y in (-1, 1) for z in (-1, 1)], float)
    depth = (corners * half) @ rot.T[:, 2]
    scr = project(corners * half)
    near = np.argsort(depth)[:4]
    k = near[np.argmax(scr[near, 1] - scr[near, 0])]
    corner = corners[k]
    out["corner"] = tuple(int(v) for v in corner)
    centre_px = project(np.zeros((1, 3)))[0]
    step = nice_length(tick_px / ppu)
    mant = round(step / 10 ** math.floor(math.log10(step) + 1e-9))
    minor = step / (4 if mant == 2 else 5)
    out["step_um"] = step
    for a in range(3):
        length = 2 * half[a]
        if length <= 0:
            continue
        unit = np.zeros(3)
        unit[a] = -corner[a]
        start = corner * half
        ends = project(np.array([start, start + unit * length]))
        sdir = ends[1] - ends[0]
        if np.hypot(*sdir) < 1e-6:
            continue
        sdir = sdir / np.hypot(*sdir)
        normal = np.array([-sdir[1], sdir[0]])
        mid = (ends[0] + ends[1]) / 2
        if np.dot(normal, mid - centre_px) < 0:                # (ticks point away from the stack)
            normal = -normal
        n_minor = int(math.floor(length / minor + 1e-9))
        ts = np.arange(n_minor + 1) * minor
        pts = project(start + unit * ts[:, None])
        gaps = np.hypot(*np.diff(pts, axis=0).T) if len(pts) > 1 else np.array([np.inf])
        if gaps.max() * (step / minor) < 6:                    # (end-on: even the major ticks would crowd)
            continue
        show_minor = gaps.min() >= 5
        majors = [i for i, t in enumerate(ts) if abs(t / step - round(t / step)) < 1e-6]
        major_gap = min((np.hypot(*(pts[j] - pts[i])) for i, j in zip(majors, majors[1:])), default=np.inf)
        labelled = major_gap >= 34
        last = majors[-1]
        for i, (t, p) in enumerate(zip(ts, pts)):
            is_major = i in majors
            if not is_major and not show_minor:
                continue
            q = p + normal * (6 if is_major else 3)
            out["ticks"].append((float(p[0]), float(p[1]), float(q[0]), float(q[1]), is_major))
            if is_major and labelled and i > 0:                # (0: once, at the corner, below)
                lp = p + normal * 15
                text = f"{t:g}" + (" um" if i == last and labelled else "")
                out["labels"].append((float(lp[0]), float(lp[1]), text))
    if out["ticks"]:
        c0 = scr[k]
        away = c0 - centre_px
        away = away / (np.hypot(*away) or 1.0)
        out["labels"].append((float(c0[0] + away[0] * 14), float(c0[1] + away[1] * 14), "0"))
    return out


def turn(rot, dx, dy, speed=0.01):
    """`rot` turned by a mouse drag of (dx, dy) screen pixels: about the screen's vertical axis for dx, its horizontal for dy. The near
    side follows the mouse (dragging right brings the left side forward), as if grabbing the front of the stack."""
    a, b = -dx * speed, dy * speed
    yaw = np.array([[math.cos(a), 0, math.sin(a)], [0, 1, 0], [-math.sin(a), 0, math.cos(a)]])
    pitch = np.array([[1, 0, 0], [0, math.cos(b), -math.sin(b)], [0, math.sin(b), math.cos(b)]])
    return pitch @ yaw @ rot


# ---------------------------------------------------------------------------------------------------------------------------- window

OPEN_WINDOWS = []          # the z-stack windows open now, to tell them (and their distances windows) apart by their titles


def _exists(win):
    try:
        return bool(win.winfo_exists())
    except tk.TclError:
        return False


def _experiment(source):
    return os.path.splitext(os.path.basename(source))[0] if source else ""


def _retitle_all():
    """Every open z-stack window's title, and its distances window's: the section's name; its experiment's too while another open
    window shows a section of the same name from another experiment; and "(2)", "(3)" ... for a second, third window on the same
    section (numbers kept while open: never renumbered)."""
    for w in OPEN_WINDOWS:
        w._retitle()


class StackWindow:
    """The window. viewer: what it needs from the xlef viewer: read_plane(entry, z, c), make_luts(channels, settings) and
    composite(arrays, luts) (its 2D drawing), color(lut name) -> (r, g, b) 0-1, and place(window) (on the viewer's monitor).
    settings: per channel {"on", "lo", "hi"}, as the viewer shows it now. z: the plane to start at. source: the .xlef (or .lif, .vsi)
    the image is in: its .project3d file keeps this window's settings (None: not kept)."""

    def __init__(self, parent, entry, settings, z, read_plane, make_luts, composite, color, place, source=None):
        self.entry, self.make_luts, self.composite, self.color = entry, make_luts, composite, color
        self.data = StackData(entry, read_plane)
        self.win = tk.Toplevel(parent)
        self.source = source
        self.closed = False
        # (its number among the open windows of the same section: 1 for the first (not shown), 2, ... for more; kept while open)
        OPEN_WINDOWS[:] = [w for w in OPEN_WINDOWS if not w.closed and _exists(w.win)]     # (any gone without close())
        same =[w.number for w in OPEN_WINDOWS if w._section_key() == self._section_key()]
        self.number = next(n for n in range(1, len(same) + 2) if n not in same)
        OPEN_WINDOWS.append(self)
        _retitle_all()
        self.win.geometry(f"1340x820+{parent.winfo_rootx() + 80}+{parent.winfo_rooty() + 60}")
        place(self.win)
        self.win.protocol("WM_DELETE_WINDOW", self.close)
        nc = len(entry.channels)
        self.on = [tk.BooleanVar(value=bool(s["on"])) for s in settings]
        self.levels = [(float(s["lo"]), float(s["hi"])) for s in settings]
        self.gain = tk.DoubleVar(value=0.0)                 # brightness, as a power of 2 (white level / 2 ** gain)
        self.mode = tk.StringVar(value="slices")
        self.style = tk.StringVar(value="translucent")
        self.scale_on = tk.BooleanVar(value=True)           # 3D: the scale bar and the um ticks on the outline's near corner
        self.scale_view = None                              # (what the 3D picture on screen was drawn with: for the scale)
        self.fine = tk.BooleanVar(value=True)              # 3D: drawn from a copy twice as detailed in x and y (when the stack is that big)
        self.density = tk.DoubleVar(value=0.0)              # translucent: how much light is absorbed, as a power of 2
        self.thresh = [tk.DoubleVar(value=0.5) for _ in range(nc)]   # surfaces: each channel's, of its white level (0-1)
        self.level_mode = tk.StringVar(value="display")     # surfaces' levels in: "display" (thresh, of the shown levels) or "noise"
        self.noise_k = [tk.DoubleVar(value=NOISE_K[2]) for _ in range(nc)]   # ... "noise": each channel's, noises above the background
        self.noise_stats = {}                               # (per channel (background, noise, floor) of the "noise" surfaces' copy)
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
        self.pan3 = np.zeros(3)                             # 3D: where the view is aimed, um from the stack's centre
        self.vol8 = None                                    # (the 3D view's copy: made when first needed, again when levels change)
        self.vol8_key = None
        self.luts = None
        self.photo = None
        self.layout = None                                  # slices: where each panel is on the canvas
        self.sl_zoom = 1.0                                  # slices: Shift+wheel's zoom (1: the whole plane fits)
        self.sl_centre = None                               # slices, zoomed: the plane's point (x, y, plane pixels) in the middle
        self.pan_from = None
        self.drag = None
        self.render_gen = 0
        self.settle_job = None
        self.closed = False
        self.analysis = None                                # (the Analysis group's distances window, while open)
        self.analysis_saved = {}                            # (its choices, kept for when it opens again)
        self.analysis_result = None                         # (its last calculation, shown again when it opens again)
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
        ttk.Checkbutton(self.d3_bar, text="Scale", variable=self.scale_on, command=self._draw_scale).pack(side=tk.LEFT, padx=(12, 0))
        ttk.Button(self.d3_bar, text="Reset view", command=self.reset_view).pack(side=tk.LEFT, padx=(12, 0))
        ttk.Label(self.d3_bar, text="Drag to turn, Shift+drag or right-drag to pan, wheel to zoom, click to select" +("" if numba is not None else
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
        for b in (2, 3):                                    # (slices, zoomed in: the middle or right button drags the view)
            self.canvas.bind(f"<ButtonPress-{b}>", self._pan_start)
            self.canvas.bind(f"<B{b}-Motion>", self._pan)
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
        lab.pack(anchor=tk.W, pady=(0, 2))
        self.surf_widgets.append(lab)
        row = ttk.Frame(lev)
        row.pack(fill=tk.X, pady=(0, 2))
        for text, value in (("% of display", "display"), ("x noise", "noise")):
            rb = ttk.Radiobutton(row, text=text, value=value, variable=self.level_mode, command=self._level_mode_changed)
            rb.pack(side=tk.LEFT, padx=(0, 10))
            self.surf_widgets.append(rb)
        self.level_vals, self.level_scales, self.noise_labels = [], [], []
        for c, ch in enumerate(self.entry.channels):
            r, g, b = (int(v * 255) for v in self.color(ch.lut))
            row = ttk.Frame(lev)
            row.pack(fill=tk.X, pady=(4, 0))
            box = tk.Frame(row, width=12, height=12, bg=f"#{r:02x}{g:02x}{b:02x}")
            box.pack(side=tk.LEFT, padx=(0, 6))
            self.surf_swatches.append((box, f"#{r:02x}{g:02x}{b:02x}", f"#{r // 3:02x}{g // 3:02x}{b // 3:02x}"))
            name = ttk.Label(row, text=ch.name)
            name.pack(side=tk.LEFT)
            val = ttk.Label(row, text="", anchor=tk.E)
            val.pack(side=tk.RIGHT)
            self.level_vals.append(val)

            def moved(_v, c=c):
                self._show_level(c)
                self._moved()
            holder = ttk.Frame(lev)                         # (the slider in use: % of display, or noises)
            holder.pack(fill=tk.X)
            pct = ttk.Scale(holder, from_=0.02, to=0.98, variable=self.thresh[c], length=width, command=moved)
            kk = ttk.Scale(holder, from_=NOISE_K[0], to=NOISE_K[1], variable=self.noise_k[c], length=width, command=moved)
            self.level_scales.append((pct, kk))
            stat = ttk.Label(lev, text="", style="Muted.TLabel", wraplength=width, justify=tk.LEFT)
            self.noise_labels.append((stat, holder))
            self.surf_chan.append([name, val, pct, kk, stat])  # (greyed too while its channel is off under Display: redraw)
        self._level_widgets()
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
        note = ttk.Label(lev, text="For 3D Surfaces and the slices' Surfaces. In % of display, Smoothing dims the brightest parts: "
                                   "lower the levels with it. In x noise, each channel's background and noise are measured after "
                                   "Sharpen and Smoothing, and the viewer's levels and Brightness don't matter.", style="Muted.TLabel",
                         wraplength=width, justify=tk.LEFT)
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
                "mode": self.mode.get(), "style": self.style.get(), "finer": bool(self.fine.get()), "scale": bool(self.scale_on.get()),
                "opacity": round(float(self.density.get()), 3), "slice_show": self.slice_show.get(),
                "surface_levels": [round(float(v.get()), 4) for v in self.thresh], "level_mode": self.level_mode.get(),
                "noise_levels": [round(float(v.get()), 2) for v in self.noise_k], "smoothing_um": round(float(self.smooth_um.get()), 2),
                "sharpen": [{"on": bool(o.get()), "amount": round(float(a_.get()), 1), "radius_um": round(float(r.get()), 1)}
                            for o, a_, r in zip(self.sharp_on, self.sharp_amount, self.sharp_radius)],
                "range": self.near_range.get(),
                "point": [int(self.point[0] * b), int(self.point[1] * b), int(self.point[2])],      # (x, y in the image's pixels; z plane)
                "rotation": [[round(float(v), 6) for v in row] for row in np.asarray(self.rot)], "zoom": round(float(self.zoom), 4),
                "pan_um": [round(float(v), 3) for v in self.pan3],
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
            put(self.scale_on, "scale", bool)
            put(self.density, "opacity")
            put(self.smooth_um, "smoothing_um")
            put(self.near_range, "range", str)
            if st.get("level_mode") in ("display", "noise"):
                self.level_mode.set(st["level_mode"])
            if st.get("slice_show") in ("images", "surfaces", "both"):
                self._set_show(st["slice_show"])
            if same:                                         # (per channel: only if the channels are the ones saved)
                for v, x in zip(self.on, st.get("on", [])):
                    v.set(bool(x))
                for v, x in zip(self.thresh, st.get("surface_levels", [])):
                    v.set(float(x))
                for v, x in zip(self.noise_k, st.get("noise_levels", [])):
                    v.set(min(max(float(x), NOISE_K[0]), NOISE_K[1]))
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
            if isinstance(st.get("pan_um"), list) and len(st["pan_um"]) == 3:
                self.pan3 = np.array([float(v) for v in st["pan_um"]])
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
                  self.level_mode, *self.noise_k, *self.on, *self.thresh, *self.sharp_on, *self.sharp_amount, *self.sharp_radius]:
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

    def _section_key(self):
        return (os.path.normcase(os.path.abspath(self.source)) if self.source else None, self.entry.name)

    def label(self):
        """What tells this window apart from the other open ones (see _retitle_all): "Series015_Lng", "Series015_Lng (2)",
        "Series015 (Sox72C-DAT+TH)"."""
        name = self.entry.name
        if any(w is not self and w.entry.name == name and w._section_key() != self._section_key() for w in OPEN_WINDOWS):
            exp = _experiment(self.source)
            if exp:
                name += f" ({exp})"
        return name + (f" ({self.number})" if self.number > 1 else "")

    def _retitle(self):
        try:
            self.win.title(f"Z-stack: {self.label()}")
            a = getattr(self, "analysis", None)
            if a is not None and not a.closed:
                a.retitle()
        except tk.TclError:
            pass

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
        if self in OPEN_WINDOWS:
            OPEN_WINDOWS.remove(self)
            _retitle_all()                                   # (another experiment's name may not be needed now)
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
            self._show_level(c)                             # (x noise: the numbers shown only while they are the settings' now)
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
        """Per channel, its surface threshold on the surfaces' copy's 0-255 scale (999: none, the channel off). % of display: of the
        3D copy (the shown levels); x noise: of noise_copy()'s scale."""
        if self.level_mode.get() == "noise":
            return [noise_threshold(k.get()) if on.get() else 999.0 for k, on in zip(self.noise_k, self.on)]
        return [float(t.get()) * 255 if on.get() else 999.0 for t, on in zip(self.thresh, self.on)]

    def _level_text(self, c):
        """Channel c's surface level as words: "35%", or "5.0 x noise (above 14.2)" (in the stack's units, once measured)."""
        if self.level_mode.get() != "noise":
            return f"{float(self.thresh[c].get()):.0%}"
        k = float(self.noise_k[c].get())
        st = self._noise_now(c)
        return f"{k:.1f} x noise" + (f" (above {st[0] + k * st[1]:.1f})" if st else "")

    def _noise_now(self, c):
        """Channel c's (background, noise, floor) measured for the settings now, or None (not yet: the surfaces not made since)."""
        got = self.noise_stats.get(c)
        return got[1] if got is not None and self.surf is not None and got[0] == self.surf[0] == self._surface_key() else None

    def _show_level(self, c):
        """Channel c's level shown by its slider, and in x noise what it is in the stack's units."""
        noise = self.level_mode.get() == "noise"
        self.level_vals[c].config(text=f"{float(self.noise_k[c].get()):.1f} x" if noise else f"{float(self.thresh[c].get()):.0%}")
        if not noise:
            return
        st = self._noise_now(c)
        k = float(self.noise_k[c].get())
        if st is None:
            text = "Background and noise: measured when the surfaces are next drawn."
        else:
            bg, nz, floor = st
            text = f"Background {bg:.1f}, noise {nz:.2f}: above {bg + k * nz:.1f}"
            if floor > 0.2:
                text += f". {floor:.0%} of it at its lowest value (clipped): the noise may be underestimated"
        self.noise_labels[c][0].config(text=text)

    def _level_widgets(self):
        """The Surface levels' sliders for the mode in use (% of display, or noises), and in x noise each channel's noise line."""
        noise = self.level_mode.get() == "noise"
        for c, ((pct, kk), (stat, holder)) in enumerate(zip(self.level_scales, self.noise_labels)):
            pct.pack_forget()
            kk.pack_forget()
            (kk if noise else pct).pack(fill=tk.X)
            if noise:
                stat.pack(anchor=tk.W, after=holder)
            else:
                stat.pack_forget()
            self._show_level(c)

    def _level_mode_changed(self):
        """% of display <-> x noise: the sliders swapped, and the surfaces made again for it (if shown)."""
        self.hover = None
        self._level_widgets()
        if self._showing_surfaces():
            self.redraw()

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
        hit = pick_surface(svol, brick, self._thresholds(), self.rot, spacing, cw, ch, self.zoom, ex, ey, pan=self.pan3)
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
        """Slices: canvas (x, y) in view `name` as (x, y, z) in the stack (pixels of the plane, planes), the other one the point's.
        Zoomed (Shift+wheel), x and y are within the part shown (layout "win"); the strips' depth is always the whole stack."""
        d, L = self.data, self.layout
        px, py, _, _ = L[name]
        x0, y0 = L["win"][:2]
        u, v = x0 + (x - px) / L["kx"], y0 + (y - py) / L["ky"]       # (in pixels of the plane)
        per_z = L["xz"][3] / d.entry.nz                     # (canvas pixels per plane, as the strips are drawn)
        clamp = lambda a, n: min(max(a, 0), n - 1)          # noqa: E731
        X, Y, Z = self.point
        if name == "xy":
            return clamp(u, d.w), clamp(v, d.h), Z
        if name == "yz":
            return X, clamp(v, d.h), clamp((x - px) / per_z, d.entry.nz)
        return clamp(u, d.w), Y, clamp((y - py) / per_z, d.entry.nz)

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

        # (zoomed, only the part shown: the window in the copy's own pixels; the depth whole)
        wx0, wy0, wx1, wy1 = self.layout["win"] if self.layout and "win" in self.layout else (0, 0, d.w, d.h)
        fx, fy = w8 / d.w, h8 / d.h
        boxes = {"xy": (wx0 * fx, wy0 * fy, wx1 * fx, wy1 * fy), "yz": (0, wy0 * fy, nz, wy1 * fy), "xz": (wx0 * fx, 0, wx1 * fx, nz)}

        def stretch(a, size, box):
            return np.asarray(Image.fromarray(np.ascontiguousarray(a, np.float32)).resize(size, Image.BILINEAR, box=box))

        thr = self._thresholds()
        x8, y8 = min(int(x / b), w8 - 1), min(int(y / b), h8 - 1)
        out = {}
        for name, size in zip(("xy", "yz", "xz"), sizes):
            box = boxes[name]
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
                m = stretch(a, size, box) >= thr[c]
                ids = self._selected_ids(c)
                hov = self.hover[1] if self.hover and self.hover[0] == c else None
                sel = hv = None
                if ids or hov:
                    lab = self._pieces(c)[0]
                    lab = lab[z] if name == "xy" else (lab[:, :, x8].T if name == "yz" else lab[:, y8, :])
                    if ids:
                        sel = m & (stretch(np.isin(lab, list(ids)), size, box) >= 0.5)
                    if hov:
                        hv = m & (stretch(lab == hov, size, box) >= 0.5)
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
        # (the panels keep their places and sizes when zoomed: the plane shows part of itself (win), the right strip the same rows,
        # the bottom strip the same columns, both still the whole depth: kx, ky canvas pixels per pixel of the plane)
        self.layout = {"s": s, "xy": (ox, oy, W, H), "yz": (ox + W + gap, oy, Z, H), "xz": (ox, oy + H + gap, W, Z)}
        win = self._slice_window()
        x0, y0, x1, y1 = win
        kx, ky = W / (x1 - x0), H / (y1 - y0)
        self.layout.update(win=win, kx=kx, ky=ky)
        nz = d.entry.nz
        vol = self._channels()                              # (Sharpen's copies where it is on)
        xy = self._composite([v[z] for v in vol])
        yz = self._composite([np.ascontiguousarray(v[:, :, x].T) for v in vol])    # (rows y, columns z)
        xz = self._composite([v[:, y, :] for v in vol])                            # (rows z, columns x)
        big = Image.new("RGB", (cw, ch))
        smooth = Image.BILINEAR if kx < 1 else Image.NEAREST
        sizes = ((W, H), (Z, H), (W, Z))
        boxes = ((x0, y0, x1, y1), (0, y0, nz, y1), (x0, 0, x1, nz))
        views = [np.asarray(Image.fromarray(a).resize(size, smooth, box=box)) for a, size, box in zip((xy, yz, xz), sizes, boxes)]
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
        px, py = ox + (x + 0.5 - x0) * kx, oy + (y + 0.5 - y0) * ky
        pz = (z + 0.5) * Z / nz
        yx0, yy0 = self.layout["yz"][:2]
        zx0, zy0 = self.layout["xz"][:2]
        row, col = oy <= py <= oy + H, ox <= px <= ox + W   # (zoomed, the point's row or column may be out of view)
        for show_it, line in ((row, ((ox, py), (ox + W, py))), (col, ((px, oy), (px, oy + H))),     # the plane: its row, column
                              (row, ((yx0, py), (yx0 + Z, py))), (True, ((yx0 + pz, oy), (yx0 + pz, oy + H))),  # right: row, depth
                              (col, ((px, zy0), (px, zy0 + Z))), (True, ((ox, zy0 + pz), (ox + W, zy0 + pz)))):  # below
            if show_it:
                c.create_line(*line[0], *line[1], fill=CROSS, dash=(4, 3))
        um = d.px_um
        self.status.config(text=f"Plane {z + 1} of {d.entry.nz}   x {x * um:.1f} um, y {y * um:.1f} um"
                           + (f", z {z * d.z_um:.2f} um" if d.z_um else "")
                           + (f"   (shown binned {d.bin} x {d.bin}: the stack is large)" if d.bin > 1 else "")
                           + self._pieces_text()
                           + (f"   Zoom {self.sl_zoom:.1f}x (Shift+drag or right-drag to pan)" if self.sl_zoom > 1 else "")
                           + "   Click or drag to move the point; wheel or Up/Down: planes; Shift+wheel: zoom")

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
        h8, w8 = svol.shape[2:]
        win = self.layout["win"] if self.layout and "win" in self.layout else (0, 0, self.data.w, self.data.h)
        box = (win[0] * w8 / self.data.w, win[1] * h8 / self.data.h, win[2] * w8 / self.data.w, win[3] * h8 / self.data.h)
        key = (self.surf[0], tuple(round(t, 2) for t in thr), z, n, size, tuple(round(v, 3) for v in box))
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
            layer = np.asarray(Image.fromarray(small).resize(size, Image.BILINEAR, box=box)).astype(np.float32) / 255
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
        key = self._surface_key()
        if self.surf is None or self.surf[0] != key:
            self.surf = None
            self.hover = None                               # (its pieces will be numbered afresh)
            if key[0] == "noise":                           # (x noise: from the stack itself, not the 3D copy: see noise_copy)
                self.status.config(text=f"Smoothing ({sigma:.1f} um) and measuring the noise ...")
                self.win.update_idletasks()
                svol = np.zeros(vol.shape, np.uint8)
                b, (_nc, _nz, h2, w2) = self.vol8_bin, vol.shape
                for c in range(vol.shape[0]):
                    if self.on[c].get():
                        svol[c], *st = noise_copy(self._chan(c), b, h2, w2, sigma, spacing)
                        self.noise_stats[c] = (key, tuple(st))
            else:
                self.status.config(text=f"Smoothing ({sigma:.1f} um) ...")
                self.win.update_idletasks()
                svol = smoothed(vol, sigma, spacing)
            self.surf = (key, svol, bricks(svol))
            if key[0] == "noise":
                for c in range(len(self.level_vals)):
                    self._show_level(c)
        return self.surf[1], self.surf[2]

    def _surface_key(self):
        """What the surfaces' copy is made from now: % of display: the 3D copy's (shown levels, Finer, Sharpen) and Smoothing; x noise:
        the channels on, Finer, Sharpen and Smoothing (not the viewer's levels or Brightness)."""
        sigma = round(float(self.smooth_um.get()), 1)
        if self.level_mode.get() == "noise":
            nc = len(self.on)
            return ("noise", tuple(bool(v.get()) for v in self.on), bool(self.fine.get()),
                    tuple(self._sharp_used(c) for c in range(nc)), sigma)
        levels = self._shown_levels()
        return ((tuple(levels), bool(self.fine.get()), tuple(self._sharp_used(c) for c in range(len(levels)))), sigma)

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

    def _surface_ready(self):
        """Whether the surfaces' smoothed copy is made for the settings now, and a surfaces picture has been drawn with it (the first
        one also waits for the drawing code to be compiled)."""
        want = self._surface_key()
        return self.vol8 is not None and self.surf is not None and self.surf[0] == want and getattr(self, "surface_shown", False)

    def _banner(self, text):
        """A notice in the middle of the view (over what is there), shown at once: it goes when the next picture is drawn."""
        c = self.canvas
        c.delete("banner")
        cw, ch = max(10, c.winfo_width()), max(10, c.winfo_height())
        t = c.create_text(cw / 2, ch / 2, text=text, fill="#ffffff", font=("Segoe UI", 14), tags="banner")
        x0, y0, x1, y1 = c.bbox(t)
        c.tag_lower(c.create_rectangle(x0 - 22, y0 - 12, x1 + 22, y1 + 12, fill="#303030", outline="#a0a0a0", tags="banner"), t)
        c.update_idletasks()

    def draw_3d(self, final):
        """Draw the 3D picture: coarse at once (final False: the mouse is moving), or sharp in a thread (final True). Surfaces not
        made yet (the first time, or after Smoothing or the levels change) say so in the middle of the view meanwhile."""
        if self.style.get() == "surface" and not self._surface_ready():
            self._banner("Calculating surfaces ...")
        vol = self._volume()
        cw, ch = max(10, self.canvas.winfo_width()), max(10, self.canvas.winfo_height())
        spacing = self._spacing()
        mode = 0                                            # (translucent; render() can also draw maximum intensity, 1, unused)
        size = np.array(vol.shape[:0:-1]) * np.array(spacing)
        density = 32 * 2 ** float(self.density.get()) / float(np.linalg.norm(size))   # (per um: a fully bright voxel opaque in 1/32 of the way across)
        rot, zoom, colors, persp = self.rot.copy(), self.zoom, self._colors(), True
        self.pan3 = clamp_pan(self.pan3, vol.shape[1:], spacing)
        pan = self.pan3.copy()
        if self.style.get() == "surface":
            svol, brick = self._surface(vol, spacing)
            thr = self._thresholds()
            marks = self._marks()

            def draw(w, h, smooth):
                return render_surface(svol, brick, colors, thr, rot, spacing, w, h, zoom, perspective=persp, marks=marks,
                                      canvas=(cw, ch), pan=pan)
        else:
            def draw(w, h, smooth):
                return render(vol, colors, rot, spacing, w, h, zoom, mode, density, smooth=smooth, perspective=persp, canvas=(cw, ch),
                              pan=pan)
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
        if final and self.style.get() == "surface":
            self.surface_shown = True                       # (the banner is only for the wait before the first sharp one)
        c = self.canvas
        c.delete("all")
        c.create_image(0, 0, anchor=tk.NW, image=self.photo)
        for k, (a, b) in enumerate(box_lines(rot, self.vol8.shape[1:], spacing, cw, ch, zoom, persp, self.pan3)):
            c.create_line(*a, *b, fill="#c08040" if k < 4 else BOX)
        self.scale_view = (rot, self.vol8.shape[1:], spacing, cw, ch, zoom, persp, self.pan3.copy())
        self._draw_scale()
        d = self.data
        self.status.config(text=f"{d.w * d.px_um:.0f} x {d.h * d.px_um:.0f} x {(d.entry.nz - 1) * (d.z_um or d.px_um):.0f} um, "
                           f"drawn from {self.vol8.shape[3]} x {self.vol8.shape[2]} x {self.vol8.shape[1]} voxels in {took * 1000:.0f} ms"
                           + ("" if final else " (coarse while moving)") + "   Orange edges: plane 1" + self._pieces_text())

    def _draw_scale(self):
        """The 3D picture's scale (scale_marks), over it, when Scale is ticked: the bar at the bottom left, true at the depth of the
        stack's centre, and um ticks on the outline's near corner, which shrink with depth as the stack does."""
        c = self.canvas
        c.delete("scale")
        if not self.scale_on.get() or self.scale_view is None or self.mode.get() != "3d":
            return
        rot, shape, spacing, cw, ch, zoom, persp, pan = self.scale_view
        m = scale_marks(rot, shape, spacing, cw, ch, zoom, persp, pan=pan)
        for x0, y0, x1, y1, major in m["ticks"]:
            c.create_line(x0, y0, x1, y1, fill="#d0d0d0" if major else "#909090", tags="scale")
        for x, y, text in m["labels"]:
            c.create_text(x + 1, y + 1, text=text, fill="#000000", font=("Segoe UI", 8), tags="scale")
            c.create_text(x, y, text=text, fill="#d0d0d0", font=("Segoe UI", 8), tags="scale")
        x0, y = 16, ch - 18
        x1 = x0 + m["bar_px"]
        c.create_line(x0, y, x1, y, fill="#000000", width=6, tags="scale")
        c.create_line(x0, y, x1, y, fill="#ffffff", width=3, tags="scale")
        text = f"{m['bar_um']:g} um" + (" (at the depth of the view's middle)" if persp else "")
        c.create_text(x0 + 1, y - 9, text=text, anchor=tk.SW, fill="#000000", font=("Segoe UI", 9), tags="scale")
        c.create_text(x0, y - 10, text=text, anchor=tk.SW, fill="#ffffff", font=("Segoe UI", 9), tags="scale")

    # --- the mouse and keys

    def _start_rotation(self):
        """Looking at the stack a little from the side and above, plane 1 at the top."""
        return turn(turn(np.eye(3), -math.radians(30) / 0.01, 0), 0, -math.radians(25) / 0.01)

    def reset_view(self):
        self.rot, self.zoom, self.pan3 = self._start_rotation(), 1.0, np.zeros(3)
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
        self.point[:] = [int(a) for a in self._coords_at(name, x, y)]
        self.draw_slices()
        self._save_soon()

    def _slice_window(self):
        """Slices: the part of the plane shown, (x0, y0, x1, y1) in pixels of the plane (edges): all of it at zoom 1; zoomed, a part
        of the same shape around sl_centre, kept inside the plane (no panning past its edges)."""
        d, k = self.data, self.sl_zoom
        if k <= 1 or self.sl_centre is None:
            return 0.0, 0.0, float(d.w), float(d.h)
        vw, vh = d.w / k, d.h / k
        x0 = min(max(self.sl_centre[0] - vw / 2, 0.0), d.w - vw)
        y0 = min(max(self.sl_centre[1] - vh / 2, 0.0), d.h - vh)
        self.sl_centre = [x0 + vw / 2, y0 + vh / 2]           # (kept where it can be)
        return x0, y0, x0 + vw, y0 + vh

    def _max_slice_zoom(self):
        """At most 32 canvas pixels per pixel of the plane."""
        return max(1.0, 32 / self.layout["s"]) if self.layout else 1.0

    def _zoom_slices(self, e):
        """Shift+wheel in the slices: zooms in or out about the point under the mouse, which stays under it. Over the plane both x
        and y hold still; over the right strip, y (its x, the depth, is not zoomed); over the bottom strip, x. Never out past the
        whole plane."""
        if not self.layout:
            return
        d = self.data
        name = self._panel_at(e.x, e.y) or "xy"
        old = self._slice_window()
        k = min(max(self.sl_zoom * (1.25 if e.delta > 0 else 1 / 1.25), 1.0), self._max_slice_zoom())
        if abs(k - self.sl_zoom) < 1e-9:
            return
        px, py, W, H = self.layout["xy"]
        fx = (e.x - px) / W if name in ("xy", "xz") else 0.5          # (where across the view the anchor is, 0-1)
        fy = (e.y - py) / H if name in ("xy", "yz") else 0.5
        fx, fy = min(max(fx, 0.0), 1.0), min(max(fy, 0.0), 1.0)
        ax = old[0] + fx * (old[2] - old[0])                          # (the plane's point there)
        ay = old[1] + fy * (old[3] - old[1])
        vw, vh = d.w / k, d.h / k
        self.sl_zoom = k
        self.sl_centre = [ax - fx * vw + vw / 2, ay - fy * vh + vh / 2]
        self.draw_slices()

    def _pan_start(self, e):
        self.pan_from = (e.x, e.y, self._panel_at(e.x, e.y))

    def _pan(self, e):
        """Shift, middle or right drag in the slices, zoomed in: moves the view (over a strip, only along the axis it shares with the plane).
        In 3D: moves the stack with the mouse, across the screen (at the depth of the view's middle, which turning then turns about)."""
        if self.pan_from is not None and self.ready and self.mode.get() == "3d":
            x0, y0, _name = self.pan_from
            self.pan_from = (e.x, e.y, None)
            self._move_3d_view(e.x - x0, e.y - y0)
            self.draw_3d(final=False)
            self._settle()
            return
        if self.pan_from is None or not self.ready or self.mode.get() != "slices" or self.sl_zoom <= 1 or not self.layout:
            return
        x0, y0, name = self.pan_from
        self.pan_from = (e.x, e.y, name)
        win = self._slice_window()
        dx = (e.x - x0) / self.layout["kx"] if name != "yz" else 0.0
        dy = (e.y - y0) / self.layout["ky"] if name != "xz" else 0.0
        self.sl_centre = [(win[0] + win[2]) / 2 - dx, (win[1] + win[3]) / 2 - dy]
        self.draw_slices()

    def _press(self, e):
        if not self.ready:
            return
        self.press_at = (e.x, e.y)
        self.press_shift = bool(getattr(e, "state", 0) & 0x0001)
        if self.mode.get() == "3d":
            # (a click, the mouse not moving: selects pieces, as in the slices; a drag turns the stack; Shift+drag pans it)
            self.drag = (e.x, e.y)
            self.pending_pick = "3d"
            self.shift_press = {"panel": None, "panning": False} if self.press_shift else None
            if self.press_shift:
                self._pan_start(e)
            return
        name = self._panel_at(e.x, e.y)
        self.drag = name
        # (on a surface piece: a click selects or unselects it, and doesn't move the point; a drag still moves it)
        self.pending_pick = self._piece_at(e.x, e.y)
        if self.press_shift:
            # (Shift: a drag pans the zoomed view (as the right button does); a click without moving does what it always did, on
            # release: adds or removes the piece there, or moves the point)
            self.shift_press = {"panel": name, "panning": False}
            self._pan_start(e)
            return
        self.shift_press = None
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
            if getattr(self, "shift_press", None) is not None:  # (Shift held at the press: pans, as the right button does)
                self.shift_press["panning"] = True
                self._pan(e)
                return
            x0, y0 = self.drag
            self.rot = turn(self.rot, e.x - x0, e.y - y0)
            self.drag = (e.x, e.y)
            self.draw_3d(final=False)
            self._settle()
        else:
            sp = getattr(self, "shift_press", None)
            if sp is not None:                              # (Shift held at the press: panning, once it is a drag)
                if not sp["panning"] and abs(e.x - self.press_at[0]) + abs(e.y - self.press_at[1]) <= 3:
                    return
                sp["panning"] = True
                self.pending_pick = None
                self._pan(e)
                return
            if self.pending_pick is not None:
                if abs(e.x - self.press_at[0]) + abs(e.y - self.press_at[1]) <= 3:
                    return
                self.pending_pick = None
            self._set_point_from(self.drag, e.x, e.y)

    def _release(self, _e):
        self.drag = None
        sp, self.shift_press = getattr(self, "shift_press", None), None
        pick, self.pending_pick = self.pending_pick, None
        if sp is not None and self.mode.get() == "slices":
            if sp["panning"]:
                return
            if pick is None:                                # (a Shift+click off any piece: moves the point, as a click does)
                if sp["panel"]:
                    self._set_point_from(sp["panel"], *self.press_at)
                return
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

    def _view_ppu(self):
        """3D: picture pixels per um at the depth of the view's middle, as drawn now."""
        cw, ch = max(10, self.canvas.winfo_width()), max(10, self.canvas.winfo_height())
        return view_px_per_um(self._volume().shape[1:], self._spacing(), cw, ch, self.zoom, True)

    def _move_3d_view(self, dx, dy, ppu=None):
        """3D: the stack moved (dx, dy) screen pixels, as seen at the depth of the view's middle (the aim moved the other way, across
        the screen); never aimed outside the stack's bounding sphere."""
        ppu = ppu or self._view_ppu()
        right, down = self.rot[0], self.rot[1]                # (the screen's axes, in the stack's um)
        self.pan3 = clamp_pan(self.pan3 - (right * dx + down * dy) / ppu, self._volume().shape[1:], self._spacing())

    def _wheel(self, e):
        if not self.ready:
            return
        if self.mode.get() == "3d":
            # (toward the mouse: what is under it, at the depth of the view's middle, stays under it)
            old = self._view_ppu()
            self.zoom = min(max(self.zoom * (1.15 if e.delta > 0 else 1 / 1.15), 0.3), 12)
            new = self._view_ppu()
            cw, ch = max(10, self.canvas.winfo_width()), max(10, self.canvas.winfo_height())
            mx, my = e.x - cw / 2, e.y - ch / 2
            # (the aim moves toward the mouse by mouse offset x (1/old - 1/new) um; as a move of the stack, the other way, at the new scale)
            k = new * (1 / old - 1 / new)
            self._move_3d_view(-mx * k, -my * k, new)
            self.draw_3d(final=False)
            self._settle()
        elif getattr(e, "state", 0) & 0x0001:                # (Shift: zoom the slices)
            self._zoom_slices(e)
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
    surfaces, as Surface levels and Smoothing make them, in the 3D copy) of the Target channel, the distance from its centroid to the
    nearest point of any object of the Adjacent channel: negative where the centroid is inside one, by how deep (centroid_distances). The same for random
    points in the stack (chance: a lower Adjacent level brings both down, so experiments are best compared by the objects against
    chance, chance_comparison). A histogram of them, a summary, and Save CSV (one row per object, with its chance percentile).
    Calculated when asked (Calculate), with the levels as they are then."""

    def __init__(self, owner):
        self.owner = owner
        self.result = None                  # (the last calculation: dict, see _calculated)
        self.busy = False
        self.closed = False
        win = self.win = tk.Toplevel(owner.win)
        win.title(f"Distances: {owner.label()}")
        win.transient(owner.win)
        win.protocol("WM_DELETE_WINDOW", self.close)
        owner.win.update_idletasks()
        win.geometry(f"640x560+{owner.win.winfo_rootx() + max(0, owner.win.winfo_width() - 700)}+{owner.win.winfo_rooty() + 60}")
        names = [ch.name for ch in owner.entry.channels]
        nc = len(names)
        self.names = names
        # (which z-stack window's: its section, as in both titles; here too, as a title bar may be cut short)
        if not hasattr(owner, "bold"):
            owner.bold = tkfont.nametofont("TkDefaultFont").copy()
            owner.bold.configure(weight="bold")
        self.heading = ttk.Label(win, text=owner.label(), font=owner.bold, padding=(10, 8, 10, 0))
        self.heading.pack(side=tk.TOP, anchor=tk.W)
        top = ttk.Frame(win, padding=(10, 6, 10, 4))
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
        row = ttk.Frame(win, padding=(10, 2, 10, 4))
        row.pack(side=tk.TOP, fill=tk.X)
        # (off: those objects (negative distances) left out of the numbers, the graph and the CSV, at once: the distances need no measuring again)
        self.include_inside = tk.BooleanVar(value=bool(saved.get("include_inside", True)))
        ttk.Checkbutton(row, text="Include target objects whose centroid is inside an Adjacent object (negative distances)",
                        variable=self.include_inside, command=self._include_changed).pack(side=tk.LEFT)
        row = ttk.Frame(win, padding=(10, 2, 10, 4))
        row.pack(side=tk.TOP, fill=tk.X)
        # (off: the chance comparison's random points are all outside the Adjacent objects; both sets are measured each time)
        self.random_inside = tk.BooleanVar(value=bool(saved.get("random_inside", True)))
        ttk.Checkbutton(row, text="Random points (chance) may fall inside an Adjacent object",
                        variable=self.random_inside, command=self._include_changed).pack(side=tk.LEFT)
        row = ttk.Frame(win, padding=(10, 2, 10, 4))
        row.pack(side=tk.TOP, fill=tk.X)
        # (on: chance follows where the targets are, each random point a target's centroid moved at random within the radius;
        # both kinds are measured each time, so ticking switches at once; a new radius needs Calculate)
        self.jitter = tk.BooleanVar(value=bool(saved.get("jitter", False)))
        ttk.Checkbutton(row, text="Random points are generated by jittering existing targets, within",
                        variable=self.jitter, command=self._include_changed).pack(side=tk.LEFT)
        self.jitter_um = tk.StringVar(value=str(saved.get("jitter_um", "10")))
        ttk.Spinbox(row, from_=0.5, to=1000, increment=1, textvariable=self.jitter_um, width=6).pack(side=tk.LEFT, padx=4)
        ttk.Label(row, text="um").pack(side=tk.LEFT)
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
        self.stale = False                  # (the numbers shown were calculated with settings that have changed since)
        self.summary_text = ""              # (the result's summary, without the stale note or the saved file)
        self.saved_note = ""
        self.view_cache = None              # ((result, include_inside), the numbers shown: see _view)
        for v in (self.target, self.adjacent, self.min_um3, self.log_bins, self.include_inside, self.random_inside,
                  self.jitter, self.jitter_um):
            v.trace_add("write", lambda *_a: owner._save_soon())
        if owner.analysis_result is not None:
            self._calculated(owner.analysis_result)        # (the last numbers again, greyed if the settings have changed since)
        else:
            self.win.after(50, self._calculate_when_ready)  # (nothing calculated yet: at once, no need to click Calculate)
        self.win.after(STALE_CHECK_MS, self._watch)

    def retitle(self):
        """Its title and heading, as its z-stack window's label is now (see _retitle_all)."""
        label = self.owner.label()
        self.win.title(f"Distances: {label}")
        self.heading.config(text=label)

    def _calculate_when_ready(self):
        if self.closed:
            return
        if not self.owner.ready:
            self.summary.config(text="The stack is still being read: the distances are calculated once it is in.")
            self.win.after(300, self._calculate_when_ready)
            return
        self.calculate()

    def _inputs(self):
        """Everything the numbers depend on, as it is now: compared with the result's (stale when they differ). Not the bins: they
        only change how the numbers are drawn."""
        o = self.owner
        try:
            t, a = self._channel(self.target.get()), self._channel(self.adjacent.get())
        except ValueError:
            return None
        try:
            min_um3 = max(0.0, float(self.min_um3.get() or 0))
        except ValueError:
            min_um3 = self.min_um3.get()
        if o.level_mode.get() == "noise":                    # (x noise: the viewer's levels don't matter)
            levels = ("noise",)
            at = tuple(round(float(o.noise_k[c].get()), 2) for c in (t, a))
        else:
            shown = o._shown_levels()
            levels = tuple(shown[c] for c in (t, a))
            at = tuple(round(float(o.thresh[c].get()), 4) for c in (t, a))
        return (t, a, min_um3, bool(o.fine.get()), tuple(bool(o.on[c].get()) for c in (t, a)), levels,
                tuple(o._sharp_used(c) for c in (t, a)), at,
                round(float(o.smooth_um.get()), 1), self._jitter_um())

    def _jitter_um(self):
        """The jitter radius (um) as typed; 10 if it can't be read."""
        try:
            return max(0.0, round(float(self.jitter_um.get()), 2))
        except (ValueError, tk.TclError, AttributeError):
            return 10.0

    def _watch(self):
        """Every STALE_CHECK_MS: whether the numbers shown are still those of the settings as they are now."""
        if self.closed:
            return
        try:
            stale = self.result is not None and self.result.get("inputs") != self._inputs()
            if stale != self.stale:
                self.stale = stale
                self._show_summary()
                self._draw(self._view())
        finally:
            self.win.after(STALE_CHECK_MS, self._watch)

    def _show_summary(self):
        if self.result is None:
            return
        if self.stale:
            self.summary.config(text="Stale: settings have changed since these numbers were calculated. Calculate to update them.\n"
                                + self.summary_text + self.saved_note, style="Muted.TLabel")
        else:
            self.summary.config(text=self.summary_text + self.saved_note, style="TLabel")

    def settings(self):
        return {"target": self.target.get(), "adjacent": self.adjacent.get(), "min_um3": self.min_um3.get(),
                "log_bins": bool(self.log_bins.get()), "include_inside": bool(self.include_inside.get()),
                "random_inside": bool(self.random_inside.get()), "jitter": bool(self.jitter.get()),
                "jitter_um": self.jitter_um.get()}

    def close(self):
        if not self.closed:
            self.owner.analysis_saved = self.settings()
            if self.result is not None:
                self.owner.analysis_result = self.result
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
        settings = {"inputs": self._inputs(), "target": self.names[t], "adjacent": self.names[a], "target_level": float(o.thresh[t].get()),
                    "adjacent_level": float(o.thresh[a].get()), "smoothing_um": round(float(o.smooth_um.get()), 1),
                    "level_mode": o.level_mode.get(), "target_level_text": o._level_text(t), "adjacent_level_text": o._level_text(a),
                    "voxel_um": spacing, "min_um3": min_um3, "n_adjacent": int(len(got_a[1]) - 1)}
        min_vox = max(1, math.ceil(min_um3 / voxel - 1e-9))
        jitter_um = self._jitter_um()
        settings["jitter_um"] = jitter_um
        self.busy = True
        self.calc_button.state(["disabled"])
        self.win.config(cursor="watch")
        self.summary.config(text="Measuring the distances ...")
        out = {}

        def work():                          # (a thread: no Tk here)
            try:
                res = centroid_distances(labels, other, spacing, min_vox, n_random=N_RANDOM)
                if res is not None:
                    # (the random points both ways, never inside an adjacent object and anywhere: the checkbox picks at once)
                    ids, gaps, sizes, centres, rnd_out = res
                    rnd_any = _point_distances(random_anywhere(other.shape, N_RANDOM), other, spacing)
                    # (and jittered from the targets, both ways too: the third checkbox picks at once; the radius is an input)
                    jit = lambda avoid: _point_distances(random_jittered(centres, other.shape, spacing, N_RANDOM, jitter_um,
                                                                         avoid=avoid), other, spacing)
                    out["r"] = dict(settings, ids=ids, gaps=gaps, voxels=sizes, volume_um3=sizes * voxel, centres=centres,
                                    random_outside=rnd_out, random_anywhere=rnd_any,
                                    jitter_anywhere=jit(None), jitter_outside=jit(other))
                out["res"] = res
            except Exception as e:           # (e.g. out of memory on a very large copy)
                out["error"] = e

        th = threading.Thread(target=work, daemon=True)
        th.start()

        # (polled from the z-stack window, not this one: closed meanwhile, the result is still kept, for when it opens again)
        def poll():
            if self.owner.closed:
                return
            if th.is_alive():
                self.owner.win.after(100, poll)
                return
            if self.closed:
                if "r" in out:
                    r = out["r"]
                    now =self.owner.analysis                  # (reopened meanwhile, and not calculating itself: shown there)
                    if now is not None and now is not self and not now.closed and not now.busy:
                        now._calculated(r)
                    else:
                        self.owner.analysis_result = r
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
            self._calculated(out["r"])
        self.owner.win.after(100, poll)

    def _view(self):
        """The numbers shown: the result, without the objects whose centroid is inside an adjacent one (negative) when Include ...
        inside is unticked, compared with chance by the random points anywhere, or only those outside the adjacent objects, as
        Random points ... inside says (random_gaps, chance, random_inside)."""
        r = self.result
        if r is None:
            return None
        key = (id(r), bool(self.include_inside.get()), bool(self.random_inside.get()), bool(self.jitter.get()))
        if self.view_cache is not None and self.view_cache[0] == key and self.view_cache[2] is r:
            return self.view_cache[1]
        v = dict(r)
        if not key[1]:
            keep = ~(r["gaps"] < 0)
            v.update(ids=r["ids"][keep], gaps=r["gaps"][keep], voxels=r["voxels"][keep], volume_um3=r["volume_um3"][keep],
                     centres=r["centres"][keep], left_out=int((~keep).sum()), numbers=np.nonzero(keep)[0] + 1)
        jit = key[3] and r.get("jitter_anywhere") is not None    # (jittered from the targets: a result made before has none)
        rnd = r.get(("jitter_" if jit else "random_") + ("anywhere" if key[2] else "outside"))
        if rnd is None:                     # (a result made before both sets were measured: its own)
            rnd = r.get("random_gaps")
        v["random_gaps"], v["random_inside"] = rnd, key[2] and r.get("random_anywhere") is not None
        v["jittered"] = jit
        v["chance"] = chance_comparison(v["gaps"], rnd) if rnd is not None else r.get("chance")
        self.view_cache = (key, v, r)
        return v

    def _include_changed(self):
        """Include ... inside ticked or unticked: the numbers, graph and CSV again at once, with or without those objects."""
        if self.result is not None:
            self._calculated(self.result)

    def _calculated(self, r):
        self.result = r
        self.owner.analysis_result = r
        self.saved_note = ""
        full = r
        r = self._view()
        gaps, n = r["gaps"], len(r["gaps"])
        sx, sy, sz = r["voxel_um"]
        left = r.get("left_out", 0)
        head = (f"{r['target']} objects: {n}" + (f" (of at least {r['min_um3']:g} um3)" if r["min_um3"] > 0 else "") +
                (f", leaving out {left} whose centroid is inside a {r['adjacent']} object" if left else "") +
                f"; {r['adjacent']} objects: {r['n_adjacent']}.")
        if n == 0:
            self.summary_text = head + " Nothing to measure: lower the target's Surface level or the smallest size."
        elif not np.isfinite(gaps).any():
            self.summary_text = head + f" No {r['adjacent']} objects at its Surface level: nothing to measure to."
        else:
            touch = int((gaps < 0).sum())
            inside = (f"Centroid inside a {r['adjacent']} object (negative distance, by how deep): {touch} ({touch / n:.0%})." if r.get("left_out") is None else
                      f"Those inside a {r['adjacent']} object left out.")
            self.summary_text = (head + f"  Measured from each {r['target']} object's centroid.  {inside}  Median {np.median(gaps):.2f} um, "
                                 f"mean {gaps.mean():.2f} um, largest {gaps.max():.2f} um"
                                 + (f", deepest inside {gaps.min():.2f} um" if gaps.min() < 0 else "") +
                                 f".\nLevels {r['target']} {r.get('target_level_text') or format(r['target_level'], '.0%')}, "
                                 f"{r['adjacent']} {r.get('adjacent_level_text') or format(r['adjacent_level'], '.0%')}; smoothing {r['smoothing_um']:.1f} um; voxels "
                                 f"{sx:.2f} x {sy:.2f} x {sz:.2f} um (distances are to about a voxel)." + self._chance_text(r))
        self.stale = full.get("inputs") != self._inputs()
        self._show_summary()
        self.save_button.state(["!disabled"] if n else ["disabled"])
        self._draw(r)

    @staticmethod
    def _chance_text(r):
        """The summary's last line: the objects against random points (chance_comparison), the part least changed by the adjacent
        channel's level: compare experiments by it."""
        ch, rnd = r.get("chance"), r.get("random_gaps")
        if not ch or rnd is None or not len(rnd) or ch["inside_random"] is None:
            return ""
        pct = ch["percentiles"][np.isfinite(ch["percentiles"])]
        ratio = "" if ch["median_ratio"] is None else f"; objects' median / random median {ch['median_ratio']:.2f}"
        p = ch["p_closer"]
        ptext = "" if p is None else f"; nearer than chance p = {p:.2g}" if p >= 1e-4 else "; nearer than chance p < 0.0001"
        where = (f"anywhere: {ch['inside_random']:.0%} inside a {r['adjacent']} object" if r.get("random_inside") else
                 f"none inside a {r['adjacent']} object")
        how = (f"{len(rnd)} random points, each a {r['target']} centroid moved at random within {r.get('jitter_um', 0):g} um"
               if r.get("jittered") else f"{len(rnd)} random points in the stack")
        return (f"\nChance ({how}, {where}): median "
                f"{np.median(rnd):.2f} um{ratio}.  Objects' median place among them {np.median(pct):.2f} (0.5 = as chance; lower = nearer){ptext}.")

    def _redraw(self):
        if self.result is not None:
            self._draw(self._view())

    @staticmethod
    def chance_band(rnd, n, edges, draws=CHANCE_DRAWS, seed=RANDOM_SEED):
        """The 95% range of each bin's count for n points drawn by chance: n of the random points' distances (rnd) drawn
        (with replacement) `draws` times, each draw's histogram over edges; returns (low, high), the 2.5th and 97.5th percentiles of
        each bin's count. What one sample of as many objects as were measured might show by chance alone."""
        bins = len(edges) - 1
        if not len(rnd) or n <= 0 or bins <= 0:
            return np.zeros(bins), np.zeros(bins)
        rng = np.random.default_rng(seed)
        v = rnd[rng.integers(0, len(rnd), (draws, n))]
        b = np.searchsorted(edges, v, side="right") - 1
        b[v == edges[-1]] = bins - 1                           # (the last edge itself: in the last bin, as in hist)
        b = np.where((b >= 0) & (b < bins), b, bins)           # (outside the edges: an extra bin, dropped)
        counts = np.zeros((draws, bins + 1), int)
        np.add.at(counts, (np.repeat(np.arange(draws), n), b.ravel()), 1)
        return np.percentile(counts[:, :bins], 2.5, axis=0), np.percentile(counts[:, :bins], 97.5, axis=0)

    def _chance_band(self, ax, rnd, n, edges, color):
        """The 95% chance band (chance_band) as steps on the same bins: shaded behind the bars, its edges dotted over them."""
        low, high = self.chance_band(rnd, n, edges)
        if not len(low):
            return
        lo_s, hi_s = np.append(low, low[-1]), np.append(high, high[-1])
        ax.fill_between(edges, lo_s, hi_s, step="post", color=color, alpha=0.22, linewidth=0, zorder=0.5,
                        label=f"95% range by chance, {n} points")
        for y in (lo_s, hi_s):
            ax.step(edges, y, where="post", color=color, linewidth=0.8, linestyle=(0, (1, 2)), zorder=3)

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
        line = fg
        if self.stale:                      # (greyed until Calculate: the settings have changed since)
            color = line = (0.5, 0.5, 0.5)
        # (the random points' distances as an outline over the bars, scaled to as many as the objects: what chance alone would give)
        rnd = r.get("random_gaps")
        rnd = rnd[np.isfinite(rnd)] if rnd is not None else np.zeros(0)
        chance = {"histtype": "step", "color": line, "linewidth": 1.2, "label": "random points (chance), scaled",
                  "alpha": 0.6 if self.stale else 1.0}
        if len(rnd):
            chance["weights"] = np.full(len(rnd), len(gaps) / len(rnd))
        if self.log_bins.get():
            # (0 um and below, the centroid on or inside an adjacent object, have no place on a log axis: counted in a note instead;
            # the random points likewise)
            pos = gaps[gaps > 0]
            if len(pos):
                lo, hi = float(pos.min()), float(pos.max())
                if len(rnd) and (rnd > 0).any():
                    lo, hi = min(lo, float(np.percentile(rnd[rnd > 0], 1))), max(hi, float(np.percentile(rnd[rnd > 0], 99)))
                if hi <= lo:
                    lo, hi = lo / 1.5, hi * 1.5
                n_bins = int(np.clip(len(np.histogram_bin_edges(np.log10(pos), bins="auto")) - 1, 5, 60))
                edges = np.geomspace(lo, hi, n_bins + 1)
                ax.hist(pos, bins=edges, color=color, edgecolor=bg, linewidth=0.5, label=f"{r['target']} objects")
                if len(rnd):
                    out_r = rnd > 0
                    ax.hist(rnd[out_r], bins=edges, **dict(chance, weights=chance["weights"][out_r]))
                    self._chance_band(ax, rnd, len(gaps), edges, line)
                    ax.legend(loc="upper left", fontsize=8, frameon=False, labelcolor=fg)
            ax.set_xscale("log")
            from matplotlib.ticker import FuncFormatter
            plain = FuncFormatter(lambda v, _: f"{v:g}")
            ax.xaxis.set_major_formatter(plain)
            ax.xaxis.set_minor_formatter(FuncFormatter(    # (minor ticks: only 2, 3 and 5 in each decade, to keep clear)
                lambda v, _: f"{v:g}" if v > 0 and round(v / 10 ** math.floor(math.log10(v) + 1e-9)) in (2, 3, 5) else ""))
            touch = int((gaps <= 0).sum())
            if touch:
                ax.text(0.99, 0.97, f"{touch} inside (0 um or less) not shown", transform=ax.transAxes,
                        ha="right", va="top", color=fg, fontsize=8)
        else:
            lo = 0.0
            if len(gaps):
                lo, hi = min(0.0, float(gaps.min())), float(gaps.max())
                if len(rnd):                                             # (the random tails past these: off the sides)
                    lo = min(lo, float(np.percentile(rnd, 1)))
                    hi = max(hi, float(np.percentile(rnd, 99)))
                hi = hi if hi > lo else lo + 1
                width = (hi - lo) / int(np.clip(len(np.histogram_bin_edges(gaps, bins="auto")) - 1, 5, 60))
                # (bins lined up on 0, the surface: none straddles it)
                edges = np.arange(math.floor(lo / width), math.ceil(hi / width) + 1) * width
                ax.hist(gaps, bins=edges, color=color, edgecolor=bg, linewidth=0.5, label=f"{r['target']} objects")
                if len(rnd):
                    ax.hist(rnd, bins=edges, **chance)
                    self._chance_band(ax, rnd, len(gaps), edges, line)
                    ax.legend(loc="upper right", fontsize=8, frameon=False, labelcolor=fg)
                if lo < 0:                                               # (the surface: inside to its left)
                    ax.axvline(0, color=fg, linewidth=0.8, linestyle=(0, (4, 3)))
            ax.set_xlim(left=lo)
        ax.set_ylim(0, ax.get_ylim()[1] * 1.25)                  # (room above the bars for the legend and the note)
        ax.set_xlabel(f"Centroid to the nearest {r['adjacent']} surface (um; below 0: inside)", color=fg)
        ax.set_ylabel(f"{r['target']} objects", color=fg)
        if self.stale:
            for patch in ax.patches:
                patch.set_alpha(0.45)
            for band in ax.collections:
                band.set_alpha(0.12)
            ax.text(0.5, 0.55, "Stale: settings changed\nCalculate to update", transform=ax.transAxes, ha="center", va="center",
                    fontsize=13, color=fg, bbox={"facecolor": bg, "edgecolor": fg, "alpha": 0.9, "boxstyle": "round,pad=0.5"})
        fig.tight_layout()
        self.plot.draw()

    def save_csv(self):
        r = self._view()                    # (without the objects inside an adjacent one, when they are left out)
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
                        f"centroid_distance_to_{r['adjacent']}_um", "chance_percentile"])
            # (chance_percentile: the fraction of the random points nearer than this object, ties half: 0.5 on average by chance)
            pct = (r.get("chance") or {}).get("percentiles")
            if pct is None:
                pct = np.full(len(r["gaps"]), np.nan)
            numbers = r.get("numbers", np.arange(1, len(r["gaps"]) + 1))    # (left-out objects keep their numbers out: gaps in them)
            for num, vox, vol, (cz, cy, cx), gap, p in zip(numbers, r["voxels"], r["volume_um3"], r["centres"], r["gaps"], pct):
                w.writerow([int(num), int(vox), f"{vol:.3f}", f"{cx * sx:.2f}", f"{cy * sy:.2f}", f"{cz * sz:.2f}",
                            "" if not np.isfinite(gap) else f"{gap:.3f}", "" if not np.isfinite(p) else f"{p:.4f}"])
        self.saved_note = f"\nSaved {path}"
        self._show_summary()

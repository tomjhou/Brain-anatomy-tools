"""stack_view: a z-stack in a window of its own (the xlef viewer's "Z-stack view..."), in two modes.

Slices: the plane at the chosen depth, with a side view along each edge: on the right the stack cut through the chosen point from top to
bottom (y against z), below it cut from left to right (x against z), each as deep as the stack is in micrometres (planes further apart
than pixels are stretched). Click or drag in any of the three to move the point; the wheel moves through the planes.

3D: the whole stack, see-through, turned with the mouse (drag), the wheel zooming. Drawn here (no graphics card needed): rays cast
through a copy of the stack of at most VOLUME_3D voxels a side, compiled with numba when it is installed (several pictures a second),
else with numpy (slower). While the mouse moves, a coarser picture; a sharper one once it stops. Two ways of drawing it:
    translucent        each voxel as bright as it is and as opaque as it is bright: brighter structures hide what is behind them
    maximum intensity  the brightest voxel along each ray, per channel (nothing hides anything)

The window is given what it needs from the viewer (how to read a plane, its colour maps), so that it does not import the viewer.
The stack is read once, whole, into memory (STACK_BUDGET bytes at most: a bigger one is shrunk in x and y as it is read)."""

import math
import threading
import time
import tkinter as tk
from tkinter import ttk

import numpy as np
from PIL import Image, ImageTk

try:
    import numba
except ImportError:                 # (installed with the ABC atlas browser's packages; without it, numpy draws the 3D view, slower)
    numba = None

STACK_BUDGET = 1.0e9      # bytes of the stack (16-bit) kept in memory; a bigger one is binned in x and y as it is read
VOLUME_3D = 256           # longest side (x or y) of the copy the 3D view is drawn from, in voxels
PREVIEW_SCALE = 0.5       # the 3D picture's size while the mouse moves, of the full one
SETTLE_MS = 120           # the sharper 3D picture is drawn this long after the mouse stops
CROSS = "#ffd040"         # the chosen point's lines
BOX = "#808080"           # the 3D view's outline of the stack
BG = "#000000"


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
    and y to at most `side`. Returns (copy, the binning)."""
    nc, nz, h, w = vol.shape
    b = max(1, math.ceil(max(w, h) / side))
    h2, w2 = h // b, w // b
    out = np.zeros((nc, nz, h2, w2), np.uint8)
    for c in range(nc):
        if levels[c] is None:
            continue
        lo, hi = levels[c]
        hi = max(hi, lo + 1)
        for z in range(nz):
            a = vol[c, z, :h2 * b, :w2 * b].astype(np.float32)
            if b > 1:
                a = a.reshape(h2, b, w2, b).mean(axis=(1, 3))
            out[c, z] = np.clip((a - lo) * (255.0 / (hi - lo)), 0, 255).astype(np.uint8)
    return out, b


# --------------------------------------------------------------------------------------------------------------------------- 3D rays

def _camera(rot, shape, spacing, out_w, out_h, zoom):
    """The rays of the 3D picture: (origin of pixel (0, 0) in voxel coordinates x, y, z; the step to the next column; to the next row;
    the step along a ray; the number of steps). The stack is centred, seen along the view's z (into the screen) after `rot` (3 x 3,
    world -> view). spacing: (x, y, z) size of a voxel in um."""
    nz, h, w = shape
    sx, sy, sz = spacing
    half = np.array([(w - 1) * sx, (h - 1) * sy, (nz - 1) * sz]) / 2
    diag = 2 * float(np.linalg.norm(half)) or 1.0
    ppu = zoom * min(out_w, out_h) / diag                   # screen pixels per um
    inv = rot.T                                             # view -> world
    to_vox = np.array([1 / sx, 1 / sy, 1 / sz])
    right, down, ahead = inv[:, 0], inv[:, 1], inv[:, 2]
    depth = diag / 2
    corner = -right * (out_w / 2) / ppu - down * (out_h / 2) / ppu - ahead * depth
    origin = (corner + half) * to_vox
    du = right / ppu * to_vox
    dv = down / ppu * to_vox
    step_um = min(sx, sy, sz) * 0.8
    dt = ahead * step_um * to_vox
    return origin, du, dv, dt, int(diag / step_um) + 2, step_um


def _render_numpy(vol, colors, origin, du, dv, dt, steps, out_w, out_h, mode, density, step_um):
    """As _render_numba, with numpy: every ray at once, a step at a time (nearest voxel)."""
    nc, nz, h, w = vol.shape
    jj, ii = np.meshgrid(np.arange(out_w, dtype=np.float32), np.arange(out_h, dtype=np.float32))
    p = origin[None, None, :] + jj[..., None] * du + ii[..., None] * dv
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
    def _render_numba(vol, colors, origin, du, dv, dt, steps, out_w, out_h, mode, density, step_um, smooth):
        """The 3D picture (out_h, out_w, 3) uint8: a ray per pixel through vol (nc, nz, h, w uint8), from origin + column * du + row
        * dv, `steps` steps of dt (voxel coordinates x, y, z). mode 0: translucent (front to back: a sample's colour
        is its channels' colours by their brightness, its opacity 1 - exp(-density * total brightness * step)); 1: maximum intensity. colors: (nc, 3), 0-1. smooth: trilinear samples, else the nearest voxel."""
        nc, nz, h, w = vol.shape
        out = np.zeros((out_h, out_w, 3), np.uint8)
        for i in numba.prange(out_h):
            best = np.zeros(nc, np.float32)
            s = np.zeros(nc, np.float32)
            for j in range(out_w):
                px = origin[0] + j * du[0] + i * dv[0]
                py = origin[1] + j * du[1] + i * dv[1]
                pz = origin[2] + j * du[2] + i * dv[2]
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


def render(vol, colors, rot, spacing, out_w, out_h, zoom=1.0, mode=0, density=1.0, smooth=True):
    """The 3D picture of vol (nc, nz, h, w uint8) seen after rotation `rot` (world -> view), (out_h, out_w, 3) uint8. spacing: a
    voxel's (x, y, z) size in um. mode 0 translucent, 1 maximum intensity."""
    origin, du, dv, dt, steps, step_um = _camera(rot, vol.shape[1:], spacing, out_w, out_h, zoom)
    colors = np.ascontiguousarray(colors, np.float32)
    if numba is not None:
        return _render_numba(vol, colors, origin.astype(np.float64), du.astype(np.float64), dv.astype(np.float64),
                             dt.astype(np.float64), steps, out_w, out_h, mode, float(density), float(step_um), bool(smooth))
    return _render_numpy(vol, colors, origin, du, dv, dt, steps, out_w, out_h, mode, density, step_um)


def box_lines(rot, shape, spacing, out_w, out_h, zoom=1.0):
    """The stack's outline in the 3D picture: 12 lines ((x0, y0), (x1, y1)) in picture pixels; the first 4 those of plane 1's face."""
    origin, du, dv, _, _, _ = _camera(rot, shape, spacing, out_w, out_h, zoom)
    nz, h, w = shape
    m = np.linalg.pinv(np.stack([du, dv], axis=1))          # voxel offset -> (column, row) (the ray direction drops out)
    corners = {}
    for x in (0, w - 1):
        for y in (0, h - 1):
            for z in (0, nz - 1):
                corners[(x, y, z)] = m @ (np.array([x, y, z], float) - origin)
    x1, y1, z1 = w - 1, h - 1, nz - 1
    edges = [((0, 0, 0), (x1, 0, 0)), ((x1, 0, 0), (x1, y1, 0)), ((x1, y1, 0), (0, y1, 0)), ((0, y1, 0), (0, 0, 0)),
             ((0, 0, z1), (x1, 0, z1)), ((x1, 0, z1), (x1, y1, z1)), ((x1, y1, z1), (0, y1, z1)), ((0, y1, z1), (0, 0, z1)),
             ((0, 0, 0), (0, 0, z1)), ((x1, 0, 0), (x1, 0, z1)), ((x1, y1, 0), (x1, y1, z1)), ((0, y1, 0), (0, y1, z1))]
    return [(tuple(corners[a]), tuple(corners[b])) for a, b in edges]


def turn(rot, dx, dy, speed=0.01):
    """`rot` turned by a mouse drag of (dx, dy) screen pixels: about the screen's vertical axis for dx, its horizontal for dy."""
    a, b = dx * speed, -dy * speed
    yaw = np.array([[math.cos(a), 0, math.sin(a)], [0, 1, 0], [-math.sin(a), 0, math.cos(a)]])
    pitch = np.array([[1, 0, 0], [0, math.cos(b), -math.sin(b)], [0, math.sin(b), math.cos(b)]])
    return pitch @ yaw @ rot


# ---------------------------------------------------------------------------------------------------------------------------- window

class StackWindow:
    """The window. viewer: what it needs from the xlef viewer: read_plane(entry, z, c), make_luts(channels, settings) and
    composite(arrays, luts) (its 2D drawing), color(lut name) -> (r, g, b) 0-1, and place(window) (on the viewer's monitor).
    settings: per channel {"on", "lo", "hi"}, as the viewer shows it now. z: the plane to start at."""

    def __init__(self, parent, entry, settings, z, read_plane, make_luts, composite, color, place):
        self.entry, self.make_luts, self.composite, self.color = entry, make_luts, composite, color
        self.data = StackData(entry, read_plane)
        self.win = tk.Toplevel(parent)
        self.win.title(f"Z-stack: {entry.name}")
        self.win.geometry(f"1100x820+{parent.winfo_rootx() + 80}+{parent.winfo_rooty() + 60}")
        place(self.win)
        self.win.protocol("WM_DELETE_WINDOW", self.close)
        nc = len(entry.channels)
        self.on = [tk.BooleanVar(value=bool(s["on"])) for s in settings]
        self.levels = [(float(s["lo"]), float(s["hi"])) for s in settings]
        self.gain = tk.DoubleVar(value=0.0)                 # brightness, as a power of 2 (white level / 2 ** gain)
        self.mode = tk.StringVar(value="slices")
        self.style = tk.StringVar(value="translucent")
        self.density = tk.DoubleVar(value=0.0)              # translucent: how much light is absorbed, as a power of 2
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
        self._build(nc)
        threading.Thread(target=self.data.load, daemon=True).start()
        self._poll_load()

    # --- the controls

    def _build(self, nc):
        top = self.top_bar = ttk.Frame(self.win, padding=(6, 4))
        top.pack(side=tk.TOP, fill=tk.X)
        for text, value in (("Slices", "slices"), ("3D", "3d")):
            ttk.Radiobutton(top, text=text, value=value, variable=self.mode, command=self.redraw).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Separator(top, orient=tk.VERTICAL).pack(side=tk.LEFT, fill=tk.Y, padx=6)
        for c, ch in enumerate(self.entry.channels):
            r, g, b = (int(v * 255) for v in self.color(ch.lut))
            box = tk.Frame(top, width=12, height=12, bg=f"#{r:02x}{g:02x}{b:02x}")
            box.pack(side=tk.LEFT, padx=(4, 2))
            ttk.Checkbutton(top, text=ch.name, variable=self.on[c], command=self._levels_changed).pack(side=tk.LEFT)
        ttk.Separator(top, orient=tk.VERTICAL).pack(side=tk.LEFT, fill=tk.Y, padx=6)
        ttk.Label(top, text="Brightness").pack(side=tk.LEFT)
        ttk.Scale(top, from_=-2, to=4, variable=self.gain, length=120, command=lambda _v: self._levels_changed()).pack(side=tk.LEFT)

        self.d3_bar = ttk.Frame(self.win, padding=(6, 0, 6, 4))
        for text, value in (("Translucent", "translucent"), ("Maximum intensity", "mip")):
            ttk.Radiobutton(self.d3_bar, text=text, value=value, variable=self.style, command=self.redraw).pack(side=tk.LEFT, padx=(0, 6))
        self.density_label = ttk.Label(self.d3_bar, text="Opacity")
        self.density_label.pack(side=tk.LEFT, padx=(8, 0))
        self.density_scale = ttk.Scale(self.d3_bar, from_=-4, to=4, variable=self.density, length=120, command=lambda _v: self.redraw())
        self.density_scale.pack(side=tk.LEFT)
        ttk.Button(self.d3_bar, text="Reset view", command=self.reset_view).pack(side=tk.LEFT, padx=(12, 0))
        ttk.Label(self.d3_bar, text="Drag to turn, wheel to zoom" + ("" if numba is not None else
                  "   (numba is not installed: drawn more slowly)"), style="Muted.TLabel").pack(side=tk.LEFT, padx=(12, 0))

        self.status = ttk.Label(self.win, text="", anchor=tk.W, padding=(6, 2))
        self.status.pack(side=tk.BOTTOM, fill=tk.X)
        self.progress = ttk.Progressbar(self.win, maximum=max(1, self.data.total))
        self.progress.pack(side=tk.BOTTOM, fill=tk.X, padx=6)
        self.canvas = tk.Canvas(self.win, bg=BG, highlightthickness=0, cursor="crosshair")
        self.canvas.pack(side=tk.TOP, fill=tk.BOTH, expand=True)
        self.canvas.bind("<Configure>", lambda _e: self.redraw())
        self.canvas.bind("<ButtonPress-1>", self._press)
        self.canvas.bind("<B1-Motion>", self._motion)
        self.canvas.bind("<ButtonRelease-1>", self._release)
        self.canvas.bind("<MouseWheel>", self._wheel)
        self.win.bind("<Up>", lambda _e: self.step_z(-1))
        self.win.bind("<Down>", lambda _e: self.step_z(1))
        self.win.bind("<Prior>", lambda _e: self.step_z(-1))
        self.win.bind("<Next>", lambda _e: self.step_z(1))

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

    @property
    def ready(self):
        return self.data.loaded >= self.data.total and self.data.error is None

    def _levels_changed(self):
        self.luts = None
        self.vol8_key = None
        self.redraw()

    def _shown_levels(self):
        """Per channel (lo, hi) after Brightness, or None for a channel switched off."""
        g = 2 ** float(self.gain.get())
        return [(lo, lo + (hi - lo) / g) if self.on[c].get() else None for c, (lo, hi) in enumerate(self.levels)]

    def close(self):
        self.closed = True
        self.data.cancel.set()
        self.render_gen += 1
        self.win.destroy()

    # --- drawing

    def redraw(self):
        if self.closed:
            return
        if self.mode.get() == "3d":
            self.d3_bar.pack(side=tk.TOP, fill=tk.X, after=self.top_bar)
            state = tk.NORMAL if self.style.get() == "translucent" else tk.DISABLED
            self.density_scale.state(["!disabled"] if state == tk.NORMAL else ["disabled"])
            self.canvas.config(cursor="fleur")
        else:
            self.d3_bar.pack_forget()
            self.canvas.config(cursor="crosshair")
        if not self.ready:
            return
        if self.mode.get() == "3d":
            self.draw_3d(final=True)
        else:
            self.draw_slices()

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
        nc = d.vol.shape[0]
        xy = self._composite([d.vol[c, z] for c in range(nc)])
        yz = self._composite([np.ascontiguousarray(d.vol[c, :, :, x].T) for c in range(nc)])    # (rows y, columns z)
        xz = self._composite([d.vol[c, :, y, :] for c in range(nc)])                            # (rows z, columns x)
        big = Image.new("RGB", (cw, ch))
        smooth = Image.BILINEAR if s < 1 else Image.NEAREST
        big.paste(Image.fromarray(xy).resize((W, H), smooth), (ox, oy))
        big.paste(Image.fromarray(yz).resize((Z, H), smooth), self.layout["yz"][:2])
        big.paste(Image.fromarray(xz).resize((W, Z), smooth), self.layout["xz"][:2])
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
                           + "   Click or drag to move the point; wheel or Up/Down: planes")

    def _volume(self):
        levels = self._shown_levels()
        key = tuple(levels)
        if self.vol8 is None or self.vol8_key != key:
            self.vol8, self.vol8_bin = volume_8bit(self.data.vol, levels)
            self.vol8_key = key
        return self.vol8

    def _colors(self):
        return np.array([self.color(ch.lut) for ch in self.entry.channels], np.float32)

    def draw_3d(self, final):
        """Draw the 3D picture: coarse at once (final False: the mouse is moving), or sharp in a thread (final True)."""
        vol = self._volume()
        cw, ch = max(10, self.canvas.winfo_width()), max(10, self.canvas.winfo_height())
        spacing = (self.data.px_um * self.vol8_bin, self.data.px_um * self.vol8_bin, self.data.z_um or self.data.px_um * self.vol8_bin)
        mode = 0 if self.style.get() == "translucent" else 1
        size = np.array(vol.shape[:0:-1]) * np.array(spacing)
        density = 32 * 2 ** float(self.density.get()) / float(np.linalg.norm(size))   # (per um: a fully bright voxel opaque in 1/32 of the way across)
        rot, zoom, colors = self.rot.copy(), self.zoom, self._colors()
        self.render_gen += 1
        gen = self.render_gen
        if not final:
            w, h = max(8, int(cw * PREVIEW_SCALE)), max(8, int(ch * PREVIEW_SCALE))
            t0 = time.perf_counter()
            img = render(vol, colors, rot, spacing, w, h, zoom, mode, density, smooth=False)
            self._show_3d(img, cw, ch, rot, spacing, zoom, time.perf_counter() - t0, False)
            return

        done = {}

        def work():                     # (in a thread: Tk is not called from it, the picture is picked up by poll)
            t0 = time.perf_counter()
            done["img"] = render(vol, colors, rot, spacing, cw, ch, zoom, mode, density, smooth=True)
            done["took"] = time.perf_counter() - t0

        def poll():
            if self.closed or gen != self.render_gen:
                return
            if "img" not in done:
                self.win.after(15, poll)
                return
            self._show_3d(done["img"], cw, ch, rot, spacing, zoom, done["took"], True)
        threading.Thread(target=work, daemon=True).start()
        self.win.after(15, poll)

    def _show_3d(self, img, cw, ch, rot, spacing, zoom, took, final):
        if self.closed:
            return
        pic = Image.fromarray(img)
        if pic.size != (cw, ch):
            pic = pic.resize((cw, ch), Image.BILINEAR)
        self.photo = ImageTk.PhotoImage(pic)
        c = self.canvas
        c.delete("all")
        c.create_image(0, 0, anchor=tk.NW, image=self.photo)
        for k, (a, b) in enumerate(box_lines(rot, self.vol8.shape[1:], spacing, cw, ch, zoom)):
            c.create_line(*a, *b, fill="#c08040" if k < 4 else BOX)
        d = self.data
        self.status.config(text=f"{d.w * d.px_um:.0f} x {d.h * d.px_um:.0f} x {(d.entry.nz - 1) * (d.z_um or d.px_um):.0f} um, "
                           f"drawn from {self.vol8.shape[3]} x {self.vol8.shape[2]} x {self.vol8.shape[1]} voxels in {took * 1000:.0f} ms"
                           + ("" if final else " (coarse while moving)") + "   Orange edges: plane 1")

    # --- the mouse and keys

    def _start_rotation(self):
        """Looking at the stack a little from the side and above, plane 1 at the top."""
        return turn(turn(np.eye(3), math.radians(30) / 0.01, 0), 0, math.radians(25) / 0.01)

    def reset_view(self):
        self.rot, self.zoom = self._start_rotation(), 1.0
        self.redraw()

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

    def _press(self, e):
        if not self.ready:
            return
        if self.mode.get() == "3d":
            self.drag = (e.x, e.y)
            return
        name = self._panel_at(e.x, e.y)
        self.drag = name
        if name:
            self._set_point_from(name, e.x, e.y)

    def _motion(self, e):
        if not self.ready or self.drag is None:
            return
        if self.mode.get() == "3d":
            x0, y0 = self.drag
            self.rot = turn(self.rot, e.x - x0, e.y - y0)
            self.drag = (e.x, e.y)
            self.draw_3d(final=False)
            self._settle()
        else:
            self._set_point_from(self.drag, e.x, e.y)

    def _release(self, _e):
        self.drag = None

    def _settle(self):
        if self.settle_job is not None:
            self.win.after_cancel(self.settle_job)
        self.settle_job = self.win.after(SETTLE_MS, self._settled)

    def _settled(self):
        self.settle_job = None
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

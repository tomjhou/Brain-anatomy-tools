#!/usr/bin/env python3
"""
cell_detect.py

Finds cells in a section of a JPX stack by brightness and size, one channel at a time. No interface here: Step 6's page
uses it through detect_session.py, and it runs from the command line (see the end) for checking.

How a cell is found, in the frame decoded at full size (0.65 um/px for G3) or half size:

  1. signal = the channel smoothed a little (smooth_um, against pixel noise) minus its surroundings (a rolling-ball
     background background_um wide: see signal_image), so a cell is "brighter than the tissue around it" wherever the
     tissue is brighter or darker, and the rim of a dark hole is not.
  2. every pixel belongs to a brightness peak (find_peaks: maxima at least a smallest cell's radius apart): the one it
     reaches by stepping always to its brightest neighbour (prepare_basins). Touching cells part along the dimmer valley
     between them, as a watershed parts them; densely labelled regions are mostly touching cells.
  3. a peak's pixels whose signal is above `threshold` (the channel's own units, e.g. 0..65535 for 16 bits) are its cell
     (cells_at), kept when its size, as the diameter of a circle of the same area, is between min_um and max_um: smaller
     ones are speckles, larger ones blood vessels or bright tissue; and when its brightest pixel reaches min_peak.

Step 2 is done with the peaks of a BASE_MIN_UM (5 um) smallest cell, whatever the size asked for; a larger smallest
cell then regroups those peaks' pixels to its own peaks (regroup: each base peak's pixels to the nearest), so lumps
closer than its radius still make one cell. Measured on Sox83A, the cells came out as when step 2 was made with the
larger size's own peaks to within a percent at 6 um; at 8-10 um they differed only in how tangles of labelled
processes were cut up (2026-12-06). A smaller smallest cell than BASE_MIN_UM is its own base.

Steps 1 and 2 do not depend on the threshold or the sizes: a preview prepares them once (with a floor below the
threshold) and then finds the cells for any threshold or size in milliseconds.

Each cell: its centre in the frame's full-size pixels (u, v), diameter (um), strength (its peak signal; mean_signal: the mean) and the mean of
every channel over its pixels (as NeuroInfo's _points.csv lists them).

A full-size frame is large (G3: 15780 x 11488 x 3 channels = 1.1 GB as 16-bit numbers), so the work goes in strips of
rows with margins wide enough that no strip edge changes a result; only the frame itself and one strip's working
arrays are in memory at a time.
"""
import math
import time
from dataclasses import dataclass, asdict

import numpy as np

STRIP_ROWS = 2048           # rows per strip (plus margins)
BLANK_LEVEL = 0.02          # the black outside a section's outline: under this share of the picture's median (signal_image)
FILL_STEP = 4               # the filled level is kept for 1 of this many pixels each way (signal_image: filled)
FILL_SMOOTH_UM = 2.0        # the blur (Gaussian sigma) before dark gaps are filled (Params.fill_um)


class Stopped(Exception):
    """prepare_basins was told to stop (its should_stop said so): its result is no longer wanted."""


@dataclass
class Params:
    channel: int = 1            # which channel (0-based)
    skip: int = 0               # 0: full size, 1: half size (the decoder skips the finest 2**skip)
    threshold: float = 5000.0   # signal (brightness above the surroundings, channel units) a cell pixel must exceed
    min_peak: float = 0.0       # the signal a cell's brightest pixel must reach (0: no such limit): with a threshold low enough to
                                # take in a cell's dim parts, what tells it from evenly dim tissue
    min_um: float = 6.0         # smallest cell kept (diameter of a circle of the same area, um)
    max_um: float = 30.0        # largest cell kept
    background_um: float = 40.0 # the surroundings: rolling-ball (opening) disk this wide (um); wider than the largest cell
    smooth_um: float = 1.0      # noise smoothing before the threshold: Gaussian sigma (um)
    fill_um: float = 0.0        # dark gaps up to this wide (um) are filled before the surroundings are measured; 0: none
    mode: str = "nuclear"       # nuclear / both: a cell's pixels must be connected (above the threshold); cytoplasmic: not
                                # (a cell body labelled around an unlabelled nucleus is in pieces). See MODES, cells_at

    @property
    def connected(self):
        return self.mode != "cytoplasmic"

    def as_dict(self):
        return asdict(self)

    @classmethod
    def from_dict(cls, d):
        known = cls.__dataclass_fields__
        return cls(**{k: type(getattr(cls(), k))(v) for k, v in (d or {}).items() if k in known})


# ---- reading a frame -------------------------------------------------------------------------------------------------
def read_stream(jpx_path, frame_box, skip):
    """(I/O only: may be slow on a network drive) the frame's whole codestream, read in one piece. At full size nearly
    all of it is needed anyway, and one large read is quicker than the many small ones a partial read makes (each waits
    for Python, which is busy with the other sections in a run: a partial read then took twice as long). Half size
    decodes from it as well (the decoder skips what it does not need). Returns (bytes, None)."""
    import neuroinfo_stack as ns
    with open(jpx_path, "rb") as f:
        return ns.read_payload(f, frame_box), None


def decode(stream, skip, frame=None):
    """The frame at 1/2**skip as H x W x C (or H x W) integers, decoded on all cores."""
    import imagecodecs
    return imagecodecs.jpeg2k_decode(stream, skipres=skip, numthreads=0)


def channel_of(img, channel):
    return img if img.ndim == 2 else img[..., channel]


# ---- step 1: the signal ----------------------------------------------------------------------------------------------
def _strips(height, margin):
    """(r0, r1, a, b): core rows [r0, r1) of each strip, worked on with rows [a, b) (margin on each side, clipped)."""
    for r0 in range(0, height, STRIP_ROWS):
        r1 = min(height, r0 + STRIP_ROWS)
        yield r0, r1, max(0, r0 - margin), min(height, r1 + margin)


def _blank(small, black, disk):
    """Where a picture is black over more than `disk` (what is outside the section's outline; not a narrow dark gap in the tissue), with
    the pixels along its edge; None if nowhere."""
    import cv2
    dark = (small <= black).view(np.uint8)
    wide = cv2.erode(dark, disk, borderType=cv2.BORDER_REPLICATE)
    if not wide.any():
        return None
    wide = cv2.dilate(cv2.dilate(wide, disk), disk) & dark               # (into its corners, where the disk does not fit)
    return cv2.dilate(wide, np.ones((3, 3), np.uint8)) > 0


def signal_image(channel, px_um, p, filled=None):
    """uint16 H x W: the channel smoothed (smooth_um) minus its surroundings, 0 where darker than them.

    The surroundings are a rolling-ball background (a morphological opening): at every point, the brightest level that a
    disk background_um across fits under. It follows the tissue up to its edges and into dim areas, and leaves out only
    things narrower than the disk (cells). A plain blur would not: next to a dark hole (a vessel, a ventricle, the
    section's edge) it comes out dark, and ordinary tissue at the rim would read as cells.

    Where dark gaps are so close together that no disk fits between them (e.g. a channel another one was subtracted from, which took
    out its vessels), the opening falls to the gaps' level and the tissue between them reads as bright patches. fill_um > 0: gaps
    narrower than that are first filled to the level of the tissue beside them (a morphological closing), for the surroundings only.

    The black outside a section's outline (or its scan) has no say in the surroundings: the blur below would mix it in, and plain
    tissue all along the edge then read as cells (a row of them along a rectangular outline, 2027-01-01).

    filled: a dict that gets, with fill_um > 0, what the filling did, at 1 of FILL_STEP pixels each way, for a picture of it:
    level (uint16, the brightness filled to) and share (uint8, how much of that the filling added: 0 none, 255 all)."""
    import cv2
    h, w = channel.shape
    bg_px = max(2.0, p.background_um / px_um)
    sm_px = p.smooth_um / px_um
    fill_px = max(0.0, p.fill_um) / px_um
    margin = int(math.ceil(bg_px)) + 4
    # (computed on a copy shrunk so the disk is about 16 pixels across: fast at any size)
    f = max(1, int(bg_px // 16))
    if fill_px:                                      # (fine enough for the gaps too: about 8 pixels across)
        f = max(1, min(f, int(fill_px // 8)))
        margin += int(math.ceil(fill_px + 3 * FILL_SMOOTH_UM / px_um)) + 2 * f
        fill_disk = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (max(3, int(round(fill_px / f)) | 1),) * 2)
    k = max(3, int(round(bg_px / f)) | 1)
    disk = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k, k))
    some = channel[::16, ::16]
    some = some[some > 0]
    black = BLANK_LEVEL * float(np.median(some)) if some.size else 0.0
    out = np.empty((h, w), np.uint16)
    if filled is not None and fill_px:
        cols = np.minimum(np.arange(0, w, FILL_STEP) + FILL_STEP // 2, w - 1)
        filled["level"] = np.zeros((-(-h // FILL_STEP), len(cols)), np.uint16)
        filled["share"] = np.zeros_like(filled["level"], np.uint8)
    for r0, r1, a, b in _strips(h, margin):
        crop = channel[a:b].astype(np.float32)
        small = cv2.resize(crop, (max(1, w // f), max(1, (b - a) // f)), interpolation=cv2.INTER_AREA) if f > 1 else crop.copy()
        blank = _blank(small, black, disk)
        if blank is not None:
            small[blank] = 0                         # (the pixels across the edge too)
        if fill_px:                                  # (smoothed first: a closing follows the brightest pixels, so noise would lift it)
            sigma = max(0.5, FILL_SMOOTH_UM / px_um / f)
            small = cv2.GaussianBlur(small, (0, 0), sigma, borderType=cv2.BORDER_REPLICATE)
            if blank is not None:                    # (the black outside not mixed in here either)
                share = cv2.GaussianBlur((~blank).astype(np.float32), (0, 0), sigma, borderType=cv2.BORDER_REPLICATE)
                small = np.where(blank, 0, small / np.maximum(share, 1e-6)).astype(np.float32)
            before = small
            small = cv2.morphologyEx(small, cv2.MORPH_CLOSE, fill_disk, borderType=cv2.BORDER_REPLICATE)
            if filled is not None:
                share = np.clip((small - before) / np.maximum(small, 1e-6), 0, 1) * 255
                if blank is not None:
                    share[blank] = 0
                rows = np.minimum(np.arange(r0, r1, FILL_STEP) + FILL_STEP // 2, h - 1) - a
                for name, x in (("level", small), ("share", share)):
                    x = cv2.resize(x, (w, b - a), interpolation=cv2.INTER_LINEAR) if f > 1 else x
                    filled[name][r0 // FILL_STEP:r0 // FILL_STEP + len(rows)] = np.clip(x[rows][:, cols], 0, 65535)
        small = cv2.morphologyEx(small, cv2.MORPH_OPEN, disk, borderType=cv2.BORDER_REPLICATE)
        opened, sigma = small, max(0.5, k / 8)
        small = cv2.GaussianBlur(opened, (0, 0), sigma)                   # (no blocky steps when enlarged)
        if blank is not None:                        # (near the black: the mean of the tissue's own level. In a corner too tight for the
            near = cv2.dilate(blank.view(np.uint8), disk) > 0             # disk the opening is black as well: the level beside it)
            use = (~(blank | near & (opened <= black))).astype(np.float32)
            share = cv2.GaussianBlur(use, (0, 0), sigma)
            mean = cv2.GaussianBlur(opened * use, (0, 0), sigma) / np.maximum(share, 1e-6)
            small = np.where((share < 0.999) & (share > 0.001), mean, small)
        bg = cv2.resize(small, (w, b - a), interpolation=cv2.INTER_LINEAR) if f > 1 else small
        if sm_px >= 0.3:
            crop = cv2.GaussianBlur(crop, (0, 0), sm_px, borderType=cv2.BORDER_REFLECT)
        np.subtract(crop, bg, out=crop)
        np.clip(crop, 0, 65535, out=crop)
        out[r0:r1] = crop[r0 - a:r1 - a]
    return out


# ---- steps 2 and 3: the cells ------------------------------------------------------------------------------------------
def find_peaks(signal, px_um, min_um):
    """The brightness peaks that seed cells, as (x, y, value) arrays in detection pixels: maxima of the signal smoothed to
    about a quarter of the smallest cell, at least its radius apart (a flat top is one peak). They do not depend on the
    threshold, so a preview finds them once and tries thresholds quickly (find_cells(..., peaks=))."""
    import cv2
    h, w = signal.shape
    sigma = max(0.5, min_um / 4 / px_um)
    r = max(1, int(round(min_um / 2 / px_um)))
    disk = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * r + 1, 2 * r + 1))
    xs, ys, vs = [], [], []
    for r0, r1, a, b in _strips(h, int(math.ceil(3 * sigma)) + r + 2):
        smooth = cv2.GaussianBlur(signal[a:b].astype(np.float32), (0, 0), sigma)
        peaks = ((smooth >= cv2.dilate(smooth, disk)) & (smooth >= 1)).view(np.uint8)
        n, _lab, _st, cent = cv2.connectedComponentsWithStats(peaks, connectivity=8, ltype=cv2.CV_32S)
        x = np.clip(np.round(cent[1:, 0]).astype(int), 0, w - 1)
        y = np.clip(np.round(cent[1:, 1]).astype(int), 0, b - a - 1)
        core = (y + a >= r0) & (y + a < r1)
        xs.append(x[core]); ys.append(y[core] + a); vs.append(smooth[y[core], x[core]])
    return (np.concatenate(xs), np.concatenate(ys), np.concatenate(vs)) if xs else (np.zeros(0, int),) * 2 + (np.zeros(0),)


@dataclass
class Basins:
    """Every pixel brighter than `floor`, with the brightness peak it belongs to: what cells_at needs to find the cells
    at any threshold >= floor in milliseconds (a count and two sums per peak), without looking at the image again.

    A pixel belongs to the peak it reaches by always stepping to its brightest neighbour on the signal smoothed as
    find_peaks smooths it (its drainage basin, seen upside down): touching cells part along the dimmer valley between
    them, as a watershed would part them. A local maximum that find_peaks did not keep (a brighter peak is within a
    smallest cell's radius) belongs to the nearest kept peak."""
    floor: float
    shape: tuple
    peak_x: np.ndarray          # per peak (cell candidate): position in detection pixels, and its signal there
    peak_y: np.ndarray
    peak_s: np.ndarray          # (its brightest pixel's signal: the cell's strength)
    pix_b: np.ndarray           # per pixel above the floor: its peak, position, signal
    pix_x: np.ndarray
    pix_y: np.ndarray
    pix_v: np.ndarray
    # regrouped (regroup) for a larger smallest cell: per pixel its unit (the base peak it was prepared with), and per unit
    # its group (the larger size's peak) and strength; None when the units are the groups (pix_b)
    unit_pix: np.ndarray = None
    unit_group: np.ndarray = None
    unit_s: np.ndarray = None
    edges: tuple = None         # (a, b, saddle): neighbouring units and the brightest link between them (unit_edges)
    tree: tuple = None          # (connected cells) the units' merge tree within their groups (merge_tree)


def prepare_basins(signal, px_um, min_um, floor, peaks=None, should_stop=None):
    """Basins of the pixels whose signal is above `floor` (see Basins). peaks: find_peaks' for min_um (found if not given).
    should_stop(): asked before each strip; True stops it (raises Stopped): a low floor takes long, and is often already
    outdated (a preview's slider moved on)."""
    import cv2
    if peaks is None:
        peaks = find_peaks(signal, px_um, min_um)
    pk_x, pk_y, _ = peaks
    h, w = signal.shape
    floor = max(0, int(math.floor(floor)))
    sigma = max(0.5, min_um / 4 / px_um)                    # (as find_peaks: their maxima are its peaks)
    # an uphill path stays near its cell; a margin of a large cell plus the smoothing keeps strip edges out of it
    margin = int(math.ceil(3 * sigma + 40 / px_um)) + 2
    order = np.argsort(pk_y, kind="stable")
    sy = pk_y[order]
    parts = []
    W2 = w + 2
    for r0, r1, a, b in _strips(h, margin):
        if should_stop is not None and should_stop():
            raise Stopped()
        core = signal[r0:r1] > floor
        if not core.any():
            continue
        starts_y, starts_x = np.nonzero(core)
        starts_y += r0 - a                                   # (rows of the work block a..b)
        smooth = cv2.GaussianBlur(signal[a:b].astype(np.float32), (0, 0), sigma)
        hb = b - a
        # the pixels an uphill path from a start can visit: at least as bright (smoothed) as the dimmest start
        lb = float(smooth[starts_y, starts_x].min())
        P = np.full((hb + 2, W2), -np.inf, np.float32)       # (a border no path steps onto)
        P[1:-1, 1:-1] = smooth
        S = np.flatnonzero(P >= lb)                          # (padded flat indices)
        best = S.copy()
        bestv = P.ravel()[S]
        for dy in (-1, 0, 1):
            for dx in (-1, 0, 1):
                if dy or dx:
                    nb = S + (dy * W2 + dx)
                    nv = P.ravel()[nb]
                    up = nv > bestv
                    best[up] = nb[up]
                    bestv[up] = nv[up]
        lut = np.full(P.size, -1, np.int32)
        lut[S] = np.arange(len(S), dtype=np.int32)
        parent = lut[best]                                   # (compact indices: uphill neighbours are in S too)
        del best, bestv, lut
        root = parent
        while True:                                          # (pointer jumping: each pixel to the top of its path)
            nxt = root[root]
            if np.array_equal(nxt, root):
                break
            root = nxt
        # the tops (local maxima), each to the nearest kept peak (distance transform with labels: in the work block)
        tops = np.unique(root)
        ty, tx = np.divmod(S[tops], W2)
        ty -= 1
        tx -= 1
        lo_i, hi_i = np.searchsorted(sy, a), np.searchsorted(sy, b)
        blk = order[lo_i:hi_i]
        if not len(blk):
            continue
        src = np.full((hb, w), 255, np.uint8)
        src[pk_y[blk] - a, pk_x[blk]] = 0
        _d, labels = cv2.distanceTransformWithLabels(src, cv2.DIST_L2, 3, labelType=cv2.DIST_LABEL_PIXEL)
        label_peak = np.zeros(int(labels.max()) + 1, np.int64)
        label_peak[labels[pk_y[blk] - a, pk_x[blk]]] = blk
        top_peak = np.full(len(S), -1, np.int64)
        top_peak[tops] = label_peak[labels[ty, tx]]
        del labels, src
        # each start: its top's peak
        start_compact = np.searchsorted(S, (starts_y + 1) * W2 + (starts_x + 1))
        peak_of = top_peak[root[start_compact]]
        vals = signal[starts_y + a, starts_x]
        parts.append((peak_of.astype(np.int32), starts_x.astype(np.uint16 if w < 65536 else np.int32),
                      (starts_y + a).astype(np.uint16 if h < 65536 else np.int32), vals))
    cat = lambda i, dt: np.concatenate([p[i] for p in parts]) if parts else np.zeros(0, dt)
    pix_b, pix_v = cat(0, np.int32), cat(3, np.uint16)
    # a cell's strength: its brightest pixel's signal (the same at any threshold it shows at)
    peak_s = np.zeros(len(pk_x), np.float32)
    np.maximum.at(peak_s, pix_b, pix_v)
    return Basins(floor=floor, shape=(h, w), peak_x=pk_x, peak_y=pk_y, peak_s=peak_s,
                  pix_b=pix_b, pix_x=cat(1, np.uint16), pix_y=cat(2, np.uint16), pix_v=pix_v)


def cells_at(B, px_um, p, img=None, scale=1.0):
    """The cells at threshold p.threshold (>= B.floor) and sizes p.min_um..p.max_um: each peak's pixels above the
    threshold are its cell; with p.connected (nuclear, both) only the ones connected above the threshold: a regrouped
    peak's base parts that do not touch above it are cells of their own (each judged by size alone). Same dict as
    find_cells."""
    if p.threshold < B.floor:
        raise ValueError(f"threshold {p.threshold} is below the prepared floor {B.floor}")
    thr = min(65535, max(0, int(math.floor(p.threshold))))
    m = B.pix_v > thr
    peak_s = B.peak_s
    if getattr(p, "connected", False) and B.unit_group is not None:
        comp, n = _units_at(B, thr)                         # (unit -> its connected part)
        b = comp[B.unit_pix[m]]
        live = merge_tree(B)[2]
        peak_s = np.zeros(n, np.float32)
        np.maximum.at(peak_s, comp[live], B.unit_s[live])
    else:
        b = B.pix_b[m]
        n = len(B.peak_x)
    cnt = np.bincount(b, minlength=n).astype(np.float64)
    min_area = math.pi * (p.min_um / px_um / 2) ** 2
    max_area = math.pi * (p.max_um / px_um / 2) ** 2
    keep = np.flatnonzero((cnt >= min_area) & (cnt <= max_area) & (cnt > 0) & (peak_s >= p.min_peak))
    nch = 0 if img is None else (1 if img.ndim == 2 else img.shape[2])
    if not len(keep):
        out = {k: np.zeros(0) for k in ("u", "v", "diameter_um", "area_um2", "strength", "mean_signal")}
        if nch:
            out["channels"] = np.zeros((0, nch))
        return out
    x, y = B.pix_x[m].astype(np.float64), B.pix_y[m].astype(np.float64)
    c = cnt[keep]
    cells = {"u": (np.bincount(b, weights=x, minlength=n)[keep] / c + 0.5) * scale - 0.5,
             "v": (np.bincount(b, weights=y, minlength=n)[keep] / c + 0.5) * scale - 0.5,
             "diameter_um": 2 * np.sqrt(c / math.pi) * px_um, "area_um2": c * px_um ** 2,
             "strength": peak_s[keep], "mean_signal": np.bincount(b, weights=B.pix_v[m], minlength=n)[keep] / c}
    if nch:
        xi, yi = B.pix_x[m].astype(np.intp), B.pix_y[m].astype(np.intp)
        block = img if img.ndim == 3 else img[..., None]
        cells["channels"] = np.column_stack([np.bincount(b, weights=block[yi, xi, k].astype(np.float64), minlength=n)[keep] / c
                                             for k in range(nch)])
    return cells


BASE_MIN_UM = 5.0           # the smallest cell step 2 (prepare_basins) is made for; larger ones regroup (see the top)


def base_um(min_um):
    """The smallest cell size the basins are prepared for: BASE_MIN_UM, or min_um if smaller."""
    return min(BASE_MIN_UM, float(min_um))


def nearest_peak(qx, qy, px_, py_, cell):
    """For each point (qx, qy): the index of the nearest of the points (px_, py_), exactly (ties: the lower index). On a
    grid of `cell` pixels: rings of grid squares are searched outwards until no nearer point can lie beyond them."""
    qx, qy = np.asarray(qx, np.float64), np.asarray(qy, np.float64)
    px_, py_ = np.asarray(px_, np.float64), np.asarray(py_, np.float64)
    out = np.full(len(qx), -1, np.int64)
    if not len(px_) or not len(qx):
        return out
    cell = max(1.0, float(cell))
    gx, gy = np.floor(px_ / cell).astype(np.int64), np.floor(py_ / cell).astype(np.int64)
    gw = int(gx.max()) + 3
    key = (gy + 1) * gw + (gx + 1)
    order = np.argsort(key, kind="stable")
    skey = key[order]
    best_d = np.full(len(qx), np.inf)
    qgx, qgy = np.floor(qx / cell).astype(np.int64), np.floor(qy / cell).astype(np.int64)
    todo = np.arange(len(qx))
    R, done_R = 1, -1
    gh = int(gy.max()) + 3
    while len(todo):
        for dy in range(-R, R + 1):
            for dx in range(-R, R + 1):
                if max(abs(dx), abs(dy)) <= done_R:
                    continue                                   # (that square was searched in an earlier ring)
                cx, cy = qgx[todo] + dx, qgy[todo] + dy
                ok = (cx >= -1) & (cx <= gw - 2) & (cy >= -1) & (cy <= gh - 2)
                k = (cy + 1) * gw + (cx + 1)
                lo = np.where(ok, np.searchsorted(skey, k, "left"), 0)
                hi = np.where(ok, np.searchsorted(skey, k, "right"), 0)
                for j in range(int((hi - lo).max()) if len(lo) else 0):
                    has = lo + j < hi
                    t, cand = todo[has], order[(lo + j)[has]]
                    d = (px_[cand] - qx[t]) ** 2 + (py_[cand] - qy[t]) ** 2
                    better = (d < best_d[t]) | ((d == best_d[t]) & (cand < out[t]))
                    best_d[t[better]] = d[better]
                    out[t[better]] = cand[better]
        # settled: the nearest found lies within R squares, so nothing beyond them is nearer
        todo = todo[~(best_d[todo] <= (R * cell) ** 2)]
        done_R, R = R, 2 * R
        if R * cell > 4 * max(gw, gh) * cell:                  # (every square searched)
            break
    return out


def regroup(B, peaks, px_um, min_um):
    """B (prepared for the base size's peaks) as the basins of `peaks` (find_peaks' for the larger min_um): each base
    peak's pixels go to the nearest of them. Shares B's pixel arrays; milliseconds to a second."""
    pk_x, pk_y, _ = peaks
    r = max(1, int(round(min_um / 2 / px_um)))               # (find_peaks keeps these at least r apart)
    near = nearest_peak(B.peak_x, B.peak_y, pk_x, pk_y, 2 * r)
    if not len(pk_x):
        e = np.zeros(0, np.int32)
        return Basins(floor=B.floor, shape=B.shape, peak_x=pk_x, peak_y=pk_y, peak_s=np.zeros(0, np.float32),
                      pix_b=e, pix_x=B.pix_x[:0], pix_y=B.pix_y[:0], pix_v=B.pix_v[:0])
    peak_s = np.zeros(len(pk_x), np.float32)
    np.maximum.at(peak_s, near, B.peak_s)                    # (a cell's strength: its brightest pixel, as before)
    return Basins(floor=B.floor, shape=B.shape, peak_x=pk_x, peak_y=pk_y, peak_s=peak_s,
                  pix_b=near[B.pix_b].astype(np.int32), pix_x=B.pix_x, pix_y=B.pix_y, pix_v=B.pix_v,
                  unit_pix=B.pix_b, unit_group=near, unit_s=B.peak_s, edges=unit_edges(B))


def unit_edges(B):
    """The neighbouring units (base peaks) of B and, for each pair, its saddle: the brightest link between them, the most
    over every pair of touching pixels (8 neighbours) of min(their signals). Two units' pixels above a threshold touch
    exactly when their saddle is above it. Kept on B (B.edges). Seconds: the pixels are in row order, neighbours found by
    binary search."""
    if B.edges is not None:
        return B.edges
    h, w = B.shape
    lin = B.pix_y.astype(np.int64) * w + B.pix_x
    a_all, b_all, s_all = [], [], []
    for off, need_x in ((1, "right"), (w, None), (w + 1, "right"), (w - 1, "left")):
        tgt = lin + off
        j = np.searchsorted(lin, tgt)
        j[j >= len(lin)] = 0
        ok = lin[j] == tgt
        if need_x == "right":
            ok &= B.pix_x < w - 1
        elif need_x == "left":
            ok &= B.pix_x > 0
        i = np.flatnonzero(ok)
        j = j[i]
        ua, ub = B.pix_b[i], B.pix_b[j]
        d = ua != ub
        i, j, ua, ub = i[d], j[d], ua[d], ub[d]
        a_all.append(np.minimum(ua, ub)); b_all.append(np.maximum(ua, ub))
        s_all.append(np.minimum(B.pix_v[i], B.pix_v[j]))
    a, b, s = np.concatenate(a_all), np.concatenate(b_all), np.concatenate(s_all)
    if len(a):
        key = a.astype(np.int64) * (len(B.peak_x) + 1) + b
        order = np.lexsort((-s.astype(np.int64), key))      # (each pair's brightest link first)
        key, a, b, s = key[order], a[order], b[order], s[order]
        first = np.r_[True, key[1:] != key[:-1]]
        a, b, s = a[first], b[first], s[first]
    B.edges = (a.astype(np.int32), b.astype(np.int32), s)
    return B.edges


def merge_tree(B):
    """The units' merge tree within their groups (kept on B.tree): the units are its leaves; joining two parts of a group
    at saddle s makes a node of height s, its parent. Made by joining the brightest links first (Kruskal), so heights fall
    going up, and the parts of a group connected above a threshold t are the subtrees hanging from nodes above t.
    Returned as binary-lifting tables (up[k]: the 2**k-th ancestor; a root its own) and the nodes' heights."""
    if B.tree is not None:
        return B.tree
    U = len(B.unit_group)
    a, b, s = B.edges
    same = B.unit_group[a] == B.unit_group[b]
    a, b, s = a[same], b[same], s[same]
    order = np.argsort(-s.astype(np.int64), kind="stable")
    a, b, s = a[order].tolist(), b[order].tolist(), s[order].tolist()
    uf = list(range(U))                                      # (union-find over units; node: each set's tree node)
    node = list(range(U))
    parent = list(range(U))
    height = [math.inf] * U

    def find(x):
        while uf[x] != x:
            uf[x] = uf[uf[x]]
            x = uf[x]
        return x
    for x, y, sv in zip(a, b, s):
        rx, ry = find(x), find(y)
        if rx == ry:
            continue
        k = len(parent)
        parent.append(k); height.append(float(sv))
        parent[node[rx]] = k; parent[node[ry]] = k
        uf[ry] = rx
        node[rx] = k
    up = [np.asarray(parent, np.int64)]
    while True:
        nxt = up[-1][up[-1]]
        if np.array_equal(nxt, up[-1]):
            break
        up.append(nxt)
    live = np.flatnonzero(np.bincount(B.unit_pix, minlength=U))   # (the units with pixels: the only ones asked about)
    B.tree = (up, np.asarray(height), live)
    return B.tree


def _units_at(B, thr):
    """Per unit: its connected part's number at threshold thr (its highest ancestor above it, numbered 0..n-1 over the
    units with pixels; 0 for the others, never looked up), and n."""
    up, height, live = merge_tree(B)
    cur = live
    for k in range(len(up) - 1, -1, -1):
        nxt = up[k][cur]
        cur = np.where(height[nxt] > thr, nxt, cur)
    nodes, idx = np.unique(cur, return_inverse=True)
    comp = np.zeros(len(B.unit_group), np.int64)
    comp[live] = idx
    return comp, len(nodes)


def basins_for(signal, px_um, min_um, floor, base_peaks=None, peaks=None, should_stop=None):
    """The basins for smallest cell min_um: prepared for base_um(min_um), regrouped when min_um is larger. base_peaks /
    peaks: find_peaks' for the base size / min_um (found if not given)."""
    b = base_um(min_um)
    if base_peaks is None:
        base_peaks = find_peaks(signal, px_um, b)
    B = prepare_basins(signal, px_um, b, floor, base_peaks, should_stop=should_stop)
    if float(min_um) <= b:
        return B
    return regroup(B, peaks if peaks is not None else find_peaks(signal, px_um, min_um), px_um, min_um)


def find_cells(signal, px_um, p, img=None, scale=1.0, peaks=None):
    """The cells in a signal image (signal_image), as a dict of arrays: u, v (centre, in full-size frame pixels: detection
    pixels times `scale` = 2**skip), diameter_um, area_um2, strength (peak signal), and channels (n x C: each channel's
    mean over the cell's pixels; only when `img`, the decoded frame, is given). peaks: find_peaks' for base_um(p.min_um).
    One threshold: the basins of just the pixels above it (a preview keeps a Basins with a lower floor instead, and
    tries thresholds with cells_at)."""
    return cells_at(basins_for(signal, px_um, p.min_um, p.threshold, base_peaks=peaks), px_um, p, img=img, scale=scale)


def detect_frame(jpx_path, frame_box, px_full_um, p, timings=None):
    """Everything for one frame: read, decode, signal, cells (with every channel's means). timings, if given, gets
    'read', 'decode', 'find' seconds."""
    t0 = time.time()
    stream, frame = read_stream(jpx_path, frame_box, p.skip)
    t1 = time.time()
    img = decode(stream, p.skip, frame)
    del stream
    t2 = time.time()
    scale = 2 ** p.skip
    px = px_full_um * scale
    sig = signal_image(channel_of(img, p.channel), px, p)
    cells = find_cells(sig, px, p, img=img, scale=scale)
    if timings is not None:
        timings.update(read=t1 - t0, decode=t2 - t1, find=time.time() - t2)
    return cells


# ---- command line: one frame, for checking -----------------------------------------------------------------------------
if __name__ == "__main__":
    import argparse
    import neuroinfo_stack as ns
    ap = argparse.ArgumentParser(description="Find cells in one frame of a JPX (prints a summary).")
    ap.add_argument("jpx")
    ap.add_argument("frame", type=int, help="frame index (0-based)")
    ap.add_argument("--pixel-um", type=float, default=0.65)
    for k, v in Params().as_dict().items():
        ap.add_argument("--" + k.replace("_", "-"), type=type(v), default=v)
    a = ap.parse_args()
    params = Params(**{k: getattr(a, k) for k in Params().as_dict()})
    boxes = [b for b in ns.read_boxes(a.jpx) if b.kind == b"jp2c"]
    t = {}
    cells = detect_frame(a.jpx, boxes[a.frame], a.pixel_um, params, t)
    print(f"{len(cells['u'])} cells; read {t['read']:.1f} s, decode {t['decode']:.1f} s, find {t['find']:.1f} s")
    if len(cells["u"]):
        print("diameter um: median %.1f (%.1f .. %.1f); strength median %.0f" % (
            np.median(cells["diameter_um"]), cells["diameter_um"].min(), cells["diameter_um"].max(), np.median(cells["strength"])))

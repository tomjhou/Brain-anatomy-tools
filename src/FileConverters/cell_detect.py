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
     ones are speckles, larger ones blood vessels or bright tissue.

Steps 1 and 2 do not depend on the threshold or the sizes: a preview prepares them once (with a floor below the
threshold) and then finds the cells for any threshold or size in milliseconds.

Each cell: its centre in the frame's full-size pixels (u, v), diameter (um), strength (its peak signal) and the mean of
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


class Stopped(Exception):
    """prepare_basins was told to stop (its should_stop said so): its result is no longer wanted."""


@dataclass
class Params:
    channel: int = 1            # which channel (0-based)
    skip: int = 0               # 0: full size, 1: half size (the decoder skips the finest 2**skip)
    threshold: float = 5000.0   # signal (brightness above the surroundings, channel units) a cell pixel must exceed
    min_um: float = 6.0         # smallest cell kept (diameter of a circle of the same area, um)
    max_um: float = 30.0        # largest cell kept
    background_um: float = 40.0 # the surroundings: rolling-ball (opening) disk this wide (um); wider than the largest cell
    smooth_um: float = 1.0      # noise smoothing before the threshold: Gaussian sigma (um)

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


def signal_image(channel, px_um, p):
    """uint16 H x W: the channel smoothed (smooth_um) minus its surroundings, 0 where darker than them.

    The surroundings are a rolling-ball background (a morphological opening): at every point, the brightest level that a
    disk background_um across fits under. It follows the tissue up to its edges and into dim areas, and leaves out only
    things narrower than the disk (cells). A plain blur would not: next to a dark hole (a vessel, a ventricle, the
    section's edge) it comes out dark, and ordinary tissue at the rim would read as cells."""
    import cv2
    h, w = channel.shape
    bg_px = max(2.0, p.background_um / px_um)
    sm_px = p.smooth_um / px_um
    margin = int(math.ceil(bg_px)) + 4
    # (computed on a copy shrunk so the disk is about 16 pixels across: fast at any size)
    f = max(1, int(bg_px // 16))
    k = max(3, int(round(bg_px / f)) | 1)
    disk = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k, k))
    out = np.empty((h, w), np.uint16)
    for r0, r1, a, b in _strips(h, margin):
        crop = channel[a:b].astype(np.float32)
        small = cv2.resize(crop, (max(1, w // f), max(1, (b - a) // f)), interpolation=cv2.INTER_AREA) if f > 1 else crop.copy()
        small = cv2.morphologyEx(small, cv2.MORPH_OPEN, disk, borderType=cv2.BORDER_REPLICATE)
        small = cv2.GaussianBlur(small, (0, 0), max(0.5, k / 8))          # (no blocky steps when enlarged)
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
    threshold are its cell. Same dict as find_cells."""
    if p.threshold < B.floor:
        raise ValueError(f"threshold {p.threshold} is below the prepared floor {B.floor}")
    thr = min(65535, max(0, int(math.floor(p.threshold))))
    m = B.pix_v > thr
    b = B.pix_b[m]
    n = len(B.peak_x)
    cnt = np.bincount(b, minlength=n).astype(np.float64)
    min_area = math.pi * (p.min_um / px_um / 2) ** 2
    max_area = math.pi * (p.max_um / px_um / 2) ** 2
    keep = np.flatnonzero((cnt >= min_area) & (cnt <= max_area) & (cnt > 0))
    nch = 0 if img is None else (1 if img.ndim == 2 else img.shape[2])
    if not len(keep):
        out = {k: np.zeros(0) for k in ("u", "v", "diameter_um", "area_um2", "strength")}
        if nch:
            out["channels"] = np.zeros((0, nch))
        return out
    x, y = B.pix_x[m].astype(np.float64), B.pix_y[m].astype(np.float64)
    c = cnt[keep]
    cells = {"u": (np.bincount(b, weights=x, minlength=n)[keep] / c + 0.5) * scale - 0.5,
             "v": (np.bincount(b, weights=y, minlength=n)[keep] / c + 0.5) * scale - 0.5,
             "diameter_um": 2 * np.sqrt(c / math.pi) * px_um, "area_um2": c * px_um ** 2,
             "strength": B.peak_s[keep]}
    if nch:
        xi, yi = B.pix_x[m].astype(np.intp), B.pix_y[m].astype(np.intp)
        block = img if img.ndim == 3 else img[..., None]
        cells["channels"] = np.column_stack([np.bincount(b, weights=block[yi, xi, k].astype(np.float64), minlength=n)[keep] / c
                                             for k in range(nch)])
    return cells


def find_cells(signal, px_um, p, img=None, scale=1.0, peaks=None):
    """The cells in a signal image (signal_image), as a dict of arrays: u, v (centre, in full-size frame pixels: detection
    pixels times `scale` = 2**skip), diameter_um, area_um2, strength (peak signal), and channels (n x C: each channel's
    mean over the cell's pixels; only when `img`, the decoded frame, is given). peaks: find_peaks' (found for p.min_um).
    One threshold: the basins of just the pixels above it (a preview keeps a Basins with a lower floor instead, and
    tries thresholds with cells_at)."""
    return cells_at(prepare_basins(signal, px_um, p.min_um, p.threshold, peaks), px_um, p, img=img, scale=scale)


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

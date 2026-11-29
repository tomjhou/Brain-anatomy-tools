#!/usr/bin/env python3
"""
cell_detect.py

Finds cells in a section of a JPX stack by brightness and size, one channel at a time. No interface here: Step 6's page
uses it through detect_session.py, and it runs from the command line (see the end) for checking.

How a cell is found, in the frame decoded at full size (0.65 um/px for G3) or half size:

  1. signal = the channel smoothed a little (smooth_um, against pixel noise) minus its surroundings (a rolling-ball
     background background_um wide: see signal_image), so a cell is "brighter than the tissue around it" wherever the
     tissue is brighter or darker, and the rim of a dark hole is not.
  2. pixels whose signal is above `threshold` (in the channel's own units, e.g. 0..65535 for 16 bits) are cell pixels;
     touching ones are one blob. A blob with more than one brightness peak (peaks at least a smallest cell's radius
     apart) is several touching cells: it is split between its peaks along the dimmer valleys (watershed). Densely
     labelled regions are mostly such blobs: without the split, their cells are lost as "too large".
  3. a cell is kept when its size, as the diameter of a circle of the same area, is between min_um and max_um: smaller
     ones are speckles, larger ones blood vessels or unsplit clumps. Blobs larger than CLUMP_MAX_UM across are not cells
     at all (the threshold is below the tissue's own brightness there) and are skipped.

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
CLUMP_MAX_UM = 300.0        # blobs up to this size (as a circle's diameter, and in height) are split into cells; larger ones skipped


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


def find_cells(signal, px_um, p, img=None, scale=1.0, peaks=None):
    """The cells in a signal image (signal_image), as a dict of arrays: u, v (centre, in full-size frame pixels: detection
    pixels times `scale` = 2**skip), diameter_um, area_um2, strength (peak signal), and channels (n x C: each channel's
    mean over the cell's pixels; only when `img`, the decoded frame, is given). peaks: find_peaks' (found for p.min_um)."""
    import cv2
    if peaks is None:
        peaks = find_peaks(signal, px_um, p.min_um)
    pk_x, pk_y, _pk_v = peaks
    h, w = signal.shape
    min_area = math.pi * (p.min_um / px_um / 2) ** 2
    max_area = math.pi * (p.max_um / px_um / 2) ** 2
    clump_px = max(p.max_um, CLUMP_MAX_UM) / px_um
    clump_area = math.pi * (clump_px / 2) ** 2
    margin = int(math.ceil(clump_px)) + 2      # (a blob whose top row is in a strip's core, and not too big, lies wholly in its margins)
    thr = min(65535, max(0, int(math.floor(p.threshold))))
    nch = 0 if img is None else (1 if img.ndim == 2 else img.shape[2])
    out = {k: [] for k in ("u", "v", "area", "strength", "channels")}
    for r0, r1, a, b in _strips(h, margin):
        sig = signal[a:b]
        mask = (sig > thr).view(np.uint8)
        n, lab, stats, cent = cv2.connectedComponentsWithStats(mask, connectivity=8, ltype=cv2.CV_32S)
        if n <= 1:
            continue
        top, height, area = stats[:, cv2.CC_STAT_TOP], stats[:, cv2.CC_STAT_HEIGHT], stats[:, cv2.CC_STAT_AREA]
        ok = (top + a >= r0) & (top + a < r1)                                 # (each blob once: in the strip of its top row)
        ok &= ~((top + height >= b - a) & (b < h))                            # (cut off by the strip's lower edge: too big)
        ok &= (area >= min_area) & (area <= clump_area) & (height <= clump_px)
        ok[0] = False
        if not ok.any():
            continue
        # the peaks in this strip, and the blob each is in (0: below the threshold)
        sel_pk = (pk_y >= a) & (pk_y < b)
        px_, py_ = pk_x[sel_pk], pk_y[sel_pk] - a
        pk_blob = lab[py_, px_]
        inside = pk_blob > 0
        px_, py_, pk_blob = px_[inside], py_[inside], pk_blob[inside]
        per_blob = np.bincount(pk_blob, minlength=n)
        whole = np.flatnonzero(ok & (per_blob <= 1))                          # one cell each, as they are
        split = np.flatnonzero(ok & (per_blob >= 2))                          # touching cells: split between their peaks
        cells_lab = np.zeros_like(lab)                                        # this strip's cells, numbered 1..
        next_id = 1
        if len(whole):
            remap = np.zeros(n, np.int32)
            remap[whole] = np.arange(1, len(whole) + 1)
            cells_lab = remap[lab]
            next_id = len(whole) + 1
        order = np.argsort(pk_blob, kind="stable")
        starts = np.searchsorted(pk_blob[order], split)
        ends = np.searchsorted(pk_blob[order], split, side="right")
        for blob, s0, s1 in zip(split, starts, ends):
            x0, y0 = stats[blob, cv2.CC_STAT_LEFT], stats[blob, cv2.CC_STAT_TOP]
            bw, bh = stats[blob, cv2.CC_STAT_WIDTH], stats[blob, cv2.CC_STAT_HEIGHT]
            x0p, y0p = max(0, x0 - 1), max(0, y0 - 1)
            x1p, y1p = min(w, x0 + bw + 1), min(b - a, y0 + bh + 1)
            inblob = lab[y0p:y1p, x0p:x1p] == blob
            markers = np.where(inblob, 0, 1).astype(np.int32)                 # 1: outside the blob
            sel = order[s0:s1]
            markers[py_[sel] - y0p, px_[sel] - x0p] = np.arange(2, 2 + len(sel))
            crop = sig[y0p:y1p, x0p:x1p].astype(np.float32)
            hi = float(crop[inblob].max()) or 1.0
            gray = np.clip(255 - crop * (255.0 / hi), 0, 255).astype(np.uint8)  # (bright cell centres low: flooded first)
            cv2.watershed(cv2.merge([gray, gray, gray]), markers)
            pieces = (markers >= 2) & inblob
            target = cells_lab[y0p:y1p, x0p:x1p]
            target[pieces] = markers[pieces] - 2 + next_id
            next_id += len(sel)
        # every cell of this strip: size, centre, peak, channel means
        idx = np.flatnonzero(cells_lab)
        if not len(idx):
            continue
        which = cells_lab.ravel()[idx]
        m = next_id
        cnt = np.bincount(which, minlength=m).astype(np.float64)
        ys, xs = np.divmod(idx, w)
        cu = np.bincount(which, weights=xs, minlength=m)
        cv = np.bincount(which, weights=ys, minlength=m)
        pk = np.zeros(m, np.float32)
        np.maximum.at(pk, which, sig.ravel()[idx])
        keep = (cnt >= min_area) & (cnt <= max_area)
        keep[0] = False
        ids = np.flatnonzero(keep)
        if not len(ids):
            continue
        out["u"].append(((cu[ids] / cnt[ids]) + 0.5) * scale - 0.5)
        out["v"].append(((cv[ids] / cnt[ids]) + a + 0.5) * scale - 0.5)
        out["area"].append(cnt[ids])
        out["strength"].append(pk[ids])
        if nch:
            block = img[a:b].reshape(-1, nch)
            out["channels"].append(np.column_stack([np.bincount(which, weights=block[idx, c].astype(np.float64), minlength=m)[ids]
                                                    / cnt[ids] for c in range(nch)]))
    cat = lambda k, shape=(0,): np.concatenate(out[k]) if out[k] else np.zeros(shape)
    area = cat("area")
    cells = {"u": cat("u"), "v": cat("v"), "diameter_um": 2 * np.sqrt(area / math.pi) * px_um, "area_um2": area * px_um ** 2,
             "strength": cat("strength")}
    if nch:
        cells["channels"] = cat("channels", (0, nch))
    return cells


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

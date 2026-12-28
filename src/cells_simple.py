"""Finds bright, filled cells without Cellpose: brighter than their surroundings, touching ones parted along the dimmer valley between
them (FileConverters/cell_detect.py, the Section Assembler's), then cleaned of processes and linked across planes (cell_outlines.py).
Quick on any computer; not for cells labelled around a dark nucleus, nor for dense labelling. Needs OpenCV."""
import math

import numpy as np

STEPS = {-2: 16.0, -1: 11.0, 0: 8.0, 1: 5.5, 2: 4.0}      # "Find": how far above the surroundings a cell is, in times the image's noise


def label_plane(im, px_um, min_um, max_um, more):
    """The label image of one plane."""
    import cv2
    import cell_detect as cd
    p = cd.Params(min_um=min_um, max_um=max_um, background_um=max(40.0, 1.5 * max_um), smooth_um=1.0)
    signal = cd.signal_image(im, px_um, p)
    middle = float(np.median(signal))
    noise = 1.4826 * float(np.median(np.abs(signal.astype(np.float32) - middle)))
    p.threshold = max(1.0, middle + STEPS[more] * max(noise, 1.0))
    B = cd.basins_for(signal, px_um, min_um, p.threshold)
    lab = np.zeros(im.shape, np.int32)
    lab[B.pix_y, B.pix_x] = B.pix_b + 1
    # Processes are thinner than a third of the smallest cell: opened away. Each basin's largest piece is its cell.
    r = max(1, int(round(min_um / 6 / px_um)))
    disk = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * r + 1, 2 * r + 1))
    kept = cv2.morphologyEx((lab > 0).astype(np.uint8), cv2.MORPH_OPEN, disk)
    lab[kept == 0] = 0
    out = np.zeros_like(lab)
    ys, xs = np.nonzero(lab)
    if not len(ys):
        return out
    ids = lab[ys, xs]
    n = int(ids.max()) + 1
    lo_y, lo_x, hi_y, hi_x = np.full(n, im.shape[0]), np.full(n, im.shape[1]), np.zeros(n, int), np.zeros(n, int)
    np.minimum.at(lo_y, ids, ys), np.minimum.at(lo_x, ids, xs), np.maximum.at(hi_y, ids, ys), np.maximum.at(hi_x, ids, xs)
    smallest = math.pi * (min_um / 2 / px_um) ** 2
    count = np.bincount(ids, minlength=n)
    k = 0
    for j in np.flatnonzero(count >= smallest):
        box = np.s_[lo_y[j]:hi_y[j] + 1, lo_x[j]:hi_x[j] + 1]
        m, pieces, stats, _ = cv2.connectedComponentsWithStats((lab[box] == j).astype(np.uint8), connectivity=4)
        big = 1 + int(np.argmax(stats[1:, cv2.CC_STAT_AREA]))
        if stats[big, cv2.CC_STAT_AREA] >= smallest:
            k += 1
            out[box][pieces == big] = k
    return out


def detect(stack, px_um, scale, min_um, max_um, more, progress=None):
    """The cells of a stack (planes, rows, columns), as cell_outlines.cells_from gives them, in the stack's own pixels. px_um: a pixel's
    size; scale: detect in pixels this many times larger; more: -2 (fewer, surer cells) .. 2; progress(planes done) may raise, to stop."""
    import cv2
    import cell_outlines
    small = [im if scale == 1 else cv2.resize(im, (im.shape[1] // scale, im.shape[0] // scale), interpolation=cv2.INTER_AREA) for im in stack]
    masks = []
    for k, im in enumerate(small):
        masks.append(label_plane(im, px_um * scale, min_um, max_um, more))
        if progress is not None:
            progress(k + 1)
    return cell_outlines.cells_from(masks, small, scale, px_um, min_um, max_um)

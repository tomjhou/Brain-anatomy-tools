"""Cells from label images: the same cell found in several planes of a z-stack linked into one, each with an outline per plane.

Used by the cell detectors (cellpose_worker.py, which runs in Cellpose's own Python environment, and cells_simple.py, in this
program's), so it needs only numpy and OpenCV and imports nothing else of this program's.

A label image has 0 for background and 1, 2, ... for the cells of one plane, as Cellpose gives them."""
import numpy as np
import cv2

LINK_IOU = 0.3       # outlines in neighbouring planes that overlap this much (intersection over union) are the same cell
LINK_GAP = 2         # planes looked back: a cell missed in one plane in between is still one cell
SIMPLIFY_PX = 0.6    # an outline's points may be left out where that moves it less than this (pixels detected in)


def overlaps(a, b):
    """[(IoU, label in a, label in b)] of every pair of cells of two label images that share a pixel."""
    both = (a > 0) & (b > 0)
    if not both.any():
        return []
    pairs, n = np.unique(np.stack([a[both], b[both]]), axis=1, return_counts=True)
    area_a, area_b = np.bincount(a.ravel()), np.bincount(b.ravel())
    return [(k / (area_a[i] + area_b[j] - k), int(i), int(j)) for (i, j), k in zip(pairs.T, n)]


def link(masks):
    """The cells of a stack of label images: [{plane: its label there}]. Each plane's cells are matched one to one, the best
    overlap first, with those last seen in one of the LINK_GAP planes before."""
    cells, last = [], {}                        # (last: (plane, label) -> the cell last seen there)
    for z, m in enumerate(masks):
        found = []
        for back in range(1, LINK_GAP + 1):
            if z - back >= 0:
                found += [(iou, (z - back, i), j) for iou, i, j in overlaps(masks[z - back], m) if (z - back, i) in last and iou >= LINK_IOU]
        taken = {}
        for _, key, j in sorted(found, key=lambda f: -f[0]):
            if key in last and j not in taken:
                taken[j] = last.pop(key)
        for j in np.unique(m):
            if j == 0:
                continue
            cell = taken.get(int(j))
            if cell is None:
                cell = {}
                cells.append(cell)
            cell[z] = int(j)
            last[(z, int(j))] = cell
    return cells


def outline(mask, x0, y0, scale):
    """The outline of a small boolean mask whose corner is at (x0, y0), as [[x, y], ...] in the image's pixels, `scale` of them to a
    pixel of the mask; None if there is none. Holes are filled: a cell labelled around its nucleus is outlined whole."""
    found, _ = cv2.findContours(mask.astype(np.uint8), cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
    if not found:
        return None
    whole = max(found, key=cv2.contourArea)
    c = cv2.approxPolyDP(whole, SIMPLIFY_PX, True)[:, 0, :].astype(float)
    area = cv2.contourArea(c.astype(np.float32))
    if len(c) < 3 or area <= 0:
        return None
    # It runs through the middles of the outermost pixels: widened to enclose as much as all the pixels do (Pick's theorem gives how many).
    middle = c.mean(axis=0)
    c = middle + (c - middle) * np.sqrt((cv2.contourArea(whole) + len(whole) / 2 + 1) / area)
    c = (c + (x0 + 0.5, y0 + 0.5)) * scale          # (a pixel's middle, where the image's pixel 0 spans 0..1, as the viewer has it)
    return [[round(float(x), 1), round(float(y), 1)] for x, y in c]


def cells_from(masks, images, scale, px_um, min_um, max_um):
    """The cells of a stack: [{"z": the plane it is sharpest in, "out": {plane: outline}}], planes counted from the stack's first.
    masks: a label image per plane; images: the plane each came from (same shape); scale: image pixels per pixel of these; px_um: the
    image's pixel size. Kept: those whose diameter (of a circle of the same area, in the plane where it is largest) is min_um..max_um."""
    boxes, sharp = [], []
    for m, im in zip(masks, images):
        n = int(m.max()) + 1
        ys, xs = np.nonzero(m)
        lab = m[ys, xs]
        lo_x, lo_y = np.full(n, m.shape[1]), np.full(n, m.shape[0])
        hi_x, hi_y = np.zeros(n, int), np.zeros(n, int)
        np.minimum.at(lo_x, lab, xs), np.minimum.at(lo_y, lab, ys)
        np.maximum.at(hi_x, lab, xs), np.maximum.at(hi_y, lab, ys)
        boxes.append((lo_x, lo_y, hi_x + 1, hi_y + 1, np.bincount(lab, minlength=n)))
        f = im.astype(np.float32)
        detail = np.abs(f - cv2.GaussianBlur(f, (0, 0), max(1.0, 2.0 / (px_um * scale))))     # (what is lost to a 2 um blur)
        total = np.maximum(np.bincount(lab, weights=f[ys, xs], minlength=n), 1e-6)
        sharp.append(np.bincount(lab, weights=detail[ys, xs], minlength=n) / total)
    out = []
    for cell in link(masks):
        area = {z: boxes[z][4][j] for z, j in cell.items()}
        largest = max(area.values())
        if not min_um <= 2 * np.sqrt(largest / np.pi) * px_um * scale <= max_um:
            continue
        lines = {}
        for z, j in cell.items():
            x0, y0, x1, y1 = (int(b[j]) for b in boxes[z][:4])
            line = outline(masks[z][y0:y1, x0:x1] == j, x0, y0, scale)
            if line is not None:
                lines[z] = line
        if lines:
            best = max((z for z in lines if area[z] >= 0.6 * largest), key=lambda z: sharp[z][cell[z]], default=next(iter(lines)))
            out.append({"z": int(best), "out": lines})
    return out

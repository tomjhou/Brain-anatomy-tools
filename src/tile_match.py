"""How two channels of a tiled scan lie on each other, measured and put right within each of the camera's tiles.

Light of another color is magnified a little differently (by 0.04% between AF594 and AF488 / EGFP, on slides of two brains, 2026-12-31): in a
tile of 2040 pixels, what shifts one channel onto the other then changes by 0.9 pixels from its left to its right side, and likewise from
top to bottom. At the seam it jumps back, so that no one shift is right for a whole section, and it seems to change unpredictably. But it is
the same in every tile: beyond it, the tiles differed by 0.03 to 0.07 pixels (sd). So: shift at a place = shift + grow x (place - its
tile's middle), along x and along y. (That the channels are turned against each other was measured too: 0.05 pixels at most, left out.)

    measure(path, index, base, adjust, z)   (shift, grow), from the tiles of a .czi with the most to go by
    move(a, corner, step, shift, grow, tiles, box)   the picture moved so
    reach(shift, grow, tiles)               how far a pixel is moved at most

Both work on what the .czi says of its tiles (see czi_reader.tiles). Numpy only: the viewer may be installed without scipy."""
import concurrent.futures
import math

import numpy as np

PLACES = 6              # a tile is measured in this many places across and down
TILES = 16              # so many tiles are looked at
SEARCH = 14             # pixels: the channels may be this far off at most
CLEAR = 0.3             # the correlation of the two channels' detail that a place must have to count
MIN_PLACES = 60         # so many of them there must be, in all the tiles
MAX_GROW = 0.005        # more than any lens's: then something else was measured
BIGGEST_TILE = 6000     # pixels (a scan fused into one picture has no tiles to go by)
WORKERS = 6


class NoMatch(ValueError):
    """The two channels can't be matched; the message says why."""


def _bandpass(shape):
    fy, fx = np.fft.fftfreq(shape[0])[:, None], np.fft.rfftfreq(shape[1])[None]
    f2 = -2 * (math.pi ** 2) * (fx * fx + fy * fy)
    return (np.exp(f2) - np.exp(36 * f2)).astype(np.float32)           # (blurred by 1 pixel less blurred by 6)


def _shift(base, adjust, band, window):
    """((x, y) that puts `adjust` on `base`, the correlation there), from their fine detail."""
    got = []
    for a in (base, adjust):
        a = np.fft.irfft2(np.fft.rfft2(np.sqrt(a.astype(np.float32))) * band, a.shape)
        top = np.percentile(np.abs(a), 99.5) + 1e-6             # (a few very bright cells would decide alone)
        got.append(np.clip(a, -top, top) * window)
    b, a = got
    c = np.fft.fftshift(np.fft.irfft2(np.fft.rfft2(b) * np.conj(np.fft.rfft2(a)), b.shape)) / (math.sqrt(float((a * a).sum()) * float((b * b).sum())) + 1e-9)
    my, mx = (n // 2 for n in c.shape)
    c = c[my - SEARCH:my + SEARCH + 1, mx - SEARCH:mx + SEARCH + 1]
    y, x = np.unravel_index(c.argmax(), c.shape)
    if not (0 < y < 2 * SEARCH and 0 < x < 2 * SEARCH):
        return 0.0, 0.0, 0.0

    def between(before, at, after):                             # (the top of a parabola through the highest pixel and its neighbours)
        bend = before - 2 * at + after
        return (before - after) / (2 * bend) if bend else 0.0
    return x - SEARCH + between(*c[y, x - 1:x + 2]), y - SEARCH + between(*c[y - 1:y + 2, x]), float(c[y, x])


def fit(found, at_x, at_y):
    """(shift, grow) from found: an array [tile, row, column] of (x, y, correlation), at_x, at_y: the columns' and rows' places from the
    tile's middle. Each place in the tile counts once, by its median over the tiles: tissue is often on one side of a tile only."""
    ok = found[..., 2] >= CLEAR
    if ok.sum() < MIN_PLACES:
        raise NoMatch("the two channels have too little fine detail in common")
    n = ok.sum(axis=0)
    use = n >= 3
    out = []
    for q, at in ((0, np.broadcast_to(at_x[None, :], use.shape)), (1, np.broadcast_to(at_y[:, None], use.shape))):
        if np.ptp(at[use]) < 0.6 * np.ptp(at) if use.any() else True:
            raise NoMatch("there is tissue on one side of the tiles only")
        v = np.array([np.median(found[ok[:, r, c], r, c, q]) for r, c in zip(*np.nonzero(use))])
        x = np.stack([np.ones(len(v)), at[use]], 1)
        k = np.linalg.lstsq(x, v, rcond=None)[0]
        if np.sqrt(np.mean((v - x @ k) ** 2)) > 0.3 or abs(k[1]) > MAX_GROW:
            raise NoMatch("what the tiles say doesn't agree")
        out.append(k)
    return (round(float(out[0][0]), 2), round(float(out[1][0]), 2)), (round(float(out[0][1]), 7), round(float(out[1][1]), 7))


def measure(path, index, base, adjust, z=0, stop=lambda: False):
    """How channel `adjust` of a .czi's scene is to be moved to lie on channel `base`: (shift, grow). NoMatch if that can't be told."""
    import czi_reader
    pairs = czi_reader.tile_pairs(path, index, base, adjust, z)         # ([(x, y, w, h)], a function that reads the k-th's two pictures)
    boxes, read = pairs
    if not boxes or max(max(b[2:]) for b in boxes) > BIGGEST_TILE:
        raise NoMatch("the scan isn't stored in the camera's tiles")
    # The tiles with the most detail in both channels, by a small picture of the section
    step = 16
    w, h = max(x + w for x, _, w, _ in boxes), max(y + h for _, y, _, h in boxes)
    small = [np.sqrt(czi_reader.read(path, index, c, z, (0, 0, w // step * step, h // step * step), (w // step, h // step)).astype(np.float32))
             for c in (base, adjust)]

    def detail(a, box):
        x, y, bw, bh = (v // step for v in box)
        p = a[max(y, 0):y + bh, max(x, 0):x + bw]
        parts = [q.std() for row in np.array_split(p, 3) for q in np.array_split(row, 3, axis=1) if q.size]
        return float(np.mean(np.minimum(parts, np.median(parts) * 3))) if parts else 0.0        # (all over it, not one bright cell)
    marks = np.array([[detail(a, box) for a in small] for box in boxes])
    marks = np.min(marks / (marks.max(axis=0) + 1e-9), axis=1)
    picked = np.argsort(-marks)[:TILES]

    def look(k):
        if stop():
            raise NoMatch("stopped")
        b, a = read(k)
        bh, bw = (n // PLACES // 32 * 32 for n in b.shape)
        if min(bh, bw) < 4 * SEARCH:
            raise NoMatch("its tiles are too small")
        band, window = _bandpass((bh, bw)), (np.hanning(bh)[:, None] * np.hanning(bw)[None]).astype(np.float32)
        ys, xs = ([round((i + 0.5) * n / PLACES - s / 2) for i in range(PLACES)] for n, s in zip(b.shape, (bh, bw)))
        return ([[_shift(b[y:y + bh, x:x + bw], a[y:y + bh, x:x + bw], band, window) for x in xs] for y in ys],
                np.array(xs) + (bw - b.shape[1]) / 2, np.array(ys) + (bh - b.shape[0]) / 2)
    with concurrent.futures.ThreadPoolExecutor(WORKERS) as pool:
        got = list(pool.map(look, picked))
    return fit(np.array([g[0] for g in got], float), got[0][1], got[0][2])


def reach(shift, grow, tiles):
    """(x, y) pixels that a pixel is moved by at most."""
    return tuple(abs(s) + abs(g) * max((t[k] for t in tiles), default=0) / 2 for s, g, k in zip(shift, grow, (2, 3)))


def _weights(source):
    """For places `source` between pixels: the first of the 6 pixels each is made of, and their weights (Lanczos-3, as channel_subtract.lanczos)."""
    first = np.floor(source).astype(np.intp)
    x = np.arange(-2, 4)[:, None] - (source - first)[None]
    w = np.where(np.abs(x) < 3, np.sinc(x) * np.sinc(x / 3), 0)
    return first - 2, (w / w.sum(axis=0)).astype(np.float32)


def move(a, corner, step, shift, grow, tiles, box):
    """The part box = (first row, end, first column, end) of picture `a` (float32), moved: by shift, and within each of `tiles` (x, y, w, h;
    a later one lies on top) by grow x the distance from its middle. These, and corner, the place of a[0, 0], are in full-resolution
    pixels, `step` of them to a pixel of `a`."""
    r0, r1, c0, c1 = box
    out = np.array(a[r0:r1, c0:c1], np.float32)
    for x, y, w, h in tiles:
        spans = []
        for at, size, origin, lo, hi, s, g in ((y, h, corner[1], r0, r1, shift[1], grow[1]), (x, w, corner[0], c0, c1, shift[0], grow[0])):
            i0, i1 = max(lo, math.ceil((at - origin) / step)), min(hi, math.ceil((at + size - origin) / step))
            if i0 >= i1:
                break
            i = np.arange(i0, i1)
            spans.append((i0, i1, *_weights(i - (s + g * (origin + i * step - at - (size - 1) / 2)) / step)))
        if len(spans) < 2:
            continue
        (y0, y1, first_y, wy), (x0, x1, first_x, wx) = spans
        left, right = max(int(first_x.min()), 0), min(int(first_x.max()) + 6, a.shape[1])
        if left >= right:
            continue
        p = a[:, left:right]
        rows = 0
        for k in range(6):
            rows = rows + p.take(np.clip(first_y + k, 0, len(a) - 1), axis=0) * wy[k][:, None]
        part = 0
        for k in range(6):
            part = part + rows.take(np.clip(first_x + k - left, 0, right - left - 1), axis=1) * wx[k]
        out[y0 - r0:y1 - r0, x0 - c0:x1 - c0] = part
    return np.maximum(out, 0, out=out)

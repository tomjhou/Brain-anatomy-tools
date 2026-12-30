"""Finds damaged files among the reduced copies ("pyramid levels") of a Leica image, and repairs them.

Each level is the one before it halved: 2 x 2 blocks averaged, rounded (LAS X's, and those of Make pyramids: next_level). So two neighbours that
don't agree show that one of them is not what was written, and a file that agrees with neither of its neighbours is the damaged one. The first
level is made from the image itself, through a gamma (see xlef_pyramids): that is checked too, more loosely, for damage to the image.

The damage seen so far (a network drive, 2026): files written in blocks of 512 KB, some of whose blocks were moved 512 bytes toward the start of
the file, the 512 bytes pushed out at the front left at the end of the same or another such block. Such a file is put right exactly, by moving
them back (unshuffle). Where that isn't enough, a level is made again from the one before it, which is exact as well. The first level can't be
made again exactly, so what unshuffle can't put right of it is left alone.

Nothing here writes to a file but write_repair, which keeps the damaged file beside the new one (.bak). The image's own files are only read."""

import collections
import io
import os
import threading
import time

import numpy as np
import tifffile

import xlef_pyramids

BLOCK = 1 << 19             # the blocks files were written in (where damage starts and stops)
SECTOR = 512                # by how much a damaged block's bytes are out of place
TOLERANCE = 2               # levels rounded in another way differ by 1: more is damage
KEPT = ".bak"               # what the damaged file is kept as (added to its name; Save's word for it too)


class Cancelled(Exception):
    """The user stopped it."""


class NotPlain(Exception):
    """A TIFF that can be read, but isn't one plain uncompressed plane: nothing is said of it."""


def _layout(t):
    """(where the pixels of an open TiffFile start, its page) if it is one plain plane, its strips one after another."""
    page = t.pages[0]
    if len(t.pages) != 1 or len(page.shape) != 2 or not page.is_contiguous:
        raise NotPlain
    return page.dataoffsets[0], page


class Level:
    """One file of a pyramid: its bytes, and its pixels in them (a view: changing the one changes the other)."""

    def __init__(self, path, raw=None):
        self.path = path
        self.raw = np.fromfile(path, np.uint8) if raw is None else raw
        with tifffile.TiffFile(io.BytesIO(self.raw)) as t:
            self.offset, page = _layout(t)
            if page.dtype != np.uint8:
                raise NotPlain
            self.shape = page.shape
        if self.offset + self.shape[0] * self.shape[1] > len(self.raw):
            raise ValueError("cut short")

    @property
    def pixels(self):
        n = self.shape[0] * self.shape[1]
        return self.raw[self.offset:self.offset + n].reshape(self.shape)


def halved(a):
    h, w = a.shape[0] // 2, a.shape[1] // 2
    return xlef_pyramids.next_level(a, (w, h))


def wrong_rows(upper, lower):
    """For each row of `lower` (a level): does it differ from what `upper` (the one before it) gives?"""
    want = halved(upper)
    h, w = min(want.shape[0], lower.shape[0]), min(want.shape[1], lower.shape[1])
    d = np.abs(want[:h, :w].astype(np.int16) - lower[:h, :w])
    return (d > TOLERANCE).any(1)


def files_of(entry, levels):
    """[(z, channel), [its file in each level]] of the image's pyramid, or None if it isn't one plain TIFF for each (then it isn't checked)."""
    out, seen = [], set()
    for z in range(entry.nz):
        for c in range(len(entry.own_channels)):
            files = [lv.files.get((z, c)) for lv in levels]
            if not all(files) or any(not f.lower().endswith((".tif", ".tiff")) or os.path.normcase(f) in seen for f in files):
                return None
            seen |= {os.path.normcase(f) for f in files}
            out.append(((z, c), files))
    return out


def judge(agree):
    """Which of a plane's levels are damaged: agree[k] tells whether level k agrees with level k + 1 (None: one of them can't be read). The set of
    their numbers: those that agree with no neighbour. The first or last, whose only neighbour is damaged itself, isn't blamed (if it is wrong too,
    the neighbour can't be repaired from it). Of two levels that agree with nothing else, both: it can't be told which it is."""
    n, bad = len(agree) + 1, set()
    for k in range(n):
        sides = [j for j in (k - 1, k) if 0 <= j < n - 1 and agree[j] is not None]
        if not sides or any(agree[j] for j in sides):
            continue
        if len(sides) == 1:
            other = [j for j in (sides[0] - 1, sides[0] + 1) if 0 <= j < n - 1 and agree[j] is not None]
            if other and not any(agree[j] for j in other):
                continue
        bad.add(k)
    return bad


class Found:
    """What is wrong with one plane (z, c) of an image."""

    def __init__(self, entry, key, files):
        self.entry, self.key, self.files = entry, key, files
        self.bad = {}               # level number (0: the first level, 1/2 size) -> what part of it is damaged (0-1), or None if it can't be read
        self.can = []               # the numbers of those that can be repaired
        self.repairs = {}           # level number -> the Level to write in its place
        self.why = {}               # level number -> why it can't be repaired
        self.image = 0.0            # what part of the image's own file (full resolution) seems damaged, of the places looked at


def check_plane(entry, key, files, stop=None, repair=True, image=None, like=()):
    """Every pixel of one plane's levels: a Found (its .bad empty if all is well). With the repairs of what is damaged, made in memory.
    image: the image's own pixels (a memory map: see _map), for the few of the first level that are in none of its file.
    like: the files of the image's other planes [(one per level)], laid out as this one's are."""
    found = Found(entry, key, files)
    levels = []
    for f in files:
        if stop is not None and stop.is_set():
            raise Cancelled()
        try:
            levels.append(Level(f))
        except NotPlain:
            raise
        except Exception:                       # (no TIFF to be made of it)
            levels.append(None)
    rows = [None if a is None or b is None else wrong_rows(a.pixels, b.pixels) for a, b in zip(levels, levels[1:])]
    bad = judge([None if r is None else not r.any() for r in rows])
    found.unlike = sum(r is not None and r.mean() > .9 for r in rows), sum(r is not None for r in rows)
    if sum(lv is None for lv in levels) * 2 > len(levels):          # (not damage of the kind looked for here: the drive, or the files' kind)
        raise NotPlain
    if {0, 1} <= bad and image is not None:             # (which of the two? the image itself tells)
        if look_at_image(entry, key, levels[0].pixels, stop) == 0:
            bad.discard(0)
    for k, lv in enumerate(levels):
        if lv is None:
            found.bad[k] = None
        elif k in bad:
            sides = [rows[j] for j in (k - 1, k) if 0 <= j < len(rows) and rows[j] is not None]
            found.bad[k] = float(min(s.mean() for s in sides))
    if not found.bad or not repair:
        return found
    now = list(levels)
    for k in sorted(found.bad):
        if stop is not None and stop.is_set():
            raise Cancelled()
        above = now[k - 1] if k and (k - 1 not in found.bad or k - 1 in found.repairs) else None
        below = levels[k + 1] if k + 1 < len(levels) and k + 1 not in found.bad else None
        if above is None and below is None:
            found.why[k] = "there is no good file beside it to repair it from"
            continue
        try:
            new = _repaired(files[k], levels[k], above and above.pixels, below and below.pixels,
                            None if k or image is None else lambda r, x0, x1: from_image(entry, key, image, r, x0, x1),
                            [f[k] for f in like])
        except (ValueError, OSError, NotPlain) as e:
            found.why[k] = str(e) or "it could not be put back together from what is in it"
            continue
        if new is None:
            found.why[k] = "it could not be put back together from what is in it"
        else:
            now[k] = found.repairs[k] = new
    return found


def _repaired(path, level, above, below, pixels=None, like=()):
    """The Level that should be at `path`: made from what is in the file, and from the level before it (above) and after it (below), either of which
    may be None. pixels(row, x0, x1): what a bit of it is, as made from the image. like: files of
    the same layout. None if the result doesn't agree with both of them."""
    raw = np.fromfile(path, np.uint8)
    want = halved(above) if above is not None else None
    if level is None:
        new = _readable_again(path, raw, like)
        if new is None or want is not None and new.shape != want.shape:
            if want is None:
                return None
            buf = io.BytesIO()                  # (nothing left to read its layout from: a plain TIFF, as Make pyramids writes them)
            tifffile.imwrite(buf, want, photometric="minisblack")
            new = Level(path, np.frombuffer(buf.getvalue(), np.uint8).copy())
        elif want is None:
            new = unshuffle(path, raw, new, None, below, pixels, True)
    else:
        new = unshuffle(path, raw, level, want, below, pixels)
    if want is not None:
        h, w = min(want.shape[0], new.shape[0]), min(want.shape[1], new.shape[1])
        new.pixels[:h, :w] = want[:h, :w]
        if (h, w) != tuple(new.shape):          # (a last row or column the one before has no pixels for)
            return None
    good = below is None or not wrong_rows(new.pixels, below).any()
    Level(path, new.raw)                        # (it can be read, as a TIFF: raises ValueError if not)
    return new if good else None


def _put_back(raw, start, head):
    """The bytes of the damaged block at `start` where they belong: `head` (a sector) first, then what is there less its last sector (in a file's last
    block, that may be cut short)."""
    end = min(start + BLOCK, len(raw))
    last = start + (end - start - 1) // SECTOR * SECTOR
    return np.concatenate([head, raw[start:last]])[:end - start]


def _last_sector(raw, start):
    """The last sector of the block at `start`; of a file's last block, which may end inside one, filled up with zeros."""
    end = min(start + BLOCK, len(raw))
    at = start + (end - start - 1) // SECTOR * SECTOR
    out = np.zeros(SECTOR, np.uint8)
    out[:end - at] = raw[at:end]
    return out


def _readable_again(path, raw, like):
    """A file whose first block is damaged has no TIFF header where it should be. The Level with its bytes back in place and the header of a file laid
    out in the same way (`like`: those of the image's other channels, of the same size), or None. (Its own is at the end of a damaged block, but
    perhaps another file's.)"""
    for other in like:
        try:
            head = np.fromfile(other, np.uint8, SECTOR)
            if os.path.getsize(other) != len(raw) or len(head) < SECTOR:
                continue
            new = raw.copy()
            new[:min(BLOCK, len(raw))] = _put_back(raw, 0, head)
            level = Level(path, new)
            if level.shape == Level(other).shape:
                return level
        except Exception:
            continue
    return None


def unshuffle(path, raw, level, want, below, pixels=None, first=False):
    """The Level with its damaged blocks' bytes back where they belong (see the top of the file). want: the pixels it should have, if there is a level
    before it; else `below`, the level after it, tells which blocks are damaged and which sector goes where. A sector that isn't in the file (it is in another one) is made from the image,
    if `pixels` can (see _repaired). first: the first block was damaged, and is back in place in `level` (see _readable_again), but for the pixels in
    its first sector."""
    new = Level(path, level.raw.copy())
    height, width = level.shape
    if want is not None and want.shape != tuple(level.shape):
        want = None

    def off(lv, r0, r1, x0=0, x1=None):
        """How much of rows r0 to r1 (and columns x0 to x1) is not as it should be (0-1)."""
        r0, r1 = max(0, r0), min(height, r1)
        if want is not None:
            a, b = lv.pixels[r0:r1, x0:x1], want[r0:r1, x0:x1]
        else:
            r0, r1, x0, x1 = r0 // 2, min(below.shape[0], (r1 + 1) // 2), x0 // 2, below.shape[1] if x1 is None else min(below.shape[1], (x1 + 1) // 2)
            a, b = halved(lv.pixels[2 * r0:2 * r1, 2 * x0:2 * x1]), below[r0:r1, x0:x1]
        return float((np.abs(a.astype(np.int16) - b) > TOLERANCE).mean()) if a.size and a.shape == b.shape else 0.0

    def put(start, head):
        at = max(start, level.offset if start == 0 else 0)          # (the header is in place already)
        new.raw[at:start + SECTOR] = head[at - start:len(new.raw) - start]

    damaged = [0] if first else []
    for start in range(BLOCK if first else 0, len(raw), BLOCK):
        r0, r1 = -(-(start - level.offset) // width) + 1, (min(start + BLOCK, len(raw)) - level.offset) // width - 1     # (the rows all in it)
        r0, r1 = max(0, r0 + r0 % 2), min(height, r1 - r1 % 2)
        if r1 <= r0 or off(level, r0, r1) == 0:
            continue
        end = min(start + BLOCK, len(raw))
        new.raw[start:end] = _put_back(raw, start, _last_sector(raw, start))
        if off(new, r0, r1) < off(level, r0, r1) / 4:
            damaged.append(start)
        else:                                   # (damaged in some other way)
            new.raw[start:end] = raw[start:end]
    heads = [_last_sector(raw, s) for s in damaged]

    def apart(start):
        """How far the sector now at the front of a block is from the pixels expected there (tells apart sectors that are all within the tolerance)."""
        at, total = max(start, level.offset), 0
        while at < min(start + SECTOR, level.offset + height * width):
            r, x = divmod(at - level.offset, width)
            n = min(start + SECTOR - at, width - x)
            expected = want[r, x:x + n] if want is not None else pixels(r, x, x + n) if pixels is not None else None
            if expected is not None:
                total += int(np.abs(new.raw[at:at + n].astype(np.int16) - expected).sum())
            at += n
        return total

    places = []
    for start in damaged:                       # which of the sectors goes at the front of which block: the best fits first
        r, x = divmod(max(0, start - level.offset), width)
        for i, head in enumerate(heads):
            put(start, head)
            wrong = off(new, r, r + 1, x, min(width, x + SECTOR)) + (off(new, r + 1, r + 2, 0, x + SECTOR - width) if x + SECTOR > width else 0)
            places.append((wrong, apart(start), start, i))
    used, done = set(), set()
    for wrong, _, start, i in sorted(places):
        if start not in done and i not in used and (wrong == 0 or pixels is None):
            put(start, heads[i])
            done.add(start)
            used.add(i)
    for start in damaged:
        if start in done:
            continue
        at = max(start, level.offset)
        while at < start + SECTOR:
            r, x = divmod(at - level.offset, width)
            n = min(start + SECTOR - at, width - x)
            if r >= height:
                break
            new.raw[at:at + n] = pixels(r, x, x + n)
            at += n
    return new


def from_image(entry, key, image, r, x0, x1):
    """Pixels x0 to x1 of row r of the first level, made from the image as LAS X does it (9 in 10 come out the same, the others 1 off)."""
    top = entry.channels[key[1]].max_value
    p = np.asarray(image[2 * r:2 * r + 2, 2 * x0:2 * x1]).astype(np.uint32)
    s = (p[0, ::2] + p[1, ::2] + p[0, 1::2] + p[1, 1::2]) >> 2
    return np.ceil(255 * (np.minimum(s, top) / top) ** (1 / xlef_pyramids.gamma_for(top)) - 1e-9).astype(np.uint8)


# --- a quick look, and the image itself

def _map(path):
    with tifffile.TiffFile(path) as t:
        offset, page = _layout(t)
        return np.memmap(path, page.dtype.newbyteorder(t.byteorder), "r", offset, page.shape)


def _places(a, rows):
    """A row of the next level for each block of `a`'s file (its pixels a memory map): from the middle of it."""
    size = a.shape[1] * a.itemsize
    marks = np.arange(BLOCK // 2, a.offset + a.shape[0] * size, BLOCK)
    r = {int((m - a.offset) // size) // 2 for m in marks} | {0, a.shape[0] // 4, a.shape[0] // 2 - 1}
    return sorted(y for y in r if 0 <= y < rows)


def quick_look(entry, levels):
    """The pyramid files of an image that seem damaged, from one row of each block written: {file}. Quick (some dozen small reads for each level);
    damage of a whole block or more is seen, less may not be."""
    out = set()
    for _, files in files_of(entry, levels) or []:
        maps = []
        for f in files:
            try:
                maps.append(_map(f))
            except NotPlain:
                return set()
            except Exception:
                maps.append(None)
        if sum(m is None for m in maps) * 2 > len(maps):
            continue
        agree, unlike = [], 0
        for a, b in zip(maps, maps[1:]):
            if a is None or b is None or a.dtype != np.uint8 or b.dtype != np.uint8:
                agree.append(None)
                continue
            rows = _places(a, b.shape[0])
            wrong = [bool(wrong_rows(np.asarray(a[2 * y:2 * y + 2]), np.asarray(b[y:y + 1])).any()) for y in rows]
            agree.append(not any(wrong))
            unlike += all(wrong)
        if unlike * 2 > len(agree):             # (made in some other way: nothing can be told)
            continue
        out |= {f for f, m in zip(files, maps) if m is None and os.path.isfile(f)}
        out |= {files[k] for k in judge(agree)}
    return out


def look_at_image(entry, key, first, stop=None):
    """What part of the image's own file of this plane doesn't agree with its first level (its pixels: `first`, known to be good), of the places looked
    at: one in each block written. None if it can't be told (a compressed file, or a level made in some other way)."""
    try:
        a = _map(entry.files[key])
    except Exception:
        return None
    top, c = entry.channels[key[1]].max_value, 0
    if a.dtype.kind != "u" or a.shape[0] // 2 < first.shape[0] or a.shape[1] // 2 < first.shape[1]:
        return None
    power = 1 / xlef_pyramids.gamma_for(top)
    rows, w = _places(a, first.shape[0]), first.shape[1]
    wrong = 0
    for y in rows:
        if stop is not None and stop.is_set():
            raise Cancelled()
        p = np.asarray(a[2 * y:2 * y + 2, :2 * w]).astype(np.uint32)
        s = p[0, ::2] + p[1, ::2] + p[0, 1::2] + p[1, 1::2]
        low, high = (255 * (np.minimum(v, top) / top) ** power for v in (s >> 2, (s + 3) >> 2))
        c = first[y].astype(np.float64)
        wrong += float(((c < low - 2) | (c > high + 2)).mean()) > .05
    part = wrong / max(1, len(rows))
    return None if part > .5 else part


# --- what the viewer has in memory anyway: nothing is read to find a suspicion, a few rows to confirm it

def suspicious_rows(fine, t, i0, j0, coarse, s, top, shifts):
    """The rows of `coarse` where it and `fine` seem to show different things. Both are of one plane, in the image's own values (0 to top): coarse all of
    it at every s-th pixel, fine a part of it at every t-th (t < s), from its column i0 and row j0. shifts: by how many of coarse's pixels a damaged
    block of the one or the other would be moved. Only a suspicion: noise differs between them, so it is looked into (confirm) before anything is said."""
    def bins(first, n, limit):
        at = (first + np.arange(n)) * t // s            # (which of coarse's rows or columns each of fine's falls in; those cut at the edges left out)
        starts = np.flatnonzero(np.r_[True, at[1:] != at[:-1]])
        keep = [k for k in range(1, len(starts) - 1) if at[starts[k]] < limit]
        return (starts[keep], at[starts[keep]], starts[keep[-1] + 1]) if keep else (None, None, 0)
    r, rows, r_end = bins(j0, fine.shape[0], coarse.shape[0])
    c, cols, c_end = bins(i0, fine.shape[1], coarse.shape[1])
    if r is None or c is None or len(rows) < 3 or len(cols) < 24:
        return []
    f = np.add.reduceat(fine[:r_end, :c_end].astype(np.float32), c, axis=1)
    f = np.add.reduceat(f, r, axis=0)
    f /= np.diff(np.r_[r, r_end])[:, None] * np.diff(np.r_[c, c_end])[None]
    power = 1 / xlef_pyramids.gamma_for(top)
    a, b = (255 * (np.clip(v, 0, top) / top) ** power for v in (f, coarse[rows[0]:rows[-1] + 1, cols[0]:cols[-1] + 1].astype(np.float32)))
    apart = np.abs(a - b).mean(1)
    odd = (apart > np.maximum(3, 2.5 * np.median(apart))) | (apart > 12)
    for k in shifts:
        if 2 <= k < a.shape[1] - 16:
            for x, y in ((a, b), (b, a)):
                here, moved = np.abs(x[:, :-k] - y[:, :-k]).mean(1), np.abs(x[:, :-k] - y[:, k:]).mean(1)
                odd |= (here > .5) & (moved < .75 * here)
    return [int(y) for y in rows[odd]]


def confirm(entry, levels, key, rows, online, most=12):
    """Which files of plane `key` are damaged at these rows of the image (some of them are read, in each file, and two rows elsewhere, to see that the
    levels are made as thought): (the pyramid files, whether the image's own is). Files that are online-only are not read."""
    files = dict(files_of(entry, levels) or []).get(key)
    if not files or not rows:
        return set(), False
    maps = []
    for f in [entry.files.get(key)] + files:
        try:
            maps.append(_map(f) if f and not online(f) else None)
        except Exception:                               # (compressed, or unreadable: the look at a section as it opens finds that)
            maps.append(None)
    top = entry.channels[key[1]].max_value
    power = 1 / xlef_pyramids.gamma_for(top)

    def agree(k, y):
        """Does map k agree with map k + 1 at the image's row y? None if it can't be told."""
        a, b = maps[k], maps[k + 1]
        if a is None or b is None or b.dtype != np.uint8 or a.dtype.kind != "u":
            return None
        y >>= k + 1
        if y >= b.shape[0] or 2 * y + 2 > a.shape[0]:
            return None
        two, one = np.asarray(a[2 * y:2 * y + 2]), np.asarray(b[y:y + 1])
        if k:
            return not wrong_rows(two, one).any()
        w = min(two.shape[1] // 2, one.shape[1])
        two, one = two[:, :2 * w].astype(np.uint32), one[0, :w].astype(np.float64)
        total = two[0, ::2] + two[1, ::2] + two[0, 1::2] + two[1, 1::2]
        low, high = (255 * (np.minimum(v, top) / top) ** power for v in (total >> 2, (total + 3) >> 2))
        return float(((one < low - 2) | (one > high + 2)).mean()) <= .05
    picked = [rows[int(i)] for i in np.linspace(0, len(rows) - 1, min(most, len(rows)))]
    near = set(rows)
    height = entry.height
    others = [y for y in (int(height * p) for p in (.13, .37, .59, .83)) if all(abs(y - x) > height // 50 for x in near)][:3]
    pairs = range(len(maps) - 1)
    trusted = [any(agree(k, y) for y in others) for k in pairs]       # (a pair that agrees nowhere is made in some other way)
    bad = set()
    for y in picked:
        bad |= judge([agree(k, y) if trusted[k] else None for k in pairs])
    return {files[k - 1] for k in bad if k}, 0 in bad and len([k for k in pairs if trusted[k]]) > 1 and 1 not in bad


# --- all of a project

class Check:
    """Checks the pyramids of `entries` (whose levels are levels_of(entry)), WORKERS images at a time, and gets the repairs ready in memory as their
    files to write. images: the full-resolution files are looked at as well (slower). run() returns itself: .found (the damaged: [Found]), .skipped
    ({why: [names]}), .checked (images). Raises Cancelled."""

    WORKERS = 3

    def __init__(self, entries, levels_of, online, images=False):
        self.entries, self.levels_of, self.online, self.images = list(entries), levels_of, online, images
        self.cancel = threading.Event()
        self.found, self.skipped, self.checked = [], collections.defaultdict(list), 0
        self.done, self.total, self.name = 0, len(self.entries), ""
        self.lock = threading.Lock()

    def _one(self, entry):
        if self.cancel.is_set():
            raise Cancelled()
        why, out = None, []
        levels = self.levels_of(entry)
        planes = files_of(entry, levels) if len(levels) > 1 else None
        if not levels:
            why = "no pyramid"
        elif planes is None:
            why = "a pyramid of a kind that can't be checked"
        elif any(self.online(f) for _, files in planes for f in files):
            why = "online-only"
        elif not all(os.path.isfile(f) for _, files in planes for f in files):
            why = "pyramid files missing"
        else:
            unlike = [0, 0]
            for key, files in planes:
                full = entry.files.get(key)
                try:
                    image = _map(full) if full and not self.online(full) else None
                except Exception:
                    image = None
                try:
                    f = check_plane(entry, key, files, self.cancel, image=image, like=[g for k, g in planes if k != key])
                    f.can = sorted(f.repairs)
                except NotPlain:
                    unlike = [1, 0]
                    break
                unlike = [a + b for a, b in zip(unlike, f.unlike)]
                if self.images and not self.online(entry.files.get(key) or ""):
                    first = f.repairs.get(0) or (Level(files[0]) if 0 not in f.bad else None)
                    f.image = (look_at_image(entry, key, first.pixels, self.cancel) if first is not None else None) or 0.0
                f.repairs = {}                  # (made again when they are written: they may be many, and large)
                if f.bad or f.image:
                    out.append(f)
            if unlike[0] * 2 > unlike[1]:
                why, out = "a pyramid of a kind that can't be checked", []
        with self.lock:
            self.done += 1
            self.name = entry.name
            if why:
                self.skipped[why].append(entry.name)
            else:
                self.checked += 1
                self.found += out

    def run(self):
        import concurrent.futures
        with concurrent.futures.ThreadPoolExecutor(self.WORKERS) as pool:
            jobs = [pool.submit(self._one, e) for e in self.entries]
            try:
                for j in concurrent.futures.as_completed(jobs):
                    j.result()
            except BaseException:
                self.cancel.set()
                for j in jobs:
                    j.cancel()
                raise
        order = {id(e): k for k, e in enumerate(self.entries)}
        self.found.sort(key=lambda f: (order[id(f.entry)], f.key))
        return self


def _again(found, levels, online):
    """The plane of a Found looked at again now, with its repairs: (its files, a new Found)."""
    entry, key = found.entry, found.key
    planes = files_of(entry, levels) or []
    files = dict(planes).get(key)
    if files is None:
        raise OSError("its pyramid is not as it was")
    full = entry.files.get(key)
    try:
        image = _map(full) if full and not online(full) else None
    except Exception:
        image = None
    return files, check_plane(entry, key, files, image=image, like=[g for k, g in planes if k != key])


def comparison(found, levels, online):
    """To look at before a repair: {number of a damaged level: (its pixels now, or None if it can't be read; repaired, or None if it can't be; those of a
    good level beside it, or None; that one's number)}. Nothing is written."""
    files, now = _again(found, levels, online)

    def pixels(k):
        try:
            return Level(files[k]).pixels
        except Exception:
            return None
    out = {}
    for k in now.bad:
        beside = next((n for n in (k + 1, k - 1, k + 2, k - 2) if 0 <= n < len(files) and n not in now.bad), None)
        out[k] = (pixels(k), now.repairs[k].pixels if k in now.repairs else None, pixels(beside) if beside is not None else None, beside)
    return out


def repair(found, levels, online, only=None):
    """Repair the damaged levels of one plane (a Found of a Check) that can be (only: of these numbers): looked at again now, then written.
    [(file, the damaged one's new name)]"""
    files, now = _again(found, levels, online)
    out = [(files[k], write_repair(files[k], level)) for k, level in now.repairs.items() if only is None or k in only]
    if out:
        try:
            os.utime(found.entry.xlif_path)     # (pictures made from the damaged file, kept by the assembler for this .xlif, are made again)
        except OSError:
            pass
    return out


def write_repair(path, level, wait=5.0):
    """Put a repaired file in place of the damaged one, which is kept as <name>.bak (an earlier one is not overwritten: .bak2, ...). Written beside it
    first, and read back; the damaged file is back in place if anything goes wrong."""
    part, n = path + ".part", 1
    kept = path + KEPT
    while os.path.exists(kept):
        n += 1
        kept = f"{path}{KEPT}{n}"
    try:
        with open(part, "wb") as f:
            f.write(level.raw.tobytes())
            f.flush()
            os.fsync(f.fileno())
        if not np.array_equal(np.fromfile(part, np.uint8), level.raw):
            raise OSError("what was written could not be read back the same")
        end = time.monotonic() + wait
        while True:
            try:
                os.rename(path, kept)
                break
            except PermissionError:             # (still open in a reader: Windows)
                if time.monotonic() > end:
                    raise
                time.sleep(.2)
        try:
            os.rename(part, path)
        except OSError:
            os.rename(kept, path)
            raise
    finally:
        if os.path.exists(part):
            os.remove(part)
    return kept

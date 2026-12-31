"""Zeiss .czi images (ZEN: slide scans, z-stacks) for the XLEF viewer, read with czifile (pip install czifile). Only read, never changed.

A .czi is one file: a directory of tiles, each a rectangle of one channel, z plane and scene (a scanned region: a section, say), somewhere
on the slide's grid of pixels, at full resolution or as part of a pyramid (one stored pixel for scale x scale of the full resolution), and
an XML text with the channels, the pixel size and so on. czifile reads the directory and decodes tiles (JPEG XR, zstd, ...); what is here
puts together the part of a scene that is asked for, from the pyramid level that has the detail, reading only the tiles under it. (slideio
reads .czi too, but took 14 s to open a scan of 1.5 GB, on a network drive; the directory alone, 0.1 s: 2026-12-28.)

vsi_reader passes its describe() and read() on to those here for a .czi, so that the viewer shows both kinds of slide the same way.

  - Overlapping tiles (a scan that ZEN has not stitched and fused): the later one (by its mosaic index) is on top, as in ZEN.
  - The pyramid's tiles need not begin at a whole number of their pixels from the scene's corner: scans were seen with those of level 3
    half a pixel (4 full-resolution pixels) off, and the picture would jump by that when zoomed. So a scene is taken to begin up to a
    coarsest pixel further left and up, where all of its levels' pixels line up (see _origin).
  - ZEN's levels hold (nearly) the pixel at the top-left corner of each scale x scale block, not the block's mean (measured 2026-12-28: they
    lie 0.2 to 0.5 of their pixels off its middle, as corner pixels do). So where there is no level for a step, the corner pixels are taken
    here too, and the viewer places them so (ImageEntry.whole_blocks is False: see XlefViewer._origin).
  - Color pictures (brightfield) become three channels, Red, Green and Blue.
  - A channel made by subtraction (see channel_subtract) is only a recipe, which the viewer keeps beside the .czi: its pixels are worked out
    here as they are read, from the two channels it is made of (see set_made and CziSlide._read_made). Its number comes after the file's own.
  - Of a time series, or of several angles, phases, ...: only the first is shown, and the scene's name says so."""
import collections
import concurrent.futures
import math
import os
import re
import threading
import xml.etree.ElementTree as ET

import numpy as np

import tile_match

try:
    import czifile
except ImportError:              # (the viewer still runs: a .czi then says what to install)
    czifile = None

MISSING = ("Reading Zeiss .czi files needs the Python package czifile, which isn't installed.\n\n"
           "Starting the viewer from its desktop or Start menu shortcut installs it (if the computer is online); "
           "or install it yourself with:  python -m pip install czifile\nThen restart the viewer.")

CACHE_BYTES = 256 << 20          # decoded tiles kept, per file
WORKERS = max(2, min(8, os.cpu_count() or 2))
BAND = 32 << 20                  # a part of more pixels than this is put together, and made smaller, in bands
THREADED = 4 << 20               # a made channel's part of more pixels than this is worked out in several threads
OTHERS = {"T": "time points", "H": "phases", "I": "illuminations", "V": "views", "B": "blocks", "R": "rotations"}
NAMED = {"Red": (255, 0, 0), "Green": (0, 255, 0), "Blue": (0, 0, 255), "Cyan": (0, 255, 255), "Magenta": (255, 0, 255),
         "Yellow": (255, 255, 0), "Gray": (255, 255, 255)}

_POOL = concurrent.futures.ThreadPoolExecutor(WORKERS, thread_name_prefix="czi")        # (decodes tiles; its jobs wait for nothing else)
_FILES = {}                      # normcase path -> (its size and time, CziSlide)
_COUNTS = {}            # normcase(path) -> ((size, date), what count found)
_FILES_LOCK = threading.Lock()
_MADE = {}                       # (normcase path, scene) -> the recipes of the channels made in it: see set_made


def available():
    return czifile is not None


def is_czi(path):
    return path.lower().endswith(".czi")


def slide(path):
    """The file's CziSlide, opened once and shared (again, if the file has changed since)."""
    if czifile is None:
        raise RuntimeError(MISSING)
    st = os.stat(path)
    key, stamp = os.path.normcase(os.path.abspath(path)), (st.st_size, st.st_mtime_ns)
    with _FILES_LOCK:
        got = _FILES.get(key)
        if got is None or got[0] != stamp:
            if got is not None:
                got[1].let_go()
            got = _FILES[key] = (stamp, CziSlide(path))
        return got[1]


def forget(path):
    """Close the file, once what is being read from it is in (its project was closed: it can then be moved or deleted)."""
    with _FILES_LOCK:
        got = _FILES.pop(os.path.normcase(os.path.abspath(path)), None)
    if got is not None:
        got[1].let_go()


def describe(path):
    """Each scene: as vsi_reader.describe, and "luts": each channel's color map."""
    return slide(path).describe()


def read(path, index, c, z, rect, size=None):
    """As vsi_reader.read."""
    s = slide(path)
    try:
        return s.read(index, c, z, rect, size)
    except Exception:
        if not s.unwanted:
            raise
        return slide(path).read(index, c, z, rect, size)        # (closed under this read: see forget)


def count(path):
    """(how many scenes, how many of them have a pyramid). For the list of recent files: one that isn't open already is closed again (an open
    file can't be renamed, moved or deleted)."""
    if czifile is None:
        raise RuntimeError(MISSING)
    st = os.stat(path)
    key, stamp = os.path.normcase(os.path.abspath(path)), (st.st_size, st.st_mtime_ns)
    known = _COUNTS.get(key)
    if known is None or known[0] != stamp:
        with _FILES_LOCK:
            got = _FILES.get(key)
        mine = got is None or got[0] != stamp
        s = CziSlide(path) if mine else got[1]
        try:
            known = _COUNTS[key] = (stamp, (len(s.scenes), sum(1 for sc in s.scenes if len(sc.scales) > 1)))
        finally:
            if mine:
                s.let_go()
    return known[1]


def set_made(path, index, recipes):
    """The channels made in scene `index`, numbered on from the file's own: each {"base", "adjust": a channel's number in the file, or the
    recipe of a made one; "amount", "background", "shift": (x, y) full-resolution pixels, "top": its highest value; perhaps "grow": (x, y), how the shift changes within a tile: see tile_match}. (Kept when the file
    is closed: see forget.)"""
    _MADE[(os.path.normcase(os.path.abspath(path)), index)] = tuple(recipes)


def good_recipe(r, n):
    """`r` is a recipe for a file with n channels of its own (it comes from a file that anyone can edit)."""
    def channel(c):
        return 0 <= c < n if type(c) is int else good_recipe(c, n)
    try:
        grow = r.get("grow", (0, 0))
        return (all(map(channel, (r["base"], r["adjust"]))) and len(r["shift"]) == 2 and r["top"] >= 1
                and len(grow) == 2 and all(abs(v) <= 0.01 for v in grow)
                and all(math.isfinite(v) for v in (r["amount"], r["background"], r["top"], *r["shift"])))
    except (AttributeError, KeyError, TypeError, ValueError):
        return False


def tiles(path, index, c, z=0):
    """Where the camera's tiles of a channel lie in scene `index`: [(x, y, w, h)], full-resolution pixels, those on top last. Of a made
    channel: those of the channel it was made from."""
    s = slide(path)
    return s.places(index, s.own_channel(index, c), z)


def tile_pairs(path, index, c1, c2, z=0):
    """The tiles that two channels both have: [(x, y, w, h)], and a function that gives the k-th's pixels in each, as the camera took them
    (where they overlap too)."""
    s = slide(path)
    return s.tile_pairs(index, s.own_channel(index, c1), s.own_channel(index, c2), z)


def _color(text):
    """A ZEN color, "#AARRGGBB", as a color map's name; None if it isn't one."""
    m = re.fullmatch(r"#(?:[0-9a-fA-F]{2})?([0-9a-fA-F]{6})", (text or "").strip())
    if not m:
        return None
    rgb = tuple(int(m.group(1)[k:k + 2], 16) for k in (0, 2, 4))
    if not any(rgb):
        return None
    return next((name for name, c in NAMED.items() if max(abs(a - b) for a, b in zip(rgb, c)) <= 8), "Gradient (%d,%d,%d)" % rgb)


class Tile:
    """A tile: where it lies (x, y, w, h: full-resolution pixels of the slide), its scale, and its entry in the file's directory."""
    __slots__ = ("x", "y", "w", "h", "scale", "order", "entry")

    def __init__(self, x, y, w, h, scale, order, entry):
        self.x, self.y, self.w, self.h, self.scale, self.order, self.entry = x, y, w, h, scale, order, entry


class Scene:
    """A scene: tiles[(scale, channel, z)] = its Tiles, those on top last."""

    def __init__(self, number):
        self.number = number
        self.tiles = collections.defaultdict(list)
        self.scales = []
        self.x = self.y = self.width = self.height = 0

    def settle(self):
        full = [t for (scale, _, _), tiles in self.tiles.items() if scale == 1 for t in tiles]
        self.scales = sorted({k[0] for k in self.tiles})
        for tiles in self.tiles.values():
            tiles.sort(key=lambda t: t.order)
        self.x, self.y = (_origin(min(getattr(t, a) for t in full), collections.Counter(
            (s, getattr(t, a) % s) for (s, _, _), tiles in self.tiles.items() if s > 1 for t in tiles)) for a in "xy")
        self.width = max(t.x + t.w for t in full) - self.x
        self.height = max(t.y + t.h for t in full) - self.y


def _origin(first, offsets):
    """Where a scene is taken to begin (along x, or y): at `first`, its first tile's place, or up to a coarse pixel before it, so that the
    pixels of as many of its pyramid levels as can be begin a whole number of them from there. offsets: {(scale, a tile's place modulo
    that scale): how many tiles}."""
    best, most = first, sum(n for (s, o), n in offsets.items() if (o - first) % s == 0)
    for back in range(1, max((s for s, _ in offsets), default=1)):
        fit = sum(n for (s, o), n in offsets.items() if (o - (first - back)) % s == 0)
        if fit > most:
            best, most = first - back, fit
    return best


class CziSlide:
    def __init__(self, path):
        self.path = path
        # (its reads take turns, in one file object. Not mapped into memory: a network drive that drops out would then end the program)
        self.file = czifile.CziFile(path)
        self.file.set_lock(True)
        self.lock = threading.Lock()
        self.cache, self.cached = collections.OrderedDict(), 0          # a tile's entry's place in the file -> [its Future, bytes]
        self.reading, self.unwanted = 0, False                          # (reads under way; closed after the last: see let_go)
        self.others = {}                                                # "T": how many there are, ... (see OTHERS)
        self.first = {}
        self.made = None                                                # ({scene: recipes}, instead of set_made's: see czi_to_xlef)
        try:
            self._read_directory()
        except Exception:
            self.file.close()
            raise

    # --- what is in the file

    def _read_directory(self):
        rows = []
        for e in self.file.subblock_directory:
            at = dict(zip(e.dims, zip(e.start, e.shape, e.stored_shape)))
            if "X" in at and "Y" in at:
                rows.append((e, at))
        if not rows:
            raise ValueError("there is no image in it")
        kind = rows[0][0].pixel_type
        self.samples, self.dtype = max(1, int(kind.samples)), np.dtype(kind.dtype)
        if self.dtype not in (np.dtype("uint8"), np.dtype("uint16")) or any(e.pixel_type != kind for e, _ in rows):
            raise ValueError(f"its pixels are of a kind this viewer doesn't show ({', '.join(sorted({e.pixel_type.name for e, _ in rows}))})")
        values = {d: sorted({at[d][0] for _, at in rows if d in at}) for d in "CZ" + "".join(OTHERS)}
        self.others = {d: len(values[d]) for d in OTHERS if len(values[d]) > 1}
        cs, zs = ({v: k for k, v in enumerate(values[d])} or {0: 0} for d in "CZ")
        self.nc, self.nz = len(cs), len(zs)
        scenes = {}
        for e, at in rows:
            if any(at[d][0] != values[d][0] for d in self.others if d in at):
                continue                                                # (the first time point, angle, ... only)
            (x, w, sw), (y, h, sh) = at["X"], at["Y"]
            scale = max(1, round(max(w / max(sw, 1), h / max(sh, 1))))
            number = max(int(e.scene_index), 0)
            sc = scenes.get(number) or scenes.setdefault(number, Scene(number))
            sc.tiles[(scale, cs[at["C"][0]] if "C" in at else 0, zs[at["Z"][0]] if "Z" in at else 0)].append(
                Tile(x, y, w, h, scale, max(int(e.mosaic_index), 0), e))
        self.scenes = [sc for _, sc in sorted(scenes.items()) if any(k[0] == 1 for k in sc.tiles)]
        if not self.scenes:
            raise ValueError("there is no full-resolution image in it")
        for sc in self.scenes:
            sc.settle()

    def _metadata(self):
        md = self.file.metadata() if callable(getattr(self.file, "metadata", None)) else self.file.metadata
        try:
            return ET.fromstring(md if isinstance(md, str) else str(md))
        except ET.ParseError:
            return ET.Element("none")

    def describe(self):
        root = self._metadata()

        def number(text):
            try:
                v = float(text)
                return v if math.isfinite(v) else None
            except (TypeError, ValueError):
                return None
        um = {d.get("Id"): number(d.findtext("Value")) for d in root.iter("Distance")}
        pixel_um, z_um = ((um.get(k) or 0) * 1e6 or None for k in "XZ")
        names = {int(s.get("Index")): (s.get("Name") or "").strip() for s in root.iter("Scene") if (s.get("Index") or "").isdigit()}
        info = root.findall(".//Information/Image/Dimensions/Channels/Channel")
        shown = root.findall(".//DisplaySetting/Channels/Channel")
        whole = np.iinfo(self.dtype).max
        channels, luts, limits = [], [], []
        for c in range(self.nc):
            i, d = (els[c] if c < len(els) else ET.Element("none") for els in (info, shown))
            bits = number(i.findtext("ComponentBitCount")) or number(d.findtext("BitCountRange")) or 0
            top = 2 ** int(bits) - 1 if 1 <= bits <= whole.bit_length() else whole
            name = (d.get("Name") or i.get("Name") or i.findtext("Fluor") or "").strip() or f"Channel {c + 1}"
            low, high = number(d.findtext("Low")), number(d.findtext("High"))       # (parts of the pixels' whole range; left out: 0 and 1)
            given = low is not None or high is not None
            limit = (int(min(max(low or 0, 0) * whole, top - 1)), int(min((1 if high is None else high) * whole, top))) if given else None
            if self.samples > 1:
                for color in ("Red", "Green", "Blue"):
                    channels.append((color if self.nc == 1 else f"{name}: {color}", top))
                    luts.append(color)
                    limits.append(limit or (0, top))
            else:
                channels.append((name, top))
                luts.append(_color(d.findtext("Color")) or _color(i.findtext("Color")))
                limits.append(limit)
        for c, limit in enumerate(limits):
            if limit is None:                       # (ZEN saved none with the scan: shown from the tissue's dark to its bright pixels)
                limits[c] = self._limits(c, channels[c][1])
        note = ", ".join(f"first of {n} {OTHERS[d]}" for d, n in self.others.items())
        out = []
        area = {id(sc): sum(t.w * t.h for (s, _, _), tiles in sc.tiles.items() if s == 1 for t in tiles) for sc in self.scenes}
        whole = os.path.getsize(self.path)
        for k, sc in enumerate(self.scenes):
            name = names.get(sc.number) or (f"Scene {sc.number + 1}" if len(self.scenes) > 1 else
                                            os.path.splitext(os.path.basename(self.path))[0])
            out.append({"name": name + (f" ({note})" if note else ""), "index": k, "width": sc.width, "height": sc.height, "nz": self.nz,
                        "pixel_um": pixel_um, "z_um": z_um, "dtype": self.dtype, "efi": None, "luts": luts,
                        "channels": [(n, top, lo, max(hi, lo + 1)) for (n, top), (lo, hi) in zip(channels, limits)],
                        "pyramid": len(sc.scales) > 1, "photo": self.samples > 1,
                        "bytes": round(whole * area[id(sc)] / max(sum(area.values()), 1))})        # (about: its share of the file)
        return out

    def _limits(self, c, top):
        """(black, white) for a channel, the same for every scene, from small copies of up to six of them (or a tile from the middle of
        each, if it has no pyramid and is large)."""
        found = []
        some = self.scenes if len(self.scenes) <= 6 else [self.scenes[round(k * (len(self.scenes) - 1) / 5)] for k in range(6)]
        for sc in some:
            step = 1
            while max(sc.width, sc.height) / (2 * step) >= 512:
                step *= 2
            if step // max(s for s in sc.scales if s <= step) <= 4 or sc.width * sc.height <= BAND:
                rect = (0, 0, sc.width // step * step, sc.height // step * step)
            else:
                rect = (max(sc.width // 2 - 512, 0), max(sc.height // 2 - 512, 0), min(1024, sc.width), min(1024, sc.height))
                step = 1
            try:
                a = self.read(self.scenes.index(sc), c, self.nz // 2, rect, (rect[2] // step, rect[3] // step))
            except Exception:
                continue
            a = a[a > 0]
            if a.size:
                found.append(np.percentile(a, [2, 99.8]))
        if not found:
            return 0, top
        black, white = min(f[0] for f in found), max(f[1] for f in found)
        return int(min(black, top - 1)), int(min(max(white, black + 1), top))

    def let_go(self):
        with self.lock:
            self.unwanted = True
            idle = not self.reading
        if idle:
            self._close()

    def _close(self):
        self.file.close()
        with self.lock:
            self.cache.clear()
            self.cached = 0

    # --- pixels

    def _decode(self, entry):
        """A tile's pixels (height x width x samples), and which of them are of the image (None: all)."""
        data = entry.read_segment_data(self.file)
        a = np.asarray(data.data(copy=False))
        dims = entry.dims
        for k in reversed([k for k, d in enumerate(dims) if d not in "YXS"]):
            a = a.take(0, axis=k)
        if "S" not in dims:
            a = a[..., None]
        mask = data.mask()
        return a, mask if mask is not None and mask.shape == a.shape[:2] else None

    def _tile(self, entry):
        """The Future of a tile's pixels: decoded already, being decoded, or begun now."""
        key = entry.file_position
        with self.lock:
            got = self.cache.get(key)
            if got is not None and not (got[0].done() and got[0].exception() is not None):      # (one that failed is tried again)
                self.cache.move_to_end(key)
                return got[0]
            if got is not None:
                self.cached -= got[1]
            size = int(np.prod(entry.stored_shape)) * self.dtype.itemsize
            got = self.cache[key] = [_POOL.submit(self._decode, entry), size]
            self.cached += size
            while self.cached > CACHE_BYTES and len(self.cache) > WORKERS:
                self.cached -= self.cache.popitem(last=False)[1][1]
            return got[0]

    def read(self, index, c, z, rect, size=None):
        """Channel c of plane z of scene `index`: the part rect = (x, y, w, h) of it, in full-resolution pixels, at `size` (w, h) (None:
        full resolution). 0 where no tile is."""
        with self.lock:
            self.reading += 1
        try:
            return self._read(index, c, z, rect, size)
        finally:
            with self.lock:
                self.reading -= 1
                last = self.unwanted and not self.reading
            if last:
                self._close()

    def _read(self, index, c, z, rect, size):
        own = self.nc * self.samples
        if c >= own:
            return self._read_made(index, self._recipe(index, c), z, rect, size)
        sc = self.scenes[index]
        x, y, w, h = (int(v) for v in rect)
        sw, sh = (w, h) if not size or not size[0] else (int(size[0]), int(size[1]))
        c, sample = divmod(c, self.samples)
        step = max(1.0, min(w / sw, h / sh))
        scale = max(s for s in sc.scales if s <= step + 1e-6)
        if w * h / scale ** 2 > BAND and sh > 1 and h % sh == 0:        # (much more is read than given: a band at a time)
            rows = max(1, int(sh * BAND * scale ** 2 / (w * h)))
            return np.concatenate([self._part(sc, c, sample, z, scale, x, y + r * (h // sh), w, min(rows, sh - r) * (h // sh), sw,
                                              min(rows, sh - r)) for r in range(0, sh, rows)])
        return self._part(sc, c, sample, z, scale, x, y, w, h, sw, sh)

    def _recipe(self, index, c):
        made = self.made.get(index, ()) if self.made is not None else _MADE.get((os.path.normcase(os.path.abspath(self.path)), index), ())
        k = c - self.nc * self.samples
        if k >= len(made):
            raise ValueError(f"{os.path.basename(self.path)} has no channel {c + 1}")
        return made[k]

    def own_channel(self, index, c):
        """The file's own channel that channel c (a number, or a recipe) is, or was made from."""
        if type(c) is int and c >= self.nc * self.samples:
            c = self._recipe(index, c)
        while type(c) is not int:
            c = c["base"]
        return c

    def places(self, index, c, z):
        sc = self.scenes[index]
        return [(t.x - sc.x, t.y - sc.y, t.w, t.h) for t in sc.tiles.get((1, c // self.samples, z), ())]

    def tile_pairs(self, index, c1, c2, z):
        sc = self.scenes[index]
        one, two = ({(t.x - sc.x, t.y - sc.y, t.w, t.h): t for t in sc.tiles.get((1, c // self.samples, z), ())} for c in (c1, c2))
        both = [k for k in one if k in two]

        def read(k):
            return [self._tile(t[both[k]].entry).result()[0][..., c % self.samples] for t, c in ((one, c1), (two, c2))]
        return both, read

    def _read_made(self, index, recipe, z, rect, size):
        """_read, for a made channel. Of a reduced picture too, each pixel is what the full-resolution one in its place would be (the levels
        hold single pixels, not means), but for the shift, which is then interpolated between pixels that lie `step` apart."""
        import channel_subtract              # (here: it needs Tk, which not all that read a .czi do)
        x, y, w, h = (int(v) for v in rect)
        sw, sh = (w, h) if not size or not size[0] else (int(size[0]), int(size[1]))
        step = max(1, min(w // sw, h // sh))
        if (sw * step, sh * step) != (w, h):            # (not a whole step: made at the next finer one, then averaged)
            cols, rows = -(-w // step), -(-h // step)
            from PIL import Image
            a = self._read_made(index, recipe, z, (x, y, cols * step, rows * step), (cols, rows))
            return np.rint(np.asarray(Image.fromarray(a.astype(np.float32)).resize((sw, sh), Image.BOX))).astype(self.dtype)
        shift, grow = tuple(s / step for s in recipe["shift"]), recipe.get("grow", (0, 0))
        tiles = self.places(index, self.own_channel(index, recipe["adjust"]), z) if any(grow) else ()
        far = tile_match.reach(recipe["shift"], grow, tiles)
        px, py = (math.ceil(s / step) + 3 if any(far) else 0 for s in far)          # (the pixels around it that the shift brings in)
        around = (x - px * step, y - py * step, w + 2 * px * step, h + 2 * py * step)
        base, adjust = ((self._read if type(c) is int else self._read_made)(index, c, z, around, (sw + 2 * px, sh + 2 * py))
                        for c in (recipe["base"], recipe["adjust"]))
        if tiles:
            return channel_subtract.subtract_in_tiles(base, adjust, recipe["amount"], recipe["background"], recipe["top"], recipe["shift"], grow, tiles,
                                                      (x - px * step, y - py * step), step, (py, py + sh, px, px + sw), sh * sw > THREADED)
        out = channel_subtract.subtract_plane(base, adjust, recipe["amount"], recipe["background"], recipe["top"], shift,
                                              threads=base.size > THREADED)
        return out if not (px or py) else np.ascontiguousarray(out[py:py + sh, px:px + sw])

    def _part(self, sc, c, sample, z, scale, x, y, w, h, sw, sh):
        x0, y0 = x // scale, y // scale
        x1, y1 = max(x0 + 1, -(-(x + w) // scale)), max(y0 + 1, -(-(y + h) // scale))
        out = np.zeros((y1 - y0, x1 - x0), self.dtype)
        places = []
        for t in sc.tiles.get((scale, c, z), ()):
            tx, ty = round((t.x - sc.x) / scale), round((t.y - sc.y) / scale)
            if tx < x1 and ty < y1 and tx + t.w // scale + 1 > x0 and ty + t.h // scale + 1 > y0:
                places.append((tx, ty, t.entry))
        for k in range(0, len(places), 4 * WORKERS):                    # (not all of a large scene's tiles in memory at once)
            some = places[k:k + 4 * WORKERS]
            for (tx, ty, _), job in zip(some, [self._tile(entry) for _, _, entry in some]):
                a, mask = job.result()
                a = a[..., sample]
                ax, ay, bx, by = max(x0, tx), max(y0, ty), min(x1, tx + a.shape[1]), min(y1, ty + a.shape[0])
                if bx <= ax or by <= ay:
                    continue
                src = (slice(ay - ty, by - ty), slice(ax - tx, bx - tx))
                to = out[ay - y0:by - y0, ax - x0:bx - x0]
                if mask is None:
                    to[...] = a[src]
                else:
                    np.copyto(to, a[src], where=mask[src])
        if out.shape == (sh, sw):
            return out
        f = out.shape[1] // sw
        if f > 1 and out.shape == (sh * f, sw * f):
            return np.ascontiguousarray(out[::f, ::f])
        from PIL import Image
        a = Image.fromarray(out.astype(np.float32)).resize((sw, sh), Image.BOX)
        return np.rint(np.asarray(a)).astype(self.dtype)

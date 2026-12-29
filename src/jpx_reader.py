"""NeuroInfo / Section Assembler .jpx stacks for the XLEF viewer: each section an image. Only read, never changed.

A .jpx is a row of boxes: one JPEG 2000 codestream per section (all channels together, every section on a canvas of the same size), an
XMP text with the channels' names and colors and the pixel size, and, in those the Section Assembler wrote, a box of JSON that names each
section and says which codestream is its (deleted ones are not in it). vsi_reader passes its describe() and read() on to those here.

  - A codestream gives the picture at 1/2, 1/4, ... as it is decoded, so it has a pyramid of its own; pixel j of 1/2**k is centred on pixel
    2**k * j of the full picture, so it is placed as a corner pixel (ImageEntry.whole_blocks is False), as a .czi's.
  - It is decoded whole, all channels at once, and kept (see Stack.level): some 6 s and 2 GB for 4 channels of 20800 x 13056 at full
    resolution, 0.3 s at 1/8. Decoding just the part on screen was slower (GDAL: 2 to 18 s, 2026-12-29), as the Assembler's codestreams
    have no list of where their packets are. NeuroInfo's have: of those, only what the reduced picture needs is read from the file.
  - The compression loses a little: values stray some past the camera's highest (4095 -> 4270)."""
import collections
import json
import math
import os
import re
import struct
import threading
import xml.sax.saxutils

import numpy as np

from czi_reader import NAMED

XMP_UUID = bytes.fromhex("be7acfcb97a942e89c71999491e3afac")
ALIGNER_UUID = bytes.fromhex("4a686f754c61624a5058416c69676e31")       # (as in FileConverters/neuroinfo_stack: not imported, it installs packages)
CACHE_BYTES = 768 << 20          # decoded pictures kept, per file, besides the one at full resolution
BLANK = 0.002                    # of a section's brightest: what the canvas around it stays under (it is 0, and compression's ripples)
STRAY = 1.15                     # how far past the camera's highest value compression takes some pixels, at most

_FILES = {}                      # normcase path -> (its size and time, Stack)
_FILES_LOCK = threading.Lock()


def is_jpx(path):
    return path.lower().endswith(".jpx")


def available():
    return True                  # (imagecodecs: the viewer can't do without it)


def stack(path):
    """The file's Stack, read once and shared (again, if the file has changed since)."""
    st = os.stat(path)
    key, stamp = os.path.normcase(os.path.abspath(path)), (st.st_size, st.st_mtime_ns)
    with _FILES_LOCK:
        got = _FILES.get(key)
        if got is None or got[0] != stamp:
            got = _FILES[key] = (stamp, Stack(path))
        return got[1]


def forget(path):
    """Let go of the memory its pictures take (its project was closed). The file itself is never held open."""
    with _FILES_LOCK:
        _FILES.pop(os.path.normcase(os.path.abspath(path)), None)


def describe(path):
    """Each section: as vsi_reader.describe, and "luts": each channel's color map."""
    return stack(path).describe()


def read(path, index, c, z, rect, size=None):
    """As vsi_reader.read (index: the section's codestream)."""
    return stack(path).read(index, c, z, rect, size)


def count(path):
    """(how many sections, how many of them have a pyramid: all)."""
    n = len(Stack(path).sections)
    return n, n


def color_map(rgb):
    """The color map for a channel shown in this color."""
    if not any(rgb):
        return "Gray"
    return next((name for name, c in NAMED.items() if max(abs(a - b) for a, b in zip(rgb, c)) <= 8), "Gradient (%d,%d,%d)" % tuple(rgb))


class Stack:
    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        self.one_large = threading.Lock()            # (full-resolution pictures are decoded one at a time: gigabytes each)
        self.cache = collections.OrderedDict()       # (codestream, k) -> [Event, picture at 1/2**k (h, w, channels), error]
        self.boxes = {}                              # codestream -> what content_box found
        self._read_boxes()

    def _read_boxes(self):
        self.streams, xmp, aligner, self.srgb = [], "", None, False
        with open(self.path, "rb") as f:
            end, pos = f.seek(0, 2), 0
            while pos + 8 <= end:
                f.seek(pos)
                head = f.read(16)
                length, kind = struct.unpack(">I4s", head[:8])
                skip = 8
                if length == 1 and len(head) == 16:
                    length, skip = struct.unpack(">Q", head[8:])[0], 16
                elif length == 0:
                    length = end - pos
                if length < skip or pos + length > end:
                    raise ValueError(f"{os.path.basename(self.path)} is damaged, or not all of it is here (at byte {pos:,})")
                f.seek(pos + skip)
                if kind == b"jp2c":
                    self.streams.append((pos + skip, length - skip))
                elif kind == b"uuid":
                    key = f.read(16)
                    if key == XMP_UUID and not xmp:
                        xmp = f.read(length - skip - 16).decode("utf-8", "replace")
                    elif key == ALIGNER_UUID:
                        aligner = f.read(length - skip - 16)
                elif kind == b"jp2h":
                    data = f.read(min(length - skip, 4096))
                    i = data.find(b"colr")
                    self.srgb = i >= 0 and data[i + 4:i + 5] == b"\x01" and data[i + 7:i + 11] == b"\0\0\0\x10"
                pos += length
            if not self.streams:
                raise ValueError(f"{os.path.basename(self.path)} has no pictures in it")
            self.sizes = []                          # (width, height, channels, bits, how many times it can be halved) of each
            for off, length in self.streams:
                f.seek(off)
                self.sizes.append(self._size(f.read(min(length, 4096))))

        def number(name):
            m = re.search(name + r'="([0-9.eE+-]+)"', xmp)
            try:
                v = float(m.group(1)) if m else 0.0
            except ValueError:
                return None
            return v if math.isfinite(v) and v > 0 else None
        self.pixel_um, self.spacing_um = number("xmp:PixelWidth"), number("xmp:SizeZ")
        self.raw_names = re.findall(r'xmp:GroupName="([^"]*)"', xmp)            # (as they are in the file: see jpx_add_channel)
        self.names = [xml.sax.saxutils.unescape(n, {"&quot;": '"', "&apos;": "'"}) for n in self.raw_names]
        self.colors = [tuple(int(v) for v in m) for m in
                       re.findall(r'<xmp:WhiteColor xmp:Red="(\d+)" xmp:Green="(\d+)" xmp:Blue="(\d+)"', xmp)]     # (both: again for each section)
        self.aligner = aligner                       # (that JSON, as bytes; None without it)
        self.sections = self._sections(aligner)

    @staticmethod
    def _size(head):
        """From a codestream's main header (its SIZ and COD segments)."""
        if head[:4] != b"\xff\x4f\xff\x51":
            raise ValueError("a picture in it is not JPEG 2000")
        x1, y1, x0, y0 = struct.unpack(">IIII", head[8:24])
        n = struct.unpack(">H", head[40:42])[0]
        bits = max((head[42 + 3 * i] & 0x7F) + 1 for i in range(n))
        halvings, i = 0, 2
        while i + 4 <= len(head):
            mark, size = struct.unpack(">HH", head[i:i + 4])
            if mark == 0xFF52:
                halvings = head[i + 9]
                break
            if mark == 0xFF90:
                break
            i += 2 + size
        return x1 - x0, y1 - y0, n, bits, halvings

    def _sections(self, aligner):
        """[(codestream, name)] in the sections' order."""
        found = []
        try:
            for k, s in enumerate(json.loads(aligner.decode("utf-8"))["sections"] if aligner else []):
                at = s.get("frame", -1)
                at = k if not isinstance(at, int) or at < 0 else at
                name = os.path.splitext(os.path.basename(str(s.get("name") or "").replace("\\", "/")))[0]
                if at < len(self.streams):
                    found.append((at, name or f"Section {k + 1}"))
        except (ValueError, KeyError, TypeError, AttributeError):
            found = []
        if not found or len({at for at, _ in found}) < len(found):
            found = [(k, f"Section {k + 1}") for k in range(len(self.streams))]
        seen = collections.Counter(name for _, name in found)
        return [(at, name if seen[name] == 1 else f"{name} (section {k + 1})") for k, (at, name) in enumerate(found)]

    def describe(self):
        tops, limits = self._limits()
        out = []
        for at, name in self.sections:
            w, h, n, bits, _ = self.sizes[at]
            channels, luts = [], []
            for c in range(n):
                plain = self.srgb and n == 3 and not self.names
                channels.append((("Red", "Green", "Blue")[c] if plain else self.names[c].strip() if c < len(self.names) and self.names[c].strip()
                                 else f"Channel {c + 1}", tops[c], *limits[c]))
                luts.append(("Red", "Green", "Blue")[c] if plain else color_map(self.colors[c]) if c < len(self.colors) else "Gray")
            out.append({"name": name, "index": at, "width": w, "height": h, "nz": 1, "pixel_um": self.pixel_um, "z_um": None,
                        "dtype": self.dtype(at), "efi": None, "luts": luts, "channels": channels, "pyramid": True, "bytes": self.streams[at][1]})
        return out

    def dtype(self, at):
        return np.dtype(np.uint8 if self.sizes[at][3] <= 8 else np.uint16)

    def _limits(self):
        """(each channel's highest value, its (black, white)), the same for every section, from small copies of three of them."""
        some = sorted({self.sections[round(k * (len(self.sections) - 1) / 4)][0] for k in (1, 2, 3)})
        n = max(s[2] for s in self.sizes)
        bits = max(s[3] for s in self.sizes)
        high, black, white = 0, [[] for _ in range(n)], [[] for _ in range(n)]
        for at in some:
            w, h, _, _, halvings = self.sizes[at]
            k = 0
            while k < halvings and max(w, h) >> k > 1400:
                k += 1
            a = self.level(at, k)
            high = max(high, int(a.max()))
            for c in range(a.shape[2]):
                v = a[..., c]
                v = v[v > max(1, BLANK * int(v.max()))]
                if v.size:
                    lo, hi = np.percentile(v, [2, 99.8])
                    black[c].append(lo)
                    white[c].append(hi)
        top = top_for(high, bits)
        if bits <= 8:
            return [top] * n, [(0, top)] * n
        limits = []
        for c in range(n):
            lo, hi = (min(black[c]), max(white[c])) if black[c] else (0, top)
            lo = int(min(lo, top - 1))
            limits.append((lo, int(min(max(hi, lo + 1), top))))
        return [top] * n, limits

    # --- pixels

    def _stream(self, at, k):
        """The codestream, or (NeuroInfo's) a shorter one with only what the picture at 1/2**k needs."""
        off, length = self.streams[at]
        with open(self.path, "rb") as f:
            if k:
                try:
                    import j2k_partial                  # (in FileConverters)
                    layout = j2k_partial.parse_layout(f, off, length, reduce=k)
                    return j2k_partial.build(f, off, layout, layout.levels - k)
                except (ImportError, j2k_partial.Unsupported, KeyError):
                    pass
            f.seek(off)
            data = f.read(length)
        if len(data) != length:
            raise OSError(f"{os.path.basename(self.path)} ends before the end of this section")
        return data

    def _decode(self, at, k):
        import imagecodecs
        opts = {"skipres": k} if k else {}
        a = imagecodecs.jpeg2k_decode(self._stream(at, k), numthreads=os.cpu_count() or 1, **opts)
        a = a[..., None] if a.ndim == 2 else a
        w, h, n = self.sizes[at][:3]
        if a.shape != (-(-h >> k), -(-w >> k), n):
            raise OSError(f"a picture of another size than expected: {a.shape}")
        return a

    def level(self, at, k):
        """Codestream `at` at 1/2**k, all channels: decoded already, being decoded (waited for), or decoded now."""
        key = (at, k)
        with self.lock:
            got = self.cache.get(key)
            mine = got is None
            if mine:
                got = self.cache[key] = [threading.Event(), None, None]
            else:
                self.cache.move_to_end(key)
        if mine:
            try:
                if k:
                    got[1] = self._decode(at, k)
                else:
                    with self.one_large:
                        self._make_room(full=True)          # (the last one goes first: two would be twice the gigabytes)
                        got[1] = self._decode(at, 0)
            except BaseException as e:
                got[2] = e
                with self.lock:
                    self.cache.pop(key, None)               # (asked for again: tried again)
                raise
            finally:
                got[0].set()
            self._make_room()
        else:
            got[0].wait()
        if got[2] is not None:
            raise OSError(f"{os.path.basename(self.path)}: {got[2]}")
        return got[1]

    def _make_room(self, full=False):
        """Forget the pictures used longest ago. full: those at full resolution, to make room for another."""
        with self.lock:
            done = [key for key, got in self.cache.items() if got[1] is not None]
            if full:
                for key in done:
                    if key[1] == 0:
                        del self.cache[key]
                return
            small = [key for key in done if key[1]]
            total = sum(self.cache[key][1].nbytes for key in small)
            for key in small[:-1]:
                if total <= CACHE_BYTES:
                    break
                total -= self.cache.pop(key)[1].nbytes

    def read(self, at, c, z, rect, size=None):
        """Channel c of codestream `at`: the part rect = (x, y, w, h), in full-resolution pixels, at `size` (w, h) (None: full resolution)."""
        x, y, w, h = (int(v) for v in rect)
        sw, sh = (w, h) if not size or not size[0] else (int(size[0]), int(size[1]))
        step = max(1.0, min(w / sw, h / sh))
        k = min(int(math.log2(step) + 1e-9), self.sizes[at][4])
        a = self.level(at, k)[..., c]
        if x % (1 << k) == y % (1 << k) == 0 and w == sw << k and h == sh << k:
            return np.ascontiguousarray(a[y >> k:(y >> k) + sh, x >> k:(x >> k) + sw])
        across = np.minimum((x + np.arange(sw) * w / sw) / (1 << k), a.shape[1] - 1).astype(int)       # (each pixel: the one at its corner)
        down = np.minimum((y + np.arange(sh) * h / sh) / (1 << k), a.shape[0] - 1).astype(int)
        return a[down[:, None], across]

    def content_box(self, at):
        """(x, y, w, h): the part of the canvas that is not blank, with a margin; all of it, if all of it is (or nothing is)."""
        got = self.boxes.get(at)
        if got is None:
            w, h, _, _, halvings = self.sizes[at]
            k = 0
            while k < halvings and max(w, h) >> k > 1400:
                k += 1
            a = self.level(at, k).max(axis=2)
            there = a > max(1, BLANK * int(a.max()))
            rows, cols = np.flatnonzero(there.any(axis=1)), np.flatnonzero(there.any(axis=0))
            if len(rows):
                x0, y0 = max(int(cols[0]) - 2, 0) << k, max(int(rows[0]) - 2, 0) << k
                x1, y1 = min((int(cols[-1]) + 3) << k, w), min((int(rows[-1]) + 3) << k, h)
                got = (x0, y0, x1 - x0, y1 - y0)
            else:
                got = (0, 0, w, h)
            self.boxes[at] = got
        return got

    def let_go(self):
        with self.lock:
            self.cache.clear()


def top_for(high, bits):
    """The highest value the camera could give, from the highest there is in the (compressed) picture and its bits: most are of 12 bits,
    kept in 16."""
    return next((2 ** b - 1 for b in (8, 12, 14) if b <= bits and high <= (2 ** b - 1) * (STRAY if b < bits else 1)), 2 ** bits - 1)

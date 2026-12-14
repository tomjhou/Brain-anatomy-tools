"""TIFF section images for the assembler: the one place it reads .tif / .tiff files (step 1 and the aligner; user, 2026-12-14).

A TIFF is one section, like a .jp2: 8- or 16-bit, gray or RGB, or with any number of channels (ImageJ's composites, OME or plain; compressed,
tiled or with reduced copies (a pyramid) in it). LAS X exports one file per channel, "<name>--C00.tif", "<name>--C01.tif", ...: those together
are ONE section, known by the first of them (first_of), and its channels are all the files of that name in the folder (channel_files).

Not taken (ValueError, saying why): layers (z) or time points, several separate pictures, pixels that are not 8- or 16-bit.

The pixel size is what the file says as a microscope's calibration: OME's PhysicalSizeX, ImageJ's unit, or a resolution per centimetre
(LAS X). Dots per inch say how to print it, not how large the tissue is, so then it is 0 and step 1 asks.

These files can be big (4 GB for a 20x composite of 4 channels), often on a network drive, so the reduced copy that the outlines are found on
and the aligner shows is made in one read, a channel at a time, and kept on disk (reduced); only the export reads them whole."""
import hashlib
import os
import re
import threading
from dataclasses import dataclass
from html import unescape

import cv2
import numpy as np

TIFF_SUFFIXES = (".tif", ".tiff")
PLAUSIBLE_UM = (0.02, 60.0)           # (a pixel size outside this is not a microscope's: e.g. 300 dots per inch, written per cm, is 85 um)
COLORS = ((0, 160, 255), (0, 255, 91), (255, 1, 0), (255, 255, 255))     # (section_project.DEFAULT_COLORS)
RGB_NAMED = (("red", (255, 0, 0)), ("green", (0, 255, 0)), ("blue", (0, 0, 255)))
UNIT_UM = {"um": 1.0, "µm": 1.0, "μm": 1.0, "micron": 1.0, "microns": 1.0, "micrometer": 1.0, "micrometre": 1.0,
           "nm": 1e-3, "mm": 1e3, "cm": 1e4}
MINISWHITE, MINISBLACK, RGB, PALETTE, YCBCR = 0, 1, 2, 3, 6
CHANNEL_FILE = re.compile(r"(.+)--C(\d+)\.tiff?$", re.IGNORECASE)
CACHE_DIR = os.path.join(os.environ.get("LOCALAPPDATA", os.path.expanduser("~")), "JhouLab", "jpx_aligner_cache")   # (the aligner's)


def _tifffile():
    try:
        import tifffile
    except ImportError:
        import neuroinfo_stack as ns
        ns.ensure_packages({"tifffile": "tifffile"}, exit_on_failure=False)
        import tifffile
    return tifffile


def is_tiff(path):
    return path.lower().endswith(TIFF_SUFFIXES)


def display_name(path):
    """How a TIFF is named to the user: its file's name, with its folder's before it if the name has no number to tell the sections apart
    (ImageJ's "Composite.tif", one in each section's folder)."""
    folder, name = os.path.split(os.path.abspath(path))
    parent = os.path.basename(folder)
    return f"{parent} / {name}" if parent and not re.search(r"\d", os.path.splitext(name)[0]) else name


# ------------------------------------------------------------------ one file per channel

def channel_files(path):
    """The files of a section: [path], or for "<name>--C0N.tif" every such file of that name beside it, in channel order."""
    m = CHANNEL_FILE.match(os.path.basename(path))
    if not m:
        return [path]
    folder, stem, found = os.path.dirname(path), m.group(1).lower(), {}
    try:
        names = os.listdir(folder or ".")
    except OSError:
        return [path]
    for n in sorted(names):
        k = CHANNEL_FILE.match(n)
        if k and k.group(1).lower() == stem:
            found.setdefault(int(k.group(2)), os.path.join(folder, n))
    return [found[c] for c in sorted(found)] or [path]


def first_of(path):
    """The file a section is known by: the first of its channels' files (so that choosing any or all of them adds it once)."""
    return channel_files(path)[0]


# ------------------------------------------------------------------ what a file holds

@dataclass
class TiffInfo:
    width: int
    height: int
    pixel_um: float        # 0: the file doesn't say
    channels: list         # (name, (r, g, b)) for each
    rgb: bool              # a color picture (red, green and blue of one camera), not separate channels
    size_bytes: int
    sample_bytes: int = 2  # 1 (8-bit) or 2 (16-bit)


def _ome_channels(xml):
    """[(name, color or None)] of the first image of an OME-TIFF, and its pixel size in um (0: not said)."""
    first = re.split(r"<(?:\w+:)?Image[\s>]", xml)[1:2]
    if not first:
        return [], 0.0

    def attr(tag, name):
        m = re.search(r'\b%s="([^"]*)"' % name, tag)
        return m.group(1) if m else None
    out = []
    for tag in re.findall(r"<(?:\w+:)?Channel\s[^>]*>", first[0]):
        try:
            v = int(attr(tag, "Color")) & 0xFFFFFFFF          # (red, green, blue, alpha, as one signed number)
            color = (v >> 24, v >> 16 & 255, v >> 8 & 255)
        except (TypeError, ValueError):
            color = None
        out.append((unescape(attr(tag, "Name") or ""), color if color and max(color) >= 40 else None))
    px = 0.0
    pixels = re.search(r"<(?:\w+:)?Pixels\s[^>]*>", first[0])
    if pixels:
        try:
            px = float(attr(pixels.group(0), "PhysicalSizeX")) * UNIT_UM.get(unescape(attr(pixels.group(0), "PhysicalSizeXUnit") or "um"), 0.0)
        except (TypeError, ValueError):
            px = 0.0
    return out, px


def _pixel_um(page, unit):
    """The pixel size in um from the resolution tag, with ImageJ's unit if there is one; 0 if it is not a calibration."""
    tag = page.tags.get("XResolution")
    if tag is None:
        return 0.0
    num, den = tag.value if isinstance(tag.value, tuple) else (tag.value, 1)
    if not num or not den:
        return 0.0
    unit = re.sub(r"\\u00b5", "µ", unit or "", flags=re.IGNORECASE).strip().lower()
    if unit in UNIT_UM:
        return UNIT_UM[unit] * den / num
    tag = page.tags.get("ResolutionUnit")
    if not unit and tag is not None and int(tag.value) == 3:
        return 1e4 * den / num
    return 0.0


def _ramp_color(table):
    """The color of a colormap (3 x 256) that only goes from black to one color (a channel shown in it); None for any other map."""
    t = np.asarray(table, float)
    if t.ndim != 2 or t.shape[0] != 3 or t.shape[1] < 2:
        return None
    t = t / (65535.0 if t.max() > 255 else 255.0)
    if t[:, -1].max() < 0.15 or np.abs(t - t[:, -1:] * np.linspace(0, 1, t.shape[1])).max() > 0.02:
        return None
    return tuple(int(round(v * 255)) for v in t[:, -1])


def _series(tf, name):
    """The picture of a file: its largest series (a thumbnail or label may come with it). ValueError if there are several."""
    def area(s):
        size = dict(zip(s.axes, s.shape))
        return size.get("X", 0) * size.get("Y", 0)
    found = [s for s in tf.series if area(s)]
    if not found:
        raise ValueError(f"{name} doesn't hold a picture.")
    best = max(found, key=area)
    if sum(area(s) == area(best) for s in found) > 1:
        raise ValueError(f"{name} holds several separate pictures; this takes files with one section each.")
    return best


def _layout(series, name):
    """(channel axis or None, number of channels) of a series. ValueError for what can't be taken."""
    dtype, page = np.dtype(series.dtype), series.keyframe
    if dtype.kind != "u" or dtype.itemsize > 2:
        raise ValueError(f"{name}: its pixels are {dtype.name}; only 8-bit and 16-bit images can be used "
                         "(in ImageJ: Image > Type > 16-bit, then save a copy).")
    if int(page.photometric) not in (MINISWHITE, MINISBLACK, RGB, PALETTE, YCBCR):
        raise ValueError(f"{name}: its colors are stored as {getattr(page.photometric, 'name', page.photometric)}; save it as RGB or gray.")
    size = {a: n for a, n in zip(series.axes, series.shape) if n > 1 and a not in "YX"}
    what = {"Z": "layers (z)", "T": "time points"}
    axes = [a for a in size if a in "CS"]
    for a, n in size.items():
        if a in "CS":
            continue
        if a not in what and not axes and n <= 4:          # (a few pages that nothing is said about: channels)
            axes.append(a)
            continue
        raise ValueError(f"{name} has {n} {what.get(a, 'pages')}; this takes one picture per section. In ImageJ, make one of them "
                         "(Image > Stacks > Z Project), or if they are its channels, say so (Image > Hyperstacks > Stack to Hyperstack), "
                         "then save a copy.")
    if len(axes) > 1:
        raise ValueError(f"{name} has several channels of color pictures; save it as RGB, or with one gray picture per channel.")
    return (axes[0], size[axes[0]]) if axes else (None, 1)


def _is_rgb(series, axis, n):
    return axis == "S" and n >= 3 and int(series.keyframe.photometric) in (RGB, YCBCR)


def _describe_file(path):
    tifffile, name = _tifffile(), os.path.basename(path)
    try:
        with tifffile.TiffFile(path) as tf:
            series = _series(tf, name)
            axis, n = _layout(series, name)
            size = dict(zip(series.axes, series.shape))
            page, ij = series.keyframe, tf.imagej_metadata or {}
            rgb = _is_rgb(series, axis, n)
            planes = int(np.prod([k for x, k in zip(series.axes, series.shape) if x not in "YXS"] or [1]))
            if tf.is_imagej and isinstance(ij.get("images"), int) and ij["images"] > planes:
                raise ValueError(f"{name} should hold {ij['images']} pictures, but only {planes} can be read: it ends early (an incomplete copy?).")
            ome, px = _ome_channels(tf.ome_metadata) if tf.ome_metadata else ([], 0.0)
            unit = ij.get("unit")
            px = px or _pixel_um(page, unit if isinstance(unit, str) else "pixel" if tf.is_imagej else None)
            map_ = page.colormap if int(page.photometric) == PALETTE else None
            if rgb:
                channels = list(RGB_NAMED)
            elif map_ is not None and n == 1 and _ramp_color(map_) is None:
                channels, rgb = list(RGB_NAMED), True              # (a picture of indexed colors: made RGB as it is read)
            else:
                luts = ij.get("LUTs") or []
                labels = [str(s) for s in ij.get("Labels") or ()]
                channels = []
                for c in range(n):
                    label, color = ome[c] if len(ome) == n else ("", None)
                    if not label and len(labels) == n > 1 and labels[c].strip():
                        label = labels[c].strip().splitlines()[0][:40]
                    if color is None and c < len(luts):
                        color = _ramp_color(luts[c])
                    if color is None and map_ is not None and n == 1:
                        color = _ramp_color(map_)
                    channels.append((label or (f"channel {c}" if n > 1 else "gray"),
                                     color or (COLORS[min(c, 3)] if n > 1 else (255, 255, 255))))
            px = round(px, 5) if PLAUSIBLE_UM[0] <= px <= PLAUSIBLE_UM[1] else 0.0
            return TiffInfo(int(size["X"]), int(size["Y"]), px, channels, rgb, os.path.getsize(path),
                            np.dtype(series.dtype).itemsize)
    except (tifffile.TiffFileError, IndexError, KeyError, TypeError) as e:
        raise ValueError(f"{name} can't be read as a TIFF ({e}).") from e


_known, _known_lock = {}, threading.Lock()


def stamp(path):
    """What tells whether a section's files are as they were: (path, size, time) of each."""
    out = []
    for f in channel_files(path):
        st = os.stat(f)
        out.append((os.path.abspath(f).lower(), st.st_size, st.st_mtime_ns))
    return tuple(out)


def describe(path):
    """A section's TiffInfo, from its files' headers (kept until they change)."""
    key = stamp(path)
    with _known_lock:
        if key in _known:
            return _known[key]
    files = channel_files(path)
    infos = [_describe_file(f) for f in files]
    info = infos[0]
    if len(files) > 1:
        name = os.path.basename(path)
        if any(len(i.channels) != 1 for i in infos):
            raise ValueError(f"{name} and the other channels' files beside it ({len(files)} in all) should have one gray picture each.")
        if len({(i.width, i.height) for i in infos}) > 1:
            raise ValueError(f"{name} and the other channels' files beside it differ in size: "
                             + ", ".join(f"{i.width} x {i.height}" for i in infos) + ".")
        channels = []
        for k, (f, i) in enumerate(zip(files, infos)):
            label, color = i.channels[0]
            tag = "C" + CHANNEL_FILE.match(os.path.basename(f)).group(2)
            channels.append((tag if label == "gray" else label, COLORS[min(k, 3)] if color == (255, 255, 255) else color))
        info = TiffInfo(info.width, info.height, info.pixel_um, channels, False, sum(i.size_bytes for i in infos),
                        max(i.sample_bytes for i in infos))
    with _known_lock:
        _known[key] = info
    return info


def may_be_brightfield(path):
    """Whether a section could be a brightfield scan: a color or a gray picture, not several fluorescence channels,
    nor one shown in a color (ImageJ)."""
    info = describe(path)
    return info.rgb or [c for _name, c in info.channels] == [(255, 255, 255)]


# ------------------------------------------------------------------ reading

def _native(a):
    """The array in this computer's byte order, changed in place: ImageJ writes the high byte first, which OpenCV doesn't take."""
    if a.dtype.isnative:
        return a
    if not a.flags.writeable:
        return a.astype(a.dtype.newbyteorder("="))
    return a.byteswap(inplace=True).view(a.dtype.newbyteorder("="))


def _read_file(path, min_px=None):
    """A file's picture, H x W x channels, uint8 or uint16: whole, or (min_px) its smallest reduced copy at least that long, if any."""
    with _tifffile().TiffFile(path) as tf:
        name = os.path.basename(path)
        full = _series(tf, name)
        axis, n = _layout(full, name)
        page, level = full.keyframe, full
        if min_px:
            for lv in full.levels[1:]:
                if lv.axes == full.axes and max(lv.shape[lv.axes.index("Y")], lv.shape[lv.axes.index("X")]) >= min_px:
                    level = lv
        a, axes = level.asarray(), level.axes
        keep = [x for x in ("Y", "X", axis) if x]
        a = a.transpose([axes.index(x) for x in axes if x not in keep] + [axes.index(x) for x in keep])      # (the rest are of one each)
        a = a.reshape(a.shape[a.ndim - len(keep):])
        if a.ndim == 2:
            a = a[:, :, None]
        if _is_rgb(full, axis, n):
            a = a[:, :, :3]                                        # (without its alpha)
        a = _native(a)
        map_ = page.colormap if int(page.photometric) == PALETTE else None
        if map_ is not None and n == 1 and _ramp_color(map_) is None:
            a = (np.asarray(map_) >> 8).astype(np.uint8).T[a[:, :, 0]]
        if int(page.photometric) == MINISWHITE:
            a = np.iinfo(a.dtype).max - a
        return a


def _plain_planes(path):
    """For a file whose channels lie one after another as they are (ImageJ's): (where they start, their number, (H, W), dtype), so that one
    can be read at a time; None for any other."""
    with _tifffile().TiffFile(path) as tf:
        name = os.path.basename(path)
        s = _series(tf, name)
        axis, n = _layout(s, name)
        planes = "".join(a for a, k in zip(s.axes, s.shape) if k > 1 or a in "YX")
        if s.dataoffset is None or len(s.levels) > 1 or int(s.keyframe.photometric) != MINISBLACK or planes != (axis or "") + "YX":
            return None
        size = dict(zip(s.axes, s.shape))
        return s.dataoffset, n, (size["Y"], size["X"]), np.dtype(s.dtype).newbyteorder(tf.byteorder)


def _together(parts):
    """The channels' files as one array (8- and 16-bit ones: the same brightness in 16)."""
    if len(parts) == 1:
        return parts[0]
    if len({p.dtype for p in parts}) > 1:
        parts = [p.astype(np.uint16) * 257 if p.dtype == np.uint8 else p for p in parts]
    return np.concatenate(parts, axis=2)


def read_image(path, n=1):
    """A section's picture whole, H x W x channels, uint8 or uint16 as in its files (read together if there is one per channel). n: with every
    n x n pixels averaged into one, where the channels allow it one at a time, so that the whole is never in memory."""
    describe(path)                                                 # (refuses files that don't go together)
    if n <= 1:
        return _together([_read_file(f) for f in channel_files(path)])
    import neuroinfo_stack as ns
    parts = []
    for f in channel_files(path):
        plain = _plain_planes(f)
        planes = [_read_file(f)] if plain is None else _each_plane(f, plain)
        parts += [ns.reduce_image(a, n) for a in planes]
    return _together(parts)


def _each_plane(path, plain):
    """The channels of a file that _plain_planes describes, each H x W, one read at a time."""
    offset, n, (h, w), dtype = plain
    with open(path, "rb") as fh:
        fh.seek(offset)
        for _c in range(n):
            a = np.fromfile(fh, dtype, h * w)
            if a.size < h * w:
                raise ValueError(f"{os.path.basename(path)} ends early (an incomplete copy?).")
            yield _native(a.reshape(h, w))
            del a


def _shrink(a, pw, ph):
    a = np.ascontiguousarray(a)
    return a if a.shape == (ph, pw) else cv2.resize(a, (pw, ph), interpolation=cv2.INTER_AREA)


def shrunk(path, max_px):
    """(picture at most max_px long, kx, ky: the file's pixels per pixel of it): from a reduced copy if the file has one."""
    info = describe(path)
    k = max(1.0, max(info.width, info.height) / max_px)
    pw, ph = max(1, round(info.width / k)), max(1, round(info.height / k))
    parts = []
    for f in channel_files(path):
        plain = _plain_planes(f)
        if plain is None:
            a = _read_file(f, max_px)
            parts.append(np.stack([_shrink(a[:, :, c], pw, ph) for c in range(a.shape[2])], -1))
            continue
        parts.append(np.stack([_shrink(a, pw, ph) for a in _each_plane(f, plain)], -1))
    return _together(parts), info.width / pw, info.height / ph


_making, _making_lock = {}, threading.Lock()


def reduced_file(path):
    """Where a section's reduced copy is kept."""
    import neuroinfo_stack as ns
    key = f"tiff1|{stamp(path)}|{ns.PREVIEW_MAX_PX}"
    return os.path.join(CACHE_DIR, hashlib.sha1(key.encode()).hexdigest() + ".npz")


def reduced(path):
    """The section at ns.PREVIEW_MAX_PX, as shrunk gives it, from the disk if it was made before: step 1 finds the outlines on it and the
    aligner shows it, so a file is read through once."""
    import neuroinfo_stack as ns
    file = reduced_file(path)
    with _making_lock:
        lock = _making.setdefault(file, threading.Lock())
    with lock:                                # (asked for twice at once: made once)
        try:
            with np.load(file) as d:
                return d["img"], float(d["kx"]), float(d["ky"])
        except Exception:
            pass                              # (not made yet, or damaged)
        img, kx, ky = shrunk(path, ns.PREVIEW_MAX_PX)
        try:
            os.makedirs(CACHE_DIR, exist_ok=True)
            tmp = file + ".partial.npz"
            np.savez(tmp, img=img, kx=kx, ky=ky)
            os.replace(tmp, file)
        except OSError:
            pass                              # (the cache is only a convenience)
        return img, kx, ky

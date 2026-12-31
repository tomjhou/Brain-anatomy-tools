"""ImageJ / Fiji files for the XLEF viewer: what a TIFF holds (describe), and the outlines in ImageJ's ROI files (read_rois).

A TIFF is only described here (its size, channels, colors, contrast, pixel size, and where each plane is in the file): nothing but its
header is read, plus a few rows when it doesn't say what contrast to show it with. The viewer then reads the pixels in place.

ROI files: one .roi, or a .zip of them as ImageJ's ROI Manager saves it. The format is ImageJ's own (ij.io.RoiDecoder): big-endian, a
64-byte header, the coordinates, then a second header with the name. Coordinates are given in the image's pixels, (0, 0) being the
top-left corner of its top-left pixel.

    python imagej_tiff.py file.tif | file.roi | file.zip       says what is in it
"""
import os
import re
import struct
import sys
import zipfile

import numpy as np
import tifffile

import safe_replace

TIFF_EXTENSIONS = (".tif", ".tiff")
ROI_EXTENSIONS = (".roi", ".zip")
DEFAULT_COLORS = ["Red", "Green", "Blue", "Gray", "Cyan", "Magenta", "Yellow"]        # ImageJ's own, for channels without a color map
NAMED_COLORS = {(255, 0, 0): "Red", (0, 255, 0): "Green", (0, 0, 255): "Blue", (255, 255, 255): "Gray", (0, 255, 255): "Cyan",
                (255, 0, 255): "Magenta", (255, 255, 0): "Yellow"}
UNIT_UM = {"µm": 1.0, "μm": 1.0, "um": 1.0, "micron": 1.0, "microns": 1.0, "micrometer": 1.0, "micrometers": 1.0, "nm": 1e-3,
           "nanometer": 1e-3, "mm": 1e3, "millimeter": 1e3, "cm": 1e4, "centimeter": 1e4, "inch": 25400.0, "inches": 25400.0, "in": 25400.0}
SMALL_PLANE = 64e6               # a compressed plane is decoded to find its contrast only up to this size (bytes)
ROI_YELLOW = "#ffff00"           # ImageJ's color for an outline that has none of its own


# ------------------------------------------------------------------------------------------------------------------------- TIFFs

def is_tiff(path):
    return path.lower().endswith(TIFF_EXTENSIONS)


def lut_name(table):
    """An ImageJ color map (3 x 256, 0-255) as one of the viewer's: a plain color by name, another as a gradient from black to its brightest
    color (a map of several colors, such as Fire, is only approximated so)."""
    table = np.asarray(table)
    if table.shape != (3, 256):
        return "Gray"
    last = tuple(int(v) for v in table[:, 255])
    if max(last) < 40:                  # (an inverted map: dark at the bright end)
        return "Gray"
    return NAMED_COLORS.get(last, "Gradient (%d,%d,%d)" % last)


def _pixel_um(page, unit):
    """The pixel size in um from the TIFF's resolution and ImageJ's unit; None if the image isn't calibrated (pixels; or a resolution
    in dots per inch, which says how to print it, not how large it is)."""
    unit = (unit or "").replace("\\u00B5", "µ").replace("\\u00b5", "µ").strip().lower()
    tag = page.tags.get("XResolution")
    if tag is None:
        return None
    num, den = tag.value if isinstance(tag.value, tuple) else (tag.value, 1)
    if not num or not den:
        return None
    per_unit = num / den                # (pixels per unit)
    if unit in UNIT_UM:
        um = UNIT_UM[unit] / per_unit
    elif not unit and getattr(page.tags.get("ResolutionUnit"), "value", 1) == 3:        # (centimetres, with no ImageJ unit: microscopes)
        um = 1e4 / per_unit
    else:
        return None
    return um if 1e-4 < um < 100 else None


def _range_of(path, dtype, where, shape, page):
    """(black, white) for a plane that doesn't say: nearly its darkest and brightest pixels, from 48 rows spread over it."""
    top = 255 if dtype.itemsize == 1 else 65535
    h, w = shape
    if where is not None:
        rows = []
        with open(path, "rb") as fh:
            for r in np.unique(np.linspace(0, h - 1, 48).astype(int)):
                fh.seek(where + int(r) * w * dtype.itemsize)
                rows.append(np.frombuffer(fh.read(w * dtype.itemsize), dtype))
        a = np.concatenate(rows)
    elif h * w * dtype.itemsize <= SMALL_PLANE:
        a = page.asarray().ravel()[::7]
    else:
        return 0, top
    lo, hi = (int(v) for v in np.percentile(a, (0.1, 99.9)))
    return lo, min(top, max(hi, lo + 1))


def describe(path):
    """What a TIFF holds: {"width", "height", "nz", "pixel_um", "z_um", "dtype", "channels": [{"name", "named", "lut", "max", "black",
    "white"}], "planes": {(z, c): (kind, value)}, "rois": [...] (the overlay saved in it, see parse_roi), "note"}.
    planes: ("at", offset) when the plane's rows are one after another in the file from there; ("page", number) when they are not
    (compressed, tiled, ...: that page is read whole); ("sample", (number or None, sample)) for a color of an RGB image.
    ValueError, saying why, for a TIFF the viewer can't show."""
    with tifffile.TiffFile(path) as tf:
        series = tf.series[0]
        page = tf.pages[0]
        ij = tf.imagej_metadata or {}
        axes, shape = series.axes, series.shape
        dtype = np.dtype(page.dtype).newbyteorder(tf.byteorder)
        if dtype.kind != "u" or dtype.itemsize > 2:
            raise ValueError(f"its pixels are {np.dtype(page.dtype).name}: only 8-bit and 16-bit images can be shown here "
                             "(in ImageJ: Image > Type > 16-bit, then save a copy)")
        if page.photometric == 3:
            raise ValueError("it is an 8-bit color (indexed) image (in ImageJ: Image > Type > RGB Color, then save a copy)")
        if "Y" not in axes or "X" not in axes:
            raise ValueError("it doesn't hold a picture")
        size = dict(zip(axes, shape))
        height, width = size["Y"], size["X"]
        interleaved = axes.endswith("YXS")               # (RGB: each pixel's colors together)
        lead = axes[:axes.index("Y")]                    # what the planes are: e.g. "ZC", the last changing fastest
        lead_shape = shape[:len(lead)]
        note = None
        channel_axis = next((a for a in "CS" if a in lead), None)
        others = [a for a in lead if a != channel_axis and size[a] > 1]
        z_axis = "Z" if "Z" in others else others[0] if others else None         # (a time series: its frames are the "layers")
        if len(others) > 1:
            left = ", ".join({"T": "time points", "Z": "layers"}.get(a, a) for a in others if a != z_axis)
            note = f"Only the first of its {left} is shown."
        elif z_axis == "T":
            note = "Its time points are shown as layers (the Z plane slider)."
        nz = size[z_axis] if z_axis else 1
        samples = size["S"] if interleaved else 0
        if samples > 4:
            raise ValueError(f"each of its pixels has {samples} values")
        nc = min(samples, 3) if interleaved else size[channel_axis] if channel_axis else 1
        if interleaved and channel_axis:
            raise ValueError("it has several channels of RGB pictures")

        def number(z, c):
            """Plane (z, c)'s place in the file."""
            k = 0
            for a, n in zip(lead, lead_shape):
                k = k * n + (z if a == z_axis else c if a == channel_axis else 0)
            return k
        # ImageJ writes the planes one after another, uncompressed. A file over 4 GB lists only the first in the TIFF's directory: the
        # others are found by counting on from it.
        plane_bytes = height * width * dtype.itemsize
        start = series.dataoffset if not interleaved else None
        planes = {}
        for z in range(nz):
            for c in range(nc):
                k = number(z, c)
                if interleaved:
                    planes[(z, c)] = ("sample", (None if len(tf.pages) == 1 else k, c))
                elif start is not None:
                    planes[(z, c)] = ("at", start + k * plane_bytes)
                elif k < len(tf.pages) and tf.pages[k].shape[:2] == (height, width):
                    p = tf.pages[k]
                    planes[(z, c)] = ("at", p.dataoffsets[0]) if p.is_contiguous else ("page", k)
                else:
                    raise ValueError("its planes are laid out in a way this viewer doesn't read")
        if any(kind == "at" for kind, _ in planes.values()):
            end = max(v for kind, v in planes.values() if kind == "at") + plane_bytes
            if end > os.path.getsize(path):
                raise ValueError("it ends early (an incomplete copy?)")

        top = 255 if dtype.itemsize == 1 else 65535
        ranges = [float(v) for v in ij.get("Ranges") or ()]
        luts = ij.get("LUTs") or []
        labels = [str(s) for s in ij.get("Labels") or ()]
        channels = []
        for c in range(nc):
            if interleaved:
                channels.append({"name": DEFAULT_COLORS[c] if nc > 1 else "Channel 1", "named": False,
                                 "lut": DEFAULT_COLORS[c] if nc > 1 else "Gray", "max": top, "black": 0, "white": top})
                continue
            lut = lut_name(luts[c]) if c < len(luts) else "Gray" if nc == 1 else DEFAULT_COLORS[c % len(DEFAULT_COLORS)]
            if len(ranges) >= 2 * c + 2 and ranges[2 * c + 1] > ranges[2 * c]:
                black, white = ranges[2 * c], ranges[2 * c + 1]
            elif nc == 1 and isinstance(ij.get("max"), (int, float)) and ij["max"] > ij.get("min", 0):
                black, white = ij.get("min", 0), ij["max"]
            elif dtype.itemsize == 1:
                black, white = 0, 255
            else:
                kind, value = planes[(nz // 2, c)]
                black, white = _range_of(path, dtype, value if kind == "at" else None, (height, width),
                                         tf.pages[value] if kind == "page" else None)
            black = int(min(max(round(black), 0), top - 1))
            white = int(min(max(round(white), black + 1), top))
            label = labels[c].splitlines()[0].strip() if nz == 1 and len(labels) == nc > 1 and labels[c].strip() else ""
            channels.append({"name": label[:40] or f"Channel {c + 1}" + (f" ({lut})" if nc > 1 and "(" not in lut else ""),
                             "named": bool(label), "lut": lut, "max": top, "black": black, "white": white})
        rois = []
        overlays = ij.get("Overlays") or []
        for data in overlays if isinstance(overlays, (list, tuple)) else [overlays]:
            try:
                rois += parse_roi(data, "")[0]
            except (ValueError, struct.error):
                continue
        unit = ij.get("unit")
        um = _pixel_um(page, unit if isinstance(unit, str) else None)
        z_um = None
        if um and z_axis == "Z" and isinstance(ij.get("spacing"), (int, float)):
            z_um = abs(ij["spacing"]) * UNIT_UM.get((unit or "").replace("\\u00B5", "µ").strip().lower(), 1.0) or None
        return {"width": width, "height": height, "nz": nz, "pixel_um": um, "z_um": z_um, "dtype": dtype, "channels": channels,
                "planes": planes, "rois": rois, "note": note}


# -------------------------------------------------------------------------------------------------------------------------- ROIs

POLYGON, RECT, OVAL, LINE, FREELINE, POLYLINE, NO_ROI, FREEHAND, TRACED, ANGLE, POINT = range(11)
_TEXT, _ARROW, _IMAGE = 1, 2, 4                                 # subtypes
_SUB_PIXEL = 128                                                # an option: the coordinates are also there as floats


def _color(argb):
    return "#%06x" % (argb & 0xFFFFFF) if argb >> 24 & 0xFF else None


def parse_roi(data, name=""):
    """One ImageJ ROI: (shapes, why not). shapes: [{"kind": "rectangle" | "ellipse" | "polygon" | "polyline" | "line" | "arrow" | "text",
    "points": [(x, y)] in the image's pixels (a rectangle's or ellipse's: its top-left and bottom-right corners; a text's: its top-left
    corner), "name", "color", "text"}]: one, or several for a composite ROI (each of its outlines). why not: None, or what it is when the
    viewer has nothing to show it as. ValueError if it isn't an ROI."""
    if len(data) < 64 or data[:4] != b"Iout":
        raise ValueError("not an ImageJ ROI")
    short = lambda at: struct.unpack_from(">h", data, at)[0]
    ushort = lambda at: struct.unpack_from(">H", data, at)[0]
    integer = lambda at: struct.unpack_from(">i", data, at)[0]
    number = lambda at: struct.unpack_from(">f", data, at)[0]

    def place(at):                                              # (as ImageJ: one past 32767 wraps round; a little below 0 is real)
        v = short(at)
        return ushort(at) if v < -5000 else v
    version, kind, subtype, options = short(4), data[6], short(48), short(50)
    top, left, bottom, right = place(8), place(10), place(12), place(14)
    n = ushort(16) or (integer(18) if kind in (POLYGON, FREEHAND, TRACED, POLYLINE, FREELINE, ANGLE, POINT) else 0)
    sub_pixel = bool(options & _SUB_PIXEL) and version >= 222
    header2 = integer(60)
    if 0 < header2 <= len(data) - 24:
        at, length = integer(header2 + 16), integer(header2 + 20)
        if at > 0 and length > 0 and at + 2 * length <= len(data):
            name = data[at:at + 2 * length].decode("utf-16-be", "replace")
    color = (_color(integer(40)) or _color(integer(44)) if version >= 218 else None) or ROI_YELLOW
    made = lambda what, points, **more: {"kind": what, "points": [(float(x), float(y)) for x, y in points], "name": name,
                                         "color": color, "text": "", **more}
    parts = integer(36)
    if parts > 0:                                               # a composite (several outlines, or one with holes): a path
        return [made("polygon", p) for p in _path_outlines(data, parts) if len(p) >= 3], None
    if kind in (RECT, OVAL):
        box = [(left, top), (right, bottom)]
        if sub_pixel and version >= 223:
            x, y, w, h = (number(at) for at in (18, 22, 26, 30))
            box = [(x, y), (x + w, y + h)]
        if subtype == _TEXT:
            font_length, length = integer(64 + 8), integer(64 + 12)
            at = 64 + 16 + 2 * font_length
            if length < 0 or font_length < 0 or at + 2 * length > len(data):
                return [], "a text that can't be read"
            return [made("text", box[:1], text=data[at:at + 2 * length].decode("utf-16-be", "replace").rstrip("\n"),
                         size=max(1, integer(64)))], None
        if subtype == _IMAGE:
            return [], "an image"
        return [made("rectangle" if kind == RECT else "ellipse", box)], None
    if kind == LINE:
        return [made("arrow" if subtype == _ARROW else "line", [(number(18), number(22)), (number(26), number(30))])], None
    if kind == POINT:
        return [], "points"
    if kind not in (POLYGON, FREEHAND, TRACED, POLYLINE, FREELINE, ANGLE) or n < 2:
        return [], "an empty outline"
    if sub_pixel and 64 + 12 * n <= len(data):
        xs = struct.unpack_from(f">{n}f", data, 64 + 4 * n)
        ys = struct.unpack_from(f">{n}f", data, 64 + 8 * n)
    elif 64 + 4 * n <= len(data):                               # (from the box's corner, never negative)
        xs = [left + max(0, v) for v in struct.unpack_from(f">{n}h", data, 64)]
        ys = [top + max(0, v) for v in struct.unpack_from(f">{n}h", data, 64 + 2 * n)]
    else:
        raise ValueError("the ROI is cut short")
    closed = kind in (POLYGON, FREEHAND, TRACED) and n > 2
    return [made("polygon" if closed else "polyline", zip(xs, ys))], None


def _path_outlines(data, count):
    """The outlines of a composite ROI's path: `count` floats, each step's kind (0 move, 1 line, 2 and 3 curves, 4 close) then its points."""
    if 64 + 4 * count > len(data):
        raise ValueError("the ROI is cut short")
    v = struct.unpack_from(f">{count}f", data, 64)
    out, at = [], 0
    while at < count:
        step = int(v[at])
        points = {0: 1, 1: 1, 2: 2, 3: 3, 4: 0}.get(step)
        if points is None or at + 1 + 2 * points > count:
            raise ValueError("the ROI's path can't be read")
        p = [(v[at + 1 + 2 * k], v[at + 2 + 2 * k]) for k in range(points)]
        at += 1 + 2 * points
        if step == 0:
            out.append(p)
        elif step == 1 and out:
            out[-1] += p
        elif step in (2, 3) and out:
            ends = [out[-1][-1]] + p
            for t in np.linspace(0, 1, 9)[1:]:                  # (a Bezier curve, as 8 straight pieces)
                q = ends
                while len(q) > 1:
                    q = [((1 - t) * a[0] + t * b[0], (1 - t) * a[1] + t * b[1]) for a, b in zip(q, q[1:])]
                out[-1].append(q[0])
    return out


def read_rois(path):
    """The shapes in an ImageJ ROI file (a .roi, or a .zip of them): (shapes, skipped). shapes: see parse_roi, in the file's order;
    skipped: [(name, why)] for what can't be shown. ValueError if the file holds no ROIs."""
    if path.lower().endswith(".zip"):
        try:
            with zipfile.ZipFile(path) as z:
                found = [(i.filename, z.read(i)) for i in z.infolist() if i.filename.lower().endswith(".roi") and i.file_size < 64e6]
        except zipfile.BadZipFile:
            raise ValueError("it is not a .zip file that can be read")
        if not found:
            raise ValueError("there are no ImageJ ROIs in it")
    else:
        with open(path, "rb") as fh:
            found = [(os.path.basename(path), fh.read())]
    shapes, skipped = [], []
    for filename, data in found:
        name = re.sub(r"\.roi$", "", filename.replace("\\", "/").rsplit("/", 1)[-1], flags=re.I)
        try:
            got, why = parse_roi(data, name)
        except (ValueError, struct.error) as e:
            if len(found) == 1:
                raise ValueError(str(e))
            got, why = [], str(e)
        shapes += got
        if why:
            skipped.append((name, why))
    return shapes, skipped


def encode_roi(shape, name):
    """One shape (see parse_roi) as the bytes of an ImageJ .roi file called `name`, as ImageJ writes it (ij.io.RoiEncoder). Corners at
    whole pixels are written as ImageJ does its own hand-drawn outlines; others with ImageJ's sub-pixel coordinates too."""
    kind, pts = shape["kind"], shape["points"]
    whole = all(abs(v - round(v)) < 0.005 for p in pts for v in p)
    if whole:
        pts = [(round(x), round(y)) for x, y in pts]
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    left, top, right, bottom = int(np.floor(min(xs))), int(np.floor(min(ys))), int(np.ceil(max(xs))), int(np.ceil(max(ys)))
    head = bytearray(64)
    head[:4] = b"Iout"
    code = {"rectangle": RECT, "text": RECT, "ellipse": OVAL, "line": LINE, "arrow": LINE, "polyline": POLYLINE, "polygon": POLYGON}[kind]
    struct.pack_into(">hB", head, 4, 228, code)
    options, body = 0, b""
    if kind == "text":
        size = max(1, int(round(shape.get("size", 12))))
        text, font = shape["text"], "SansSerif"
        lines = text.split("\n")
        right, bottom = left + max(1, int(max(map(len, lines)) * size * 0.6)), top + int(size * 1.3 * len(lines)) + 1
        body = struct.pack(">4i", size, 0, len(font), _units(text)) + font.encode("utf-16-be") + text.encode("utf-16-be") + struct.pack(">f", 0)
        struct.pack_into(">h", head, 48, _TEXT)
    elif kind in ("line", "arrow"):
        struct.pack_into(">4f", head, 18, *pts[0], *pts[1])
        options |= 0 if whole else _SUB_PIXEL
        if kind == "arrow":
            struct.pack_into(">h", head, 48, _ARROW)
            head[52], head[53] = 0, 10                      # (a filled head, of ImageJ's usual size)
    elif kind in ("rectangle", "ellipse"):
        if not whole:
            options |= _SUB_PIXEL
            struct.pack_into(">4f", head, 18, min(xs), min(ys), max(xs) - min(xs), max(ys) - min(ys))
    else:
        n = len(pts)
        if n > 65535:
            raise ValueError("an outline with more than 65535 corners")
        struct.pack_into(">H", head, 16, n)
        body = struct.pack(f">{2 * n}h", *(int(x) - left for x in xs), *(int(y) - top for y in ys))
        if not whole:
            options |= _SUB_PIXEL
            body += struct.pack(f">{2 * n}f", *xs, *ys)
    for at, v in zip((8, 10, 12, 14), (top, left, bottom, right)):
        struct.pack_into(">H", head, at, v & 0xFFFF)
    if kind != "text":
        struct.pack_into(">h", head, 34, 0)                 # (line width: ImageJ's default, always thin on screen)
    struct.pack_into(">I", head, 40, 0xFF000000 | int(shape["color"].lstrip("#"), 16))
    struct.pack_into(">h", head, 50, options)
    second = 64 + len(body)
    struct.pack_into(">i", head, 60, second)
    tail = bytearray(64)
    struct.pack_into(">2i", tail, 16, second + 64, _units(name))
    return bytes(head) + body + bytes(tail) + name.encode("utf-16-be")


def _units(text):
    """The length of a text as Java counts it."""
    return len(text.encode("utf-16-be")) // 2


def write_rois(path, shapes):
    """Write the shapes (see parse_roi) into `path`, a .zip that ImageJ opens in its ROI Manager. One without a name gets one from its
    place, as ImageJ names them ("0412-0380": y, then x); one whose name is taken, a number after it. Read back and compared first, then moved
    into place, so that a file being replaced is never left half written."""
    taken, made = set(), []
    for sh in shapes:
        xs, ys = [p[0] for p in sh["points"]], [p[1] for p in sh["points"]]
        name = re.sub(r'[\\/:*?"<>|\r\n]+', "_", sh["name"].strip()) or (
            f"{max(0, round((min(ys) + max(ys)) / 2)):04d}-{max(0, round((min(xs) + max(xs)) / 2)):04d}")
        base, k = name, 1
        while name.lower() in taken:
            name, k = f"{base}-{k}", k + 1
        taken.add(name.lower())
        made.append((name, sh, encode_roi(sh, name)))
    for name, sh, data in made:
        got, why = parse_roi(data, name)
        if why or len(got) != 1 or got[0]["kind"] != sh["kind"] or got[0]["name"] != name or got[0]["text"] != sh["text"] or any(
                abs(a - b) > 0.01 for p, q in zip(got[0]["points"], sh["points"]) for a, b in zip(p, q)):
            raise ValueError(f"{name} did not read back as written")
    tmp = path + ".tmp"
    try:
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
            for name, _, data in made:
                z.writestr(name + ".roi", data)
        safe_replace.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    return [name for name, _, _ in made]


def rois_beside(path):
    """The ROI files in an image's folder (names only: none is opened): every .roi, and the .zip files."""
    folder = os.path.dirname(path)
    try:
        return sorted(os.path.join(folder, f) for f in os.listdir(folder) if f.lower().endswith(ROI_EXTENSIONS))
    except OSError:
        return []


if __name__ == "__main__":
    for arg in sys.argv[1:]:
        if is_tiff(arg):
            for key, value in describe(arg).items():
                print(f"{key}: {value}")
        else:
            got, left_out = read_rois(arg)
            for s in got:
                print(s)
            print("not shown:", left_out)

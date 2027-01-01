"""Leica LAS X projects (.xlef) as the Section Assembler sees them. No user interface here (leica_picker.py asks which images).

The reading itself is the Leica viewer's (src/xlef_viewer.py: its project tree, its images' metadata, LAS X's pyramid of reduced
copies, the planes in all four of LAS X's layouts); this module is the one place the assembler goes through, so that the viewer's
reading can be moved here later without changing the assembler. Importing xlef_viewer opens no window.

A Leica image is a slide of the assembler's project, known by the path of its own .xlif file (each image of a project has one, in a
"metadata" folder beside its pixel files, e.g. <project>/sequence01/sox106b/metadata/section 1.xlif). The images used are stitched
(one picture each) and have one z plane; tiled mosaics and z-stacks are not taken (see why_not).

    is_leica(path)             an image's .xlif (a slide of a Leica project)
    load_project(xlef)         the project's tree (xlef_viewer's FolderEntry / ImageEntry)
    image(xlif)                one image's ImageEntry (read once, then remembered)
    project_root(xlif)         the folder of the .xlef the image belongs to (the assembler project's folder)
    brain_name(xlif)           the folder the image is in (one brain per folder, as LAS X projects are kept)
    why_not(entry)             "" if the assembler can take the image, else why not
    channel_colors(entry)      each channel's display colour (its LUT)
    is_brightfield(entry)      a brightfield RGB scan (dark tissue on a light background)
    overview_channels(entry, max_px)   each channel at most max_px on its longest side (float32, the image's own values) and the
                               shrink factor k (image pixel = k * overview pixel), from the smallest fitting pyramid level
"""
import os
import sys
import threading

import numpy as np

_here = os.path.dirname(os.path.abspath(__file__))
_src = os.path.dirname(_here)
if _src not in sys.path:                 # (xlef_viewer lives in src/, beside this folder)
    sys.path.append(_src)

LEICA_SUFFIX = ".xlif"
PROJECT_SUFFIXES = (".xlef",)
LEVEL_SLACK = 0.75        # a pyramid level down to this fraction of the size asked for is taken (level_channels): the next
                          # one up is 4x the download (SVGF-59f: level 2 is 2000 px, Step 2 asks 2400, level 1 is 30 MB a section)

_lock = threading.Lock()
DAMAGED = {}                             # normcase(.xlif path) -> the image's name: part of its pyramid is damaged (a good level was used instead)
_entries = {}                            # normcase(.xlif path) -> ImageEntry


def _xv():
    import xlef_viewer                   # (imported when first needed: it is a large module)
    return xlef_viewer


def is_leica(path):
    return str(path).lower().endswith(LEICA_SUFFIX)


def is_leica_project(path):
    return str(path).lower().endswith(PROJECT_SUFFIXES)


def load_project(xlef):
    """The project's tree: a FolderEntry whose children are FolderEntry (folders: sequences, brains) and ImageEntry (images).
    Only the small .xlef/.xlcf/.xlif files are read, not the pixels."""
    root = _xv().load_experiment(xlef)
    with _lock:                         # (the images are remembered: the assembler asks for them by their .xlif)
        def walk(node):
            for c in getattr(node, "children", ()):
                if isinstance(c, _xv().ImageEntry):
                    _entries[os.path.normcase(os.path.abspath(c.path))] = c
                else:
                    walk(c)
        walk(root)
    return root


def image(xlif):
    """The ImageEntry of an image's .xlif (read once, then remembered)."""
    key = os.path.normcase(os.path.abspath(xlif))
    with _lock:
        e = _entries.get(key)
    if e is None:
        e = _xv().load_entry(xlif)
        if not isinstance(e, _xv().ImageEntry):
            raise ValueError(f"{os.path.basename(xlif)} is not a Leica image")
        with _lock:
            _entries[key] = e
    return e


def file_bytes(entry):
    """How much room an image's full-resolution files take, in bytes (asked of the drive: nothing is read or downloaded); those that are
    missing count as 0. (An image in a .lif: its part of that file, which load_entry knows.)"""
    if entry.full_bytes is None:
        entry.full_bytes = sum(map(_xv()._size_or_0, entry.all_files()))
    return entry.full_bytes


def is_image(node):
    return isinstance(node, _xv().ImageEntry)


def project_root(xlif):
    """The folder of the .xlef this image belongs to: the nearest folder above it that holds an .xlef (else the image's folder above
    its "metadata" folder)."""
    d = os.path.dirname(os.path.abspath(xlif))
    for _ in range(8):
        try:
            if any(f.lower().endswith(PROJECT_SUFFIXES) for f in os.listdir(d)):
                return d
        except OSError:
            pass
        up = os.path.dirname(d)
        if up == d:
            break
        d = up
    d = os.path.dirname(os.path.abspath(xlif))
    return os.path.dirname(d) if os.path.basename(d).lower() == "metadata" else d


def brain_name(xlif):
    """The folder the image is in, in the project (its .xlif is in that folder's "metadata"): one brain per folder."""
    d = os.path.dirname(os.path.abspath(xlif))
    if os.path.basename(d).lower() == "metadata":
        d = os.path.dirname(d)
    return os.path.basename(d)


def xlef_name(xlif):
    """The name (no suffix) of the .xlef the image belongs to; "" if none is found. With several .xlef in that folder: the one whose
    name is a folder on the image's path, else the first by name."""
    root = project_root(xlif)
    try:
        stems = sorted(os.path.splitext(f)[0] for f in os.listdir(root) if f.lower().endswith(PROJECT_SUFFIXES))
    except OSError:
        return ""
    if len(stems) > 1:
        parts = {p.lower() for p in os.path.relpath(os.path.abspath(xlif), root).split(os.sep)}
        stems = [s for s in stems if s.lower() in parts] or stems
    return stems[0] if stems else ""


def stack_name(xlif):
    """The name a brain's project (and its JPX) is given: "<.xlef name>_<brain folder>" ("<brain folder>" alone if they are the
    same or there is no .xlef)."""
    brain, xlef = brain_name(xlif), xlef_name(xlif)
    return brain if not xlef or xlef.lower() == brain.lower() else f"{xlef}_{brain}"


def display_name(xlif):
    """How the assembler names a Leica image: "<brain folder> / <image name>"."""
    return f"{brain_name(xlif)} / {os.path.splitext(os.path.basename(xlif))[0]}"


def why_not(entry):
    """"" if the assembler can take this image, else a short reason (shown in the picker, greyed out)."""
    if entry.problem:
        text = str(entry.problem)
        if "tile" in text.lower() or "mosaic" in text.lower() or "dimension" in text.lower():
            return "not stitched (tiles)"
        return text.split("\n")[0][:80]
    if not entry.files or not entry.width:
        return "no pixels"
    if entry.nz > 1:
        return "z-stack (not supported yet)"
    return ""


_LUT_COLORS = {"red": (255, 0, 0), "green": (0, 255, 0), "blue": (0, 0, 255), "yellow": (255, 255, 0), "cyan": (0, 255, 255),
               "magenta": (255, 0, 255), "gray": (255, 255, 255), "grey": (255, 255, 255), "white": (255, 255, 255)}


def channel_colors(entry):
    return [_LUT_COLORS.get(str(c.lut or "").strip().lower(), (255, 255, 255)) for c in entry.channels]


def is_brightfield(entry):
    """A brightfield colour scan: three channels Red, Green, Blue in one RGB file (LAS X's colour camera), e.g. thionin."""
    luts = [str(c.lut or "").lower() for c in entry.channels]
    return luts == ["red", "green", "blue"] and len(set(entry.files.values())) == 1


def good_level(entry, size):
    """xlef_viewer's pyramid_level, but not a damaged one: the level is held against the next two smaller ones (a few rows of each: see
    pyramid_check), if they need no download."""
    xv = _xv()
    level = xv.pyramid_level(entry, size)
    while level is not None:
        try:
            import pyramid_check
            levels = [lv for _, lv in xv.pyramid_levels(entry)]
            k = next(k for k, lv in enumerate(levels) if lv.xlif_path == level.xlif_path)
            near = levels[k:k + 3]
            if len(near) < 2 or any(xv.is_online_only(f) for lv in near for f in lv.files.values() if f):
                return level
            bad = pyramid_check.quick_look(entry, near)
        except Exception:
            return level
        if not bad:
            return level
        xv.DAMAGED_LEVELS.update(os.path.normcase(f) for f in bad)
        DAMAGED[os.path.normcase(os.path.abspath(entry.xlif_path))] = entry.name
        print(f"{entry.name}: damaged pyramid files, not used: {', '.join(sorted(os.path.basename(f) for f in bad))}", flush=True)
        again = xv.pyramid_level(entry, size)
        if again is None or again is level:
            return again
        level = again
    return None


def saved_levels(xlif):
    """Each channel's (black, white, largest value, light) as the image's .xlif has them now (the XLEF viewer's sliders as saved; light: see
    xlef_viewer.channel_light, None if not known). Read anew each time, unlike image(): the viewer may have saved others since."""
    e = _xv().load_entry(xlif)
    if not isinstance(e, _xv().ImageEntry):
        raise ValueError(f"{os.path.basename(xlif)} is not a Leica image")
    return [(float(c.black), float(c.white), float(c.max_value), c.light) for c in e.channels]


def damage_note(paths):
    """What to tell of those of these images (.xlif paths) that have a damaged pyramid ("" if none)."""
    names = [DAMAGED[k] for k in dict.fromkeys(os.path.normcase(os.path.abspath(p)) for p in paths) if k in DAMAGED]
    if not names:
        return ""
    some = ", ".join(names[:4]) + (f" and {len(names) - 4} more" if len(names) > 4 else "")
    return f"Damaged pyramid: {some} (a good copy is used instead). To repair: Check pyramids, in the XLEF viewer's File menu."


def level_channels(entry, size):
    """Each channel of the smallest pyramid level at least LEVEL_SLACK x `size` on its longest side (the image itself if there is
    no pyramid), whole, in the image's own values (LAS X's levels are 8-bit with a gamma: turned back). So it may be a little
    smaller than `size`: callers shrink to fit and never enlarge."""
    xv = _xv()
    level = good_level(entry, max(1, int(size * LEVEL_SLACK)))
    source = level if level is not None else entry
    chans = []
    for c in range(len(entry.channels)):
        a = xv.read_plane_whole(source, 0, c)
        if level is not None:
            a = xv.pyramid_to_original(np.asarray(a), entry.channels[c].max_value, entry)
        chans.append(np.asarray(a))
    return chans


def overview_channels(entry, max_px):
    """(H x W x C float32 array in the image's own values, k): the image at most max_px on its longest side, from the smallest pyramid
    level that is at least that big (a few hundred KB), else from every k-th row and column of the image itself."""
    chans = level_channels(entry, max_px)
    step = max(1, int(np.ceil(max(chans[0].shape) / max_px)))
    chans = [np.asarray(a[::step, ::step], np.float32) for a in chans]
    h = min(a.shape[0] for a in chans)
    w = min(a.shape[1] for a in chans)
    stack = np.stack([a[:h, :w] for a in chans], axis=2)
    k = entry.width / float(w)           # (image pixels per overview pixel)
    return stack, k


def native_dtype(entry):
    """The image's own sample type: 8-bit or 16-bit (LAS X's 12-bit scans are kept in 16)."""
    return np.uint8 if max(c.max_value for c in entry.channels) <= 255 else np.uint16


def preview(xlif, max_px):
    """The aligner's preview of a Leica image (as jpx_aligner.load_preview gives a .jp2's): (H x W x C array in the image's own
    sample type and values, kx, ky = image pixels per preview pixel), at most max_px on its longest side. Made from LAS X's
    pyramid level that is at least that big (a reduced copy: a few MB at most), not from the image itself."""
    import cv2
    e = image(xlif)
    chans = level_channels(e, max(max_px, 1))                 # (the smallest level at least as big, then shrunk smoothly)
    h = min(a.shape[0] for a in chans)
    w = min(a.shape[1] for a in chans)
    s = min(1.0, max_px / float(max(h, w)))
    pw, ph = max(1, round(w * s)), max(1, round(h * s))
    small = np.stack([cv2.resize(np.asarray(a[:h, :w], np.float32), (pw, ph), interpolation=cv2.INTER_AREA) for a in chans], -1)
    dt = native_dtype(e)
    img = np.clip(np.rint(small), 0, np.iinfo(dt).max).astype(dt)
    return img, e.width / pw, e.height / ph


def read_image(xlif, channels=()):
    """A Leica image whole, at full resolution: H x W x C in its own sample type (the export renders sections from it). channels: only those
    (their numbers); (): all."""
    e = image(xlif)
    xv = _xv()
    dt = native_dtype(e)
    if channels and max(channels) >= len(e.channels):
        raise ValueError(f"{display_name(xlif)} has {len(e.channels)} channel(s) now; the stack needs channel {max(channels) + 1}.")
    planes = [np.asarray(xv.read_plane_whole(e, 0, c)) for c in (channels or range(len(e.channels)))]
    h = min(p.shape[0] for p in planes)
    w = min(p.shape[1] for p in planes)
    out = np.empty((h, w, len(planes)), dt)
    for c, p in enumerate(planes):        # (one plane at a time: a memory map is read straight into the result)
        out[..., c] = p[:h, :w]
    return out

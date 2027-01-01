#!/usr/bin/env python3
"""
atlas_view3d.py

Step 6: the sections placed in the atlas, in 3D, around a see-through brain. The page (the atlas_page folder: index.html,
page.css, ES modules in js/; Three.js) is served from this process on 127.0.0.1 and opened in the browser; everything it
shows comes from here:

  GET  /                  the page (atlas_page/index.html, its title filled in)
  GET  /page/<path>       the page's other files (atlas_page/<path>)
  GET  /scene.json        the brain shell's size and every section (its texture's url and its 4x4 matrix)
  GET  /shell.bin         the brain shell: float32 vertices (x, y, z), then uint32 triangles
  GET  /tex/<id>.png      a section's picture (RGBA: outside its outline is transparent)
  GET  /cut/<id>.png      the atlas cut along the section's plane, as it is now: region borders (atlas_slice), over the
                          same square as its picture; ?level=division|structure|substructure&fill=0|1
  GET  /region?id=&s=&t=  the atlas position and region names at texture point (s, t) of a section
  GET  /labels.json, /labels.bin   the annotation volume for the page to draw cuts itself (atlas_slice.gpu_payload)
  GET  /events            server-sent events: {"kind": "matrices", ...} when sections move, {"kind": "select", ...},
                          {"kind": "atlas", "error": ...} when another atlas was chosen in Settings (atlas_changed)
  POST /select            the page's click on a section ({"id": ...}), passed to on_select
  POST /edit              an edit of the atlas registration ({"op": ..., "id": ...}; atlas_edit), answered with the new state
  POST /level/estimate, /level/cancel, GET /level   Level the sections (section_symmetry), in the background; events
                          {"kind": "level", ...}; applied by POST /edit {"op": "level"}
  (routes)                more requests that other modules add to view.routes (cell detection: detect_session)

Live editing: a section's picture is drawn once, in its own (source) pixels; where it is in the atlas is only its matrix:

    texture (s, t) in 0..1  ->  source pixel  ->  source um  --(the aligner's R, t incl. edits)-->  stack um (x, y)
                            ->  (x, y, z of its section)  --(NeuroInfo's atlas transform, atlas_alignment)-->  atlas um

so an edit (in the aligner now, here later) sends a few numbers, not a picture. Atlas um: x left-right, y dorsal-ventral
(down), z anterior-posterior, the CCF's (checked on G3: NeuroInfo's atlas positions fall in the CCF annotation as they are).

The brain shell: the outer surface of the 25 um CCF annotation (every labelled voxel), at 100 um, smoothed; built once
from the atlas chosen in the start window's Settings (see atlas_choice) and cached.
"""
import gzip
import hashlib
import html
import io
import json
import math
import os
import queue
import re
import struct
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import numpy as np

CACHE_DIR = Path(os.environ.get("LOCALAPPDATA", os.path.expanduser("~"))) / "JhouLab" / "jpx_aligner_cache"
SHELL_STEP = 4                 # brain shell at 4 x 25 = 100 um (~130k triangles; it is only an outline)
SHELL_SMOOTH_ITERATIONS = 12   # Taubin (shrink-free) smoothing passes of the voxel-face surface
TEXTURE_MAX_PX = 512           # longest side of a section's picture in 3D
NO_OUTLINE_THRESHOLD = 0.04    # a section without an outline shows where its picture is brighter than this (0..1)
CCF_VOXEL_UM = 25.0
PAGE_DIR = Path(__file__).resolve().parent / "atlas_page"   # (packaged: beside the modules too; assembler.spec copies it)
PAGE_TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8",
              ".json": "application/json", ".png": "image/png", ".svg": "image/svg+xml"}


def _read_page_dir():
    """{relative posix path: (bytes, content type)} of every page file, as they are now."""
    out = {}
    try:
        for p in PAGE_DIR.rglob("*"):
            kind = PAGE_TYPES.get(p.suffix.lower())
            if kind is not None and p.is_file():
                out[p.relative_to(PAGE_DIR).as_posix()] = (p.read_bytes(), kind)
    except OSError:
        pass
    return out


# The page as it was when this module was loaded: served from memory, never re-read from disk. The page and this server's
# code must be of the same version: a page changed on disk while the program ran (a newer page talking to an older server)
# once sent hand adjustments in a form the server did not know, and they were silently lost. A restart serves the new page.
PAGE_SNAPSHOT = _read_page_dir()


def page_file(rel):
    """atlas_page/<rel> as (bytes, content type), or None: only files of the page (PAGE_SNAPSHOT), of the types above."""
    rel = str(rel).replace("\\", "/").lstrip("/")
    if ".." in rel.split("/"):
        return None
    return PAGE_SNAPSHOT.get(rel)


# ---- which atlas ---------------------------------------------------------------------------------------------------
# The start window's Settings chooses it (saved in the aligner's settings file, "atlas"):
#   standard   Allen's CCF 2020 (annotation_25.nii.gz; names from its parcellation tables): Step 6's own copy, downloaded and
#              kept up to date by ccf_download (about 3.7 MB; separate from the ABC atlas browser's download)
#   neuroinfo  one of the atlases installed into NeuroInfo (an .xml in NEUROINFO_ATLASES: its anatomy image, an .nrrd of
#              Allen structure ids, and its ontology .csv). The same frame as the ABC's (checked on Allen2017: the brain
#              agrees voxel for voxel), so NeuroInfo's registrations fit it as they are.
#   custom     any 25 um annotation .nii(.gz) / .nrrd; names from an ontology*.csv or the ABC's tables beside it, if any
SETTINGS_FILE = CACHE_DIR.parent / "jpx_aligner_settings.json"
NEUROINFO_ATLASES = Path(os.environ.get("ProgramData", r"C:\ProgramData")) / "MBF Bioscience" / "Atlases"
ATLAS_SOURCES = ("standard", "neuroinfo", "custom")
NO_ATLAS = "no atlas annotation volume found (choose one in Settings)"


def no_atlas_text():
    """Why there is no atlas: NO_ATLAS, or, for the standard one, why it couldn't be downloaded."""
    import ccf_download
    if atlas_choice()["source"] == "standard" and ccf_download.last_error():
        return f"couldn't download the atlas ({ccf_download.last_error()}); it is tried again in a few minutes"
    return NO_ATLAS


def standard_ccf_annotation(download=True):
    """annotation_25.nii.gz of Step 6's own copy of the standard atlas (ccf_download), downloaded now if it isn't here yet
    (`download`); None if there is none."""
    import ccf_download
    return ccf_download.ensure() if download else ccf_download.annotation_path()


def nrrd_voxel_um(path):
    """An .nrrd's voxel size (um) from its header alone, or None if it can't be read."""
    try:
        with open(path, "rb") as f:
            head = f.read(4096).split(b"\n\n")[0].decode("latin-1")
        m = re.search(r"space directions:\s*\(([^)]*)\)", head, re.I)
        if m:
            return abs(float(m.group(1).split(",")[0]))
        m = re.search(r"spacings:\s*([\d.eE+-]+)", head, re.I)
        return float(m.group(1)) if m else None
    except (OSError, ValueError, IndexError):
        return None


def neuroinfo_atlases(folder=None):
    """The atlases installed into NeuroInfo: [{"name", "xml", "annotation", "ontology", "voxel_um"}] from its .xml files
    (those whose anatomy image is there), by name."""
    import xml.etree.ElementTree as ET
    folder = Path(folder or NEUROINFO_ATLASES)
    found = []
    for xml in sorted(folder.glob("*.xml")):
        try:
            root = ET.parse(xml).getroot()
        except (ET.ParseError, OSError):
            continue
        anatomy, ontology = root.findtext("annotation/anatomy-image"), root.findtext("ontology")
        if root.tag != "atlas" or not anatomy or not (folder / anatomy.strip()).is_file():
            continue
        annotation = folder / anatomy.strip()
        onto = folder / ontology.strip() if ontology and (folder / ontology.strip()).is_file() else None
        found.append({"name": (root.findtext("name") or xml.stem).strip(), "xml": str(xml), "annotation": str(annotation),
                      "ontology": str(onto) if onto else None, "voxel_um": nrrd_voxel_um(annotation)})
    return found


def _read_settings():
    try:
        data = json.loads(Path(SETTINGS_FILE).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def atlas_choice():
    """{"source": standard | neuroinfo | custom, "path": ..., "ontology": ..., "name": ...} as saved (standard if nothing is)."""
    c = _read_settings().get("atlas")
    c = c if isinstance(c, dict) and c.get("source") in ATLAS_SOURCES else {"source": "standard"}
    return {"source": c["source"], "path": c.get("path") or None, "ontology": c.get("ontology") or None, "name": c.get("name") or ""}


def set_atlas_choice(source, path=None, ontology=None, name=""):
    """Saves the choice (the settings file's other entries kept), and forgets the atlas read so far in this run."""
    if source not in ATLAS_SOURCES:
        raise ValueError(source)
    data = _read_settings()
    data["atlas"] = {"source": source, "path": str(path) if path else None, "ontology": str(ontology) if ontology else None,
                     "name": name}
    Path(SETTINGS_FILE).parent.mkdir(parents=True, exist_ok=True)
    Path(SETTINGS_FILE).write_text(json.dumps(data, indent=1), encoding="utf-8")
    import sys
    slice_module = sys.modules.get("atlas_slice")
    if slice_module is not None:
        slice_module.forget()
    atlas_changed()


_open_views = []                 # (the AtlasView3D pages being served: told when the atlas changes)
_change_seq = [0]


def atlas_changed():
    """Another atlas was chosen: every open Step 6 page gets its brain shell made again and is told to fetch the atlas anew
    ({"kind": "atlas"}; its sections stay as they are). In the background: reading an atlas takes a few seconds."""
    views = [v for v in _open_views if v._server is not None]
    if not views:
        return
    _change_seq[0] += 1
    seq = _change_seq[0]

    def work():
        error = None
        try:
            v, f = brain_shell()
        except Exception as e:
            v = f = None
            error = str(e)
        if seq != _change_seq[0]:            # (chosen again meanwhile: that one's work tells the pages)
            return
        if error is None:
            try:
                import atlas_slice
                atlas_slice.atlas()          # (read now, so the pages' requests find it ready, and a bad file is said at once)
            except Exception as e:
                error = str(e)
        if seq != _change_seq[0]:
            return
        for view in views:
            if v is not None:
                view.set_shell(v, f, announce=False)
            view._broadcast({"kind": "atlas", "error": error})
    threading.Thread(target=work, daemon=True, name="atlas-change").start()


def atlas_files():
    """(annotation Path, ontology Path or None) of the chosen atlas; (None, None) if it isn't there."""
    c = atlas_choice()
    if c["source"] == "standard":
        return standard_ccf_annotation(), None
    path = Path(c["path"]) if c["path"] else None
    if path is None or not path.is_file():
        return None, None
    onto = Path(c["ontology"]) if c["ontology"] and Path(c["ontology"]).is_file() else None
    if onto is None and c["source"] == "custom":                # (a custom file: an Allen-style ontology .csv beside it)
        beside = sorted(path.parent.glob("ontology*.csv"))
        onto = beside[0] if beside else None
    return path, onto


def find_ccf_annotation():
    """The chosen atlas's annotation volume (see atlas_choice), or None."""
    return atlas_files()[0]


# ---- the brain shell -----------------------------------------------------------------------------------------------


def read_ccf_labels(path):
    """A 25 um CCF annotation as [AP, DV, ML] (the order the ABC's annotation_25.nii.gz stores it) from .nii(.gz); an
    MBF/Allen .nrrd (stored [AP, DV, ML] too, x = ML fastest) also works."""
    path = Path(path)
    if path.suffix.lower() == ".nrrd":
        sys_path = Path(__file__).resolve().parent.parent
        import sys
        if str(sys_path) not in sys.path:
            sys.path.insert(0, str(sys_path))
        import atlas_meshes
        labels, voxel = atlas_meshes.read_nrrd_labels(path)      # [z, y, x] = [AP, DV, ML]
        if abs(voxel - CCF_VOXEL_UM) > 0.01:
            raise ValueError(f"{path.name}: {voxel} um voxels; a 25 um annotation is needed")
        return np.asarray(labels)
    raw = gzip.open(path, "rb").read() if path.name.lower().endswith(".gz") else path.read_bytes()
    dims = struct.unpack("<8h", raw[40:56])
    shape = tuple(dims[1:1 + dims[0]])
    code, = struct.unpack("<h", raw[70:72])
    kinds = {2: "<u1", 4: "<i2", 8: "<i4", 512: "<u2", 768: "<u4"}
    if code not in kinds:
        raise ValueError(f"{path.name}: unsupported NIfTI data type {code}")
    offset = int(struct.unpack("<f", raw[108:112])[0])
    return np.frombuffer(raw, dtype=kinds[code], offset=offset, count=int(np.prod(shape))).reshape(shape[::-1]).T


def voxel_surface(mask, voxel_um):
    """(vertices (N, 3) atlas um as (ML, DV, AP), triangles (M, 3)) of the faces between set and unset voxels of
    mask [AP, DV, ML], wound so that normals point out."""
    m = np.pad(mask.astype(bool), 1)
    quads = []
    # corner offsets of a face normal to axis a, at the low side of voxel +1, ordered counterclockwise seen from +a
    for a in range(3):
        b, c = (a + 1) % 3, (a + 2) % 3
        lo = [slice(None)] * 3
        hi = [slice(None)] * 3
        lo[a], hi[a] = slice(0, -1), slice(1, None)
        d = m[tuple(lo)].astype(np.int8) - m[tuple(hi)].astype(np.int8)   # +1: solid below, empty above (normal +a)
        for sign in (1, -1):
            idx = np.argwhere(d == sign)              # corner index of the face: position along a is idx[a] + 1
            if not len(idx):
                continue
            base = idx.copy()
            base[:, a] += 1
            eb, ec = np.zeros(3, int), np.zeros(3, int)
            eb[b], ec[c] = 1, 1
            corners = [base, base + eb, base + eb + ec, base + ec]
            if sign < 0:
                corners = corners[::-1]
            quads.append(np.stack(corners, 1))
    Q = np.concatenate(quads)                          # (F, 4, 3) corner grid indices in padded [AP, DV, ML]
    flat = Q.reshape(-1, 3)
    dims = np.array(m.shape) + 1
    key = (flat[:, 0] * dims[1] + flat[:, 1]) * dims[2] + flat[:, 2]
    uniq, inv = np.unique(key, return_inverse=True)
    grid = np.stack(np.unravel_index(uniq, dims), 1).astype(np.float64) - 1      # (padding)
    verts = grid[:, [2, 1, 0]] * voxel_um                                         # -> (ML, DV, AP) um
    q = inv.reshape(-1, 4)
    tris = np.concatenate([q[:, [0, 1, 2]], q[:, [0, 2, 3]]])
    # (AP, DV, ML) -> (ML, DV, AP) swaps two axes: reverse the winding so normals still point out
    return verts, tris[:, ::-1].copy()


def taubin_smooth(verts, tris, iterations, lam=0.5, mu=-0.53):
    edges = np.concatenate([tris[:, [0, 1]], tris[:, [1, 2]], tris[:, [2, 0]]])
    edges = np.unique(np.sort(edges, 1), axis=0)
    n = len(verts)
    deg = np.bincount(edges.ravel(), minlength=n).astype(np.float64)[:, None]
    V = verts.copy()
    for _ in range(iterations):
        for f in (lam, mu):
            acc = np.zeros_like(V)
            np.add.at(acc, edges[:, 0], V[edges[:, 1]])
            np.add.at(acc, edges[:, 1], V[edges[:, 0]])
            V = V + f * (acc / np.maximum(deg, 1) - V)
    return V


def brain_shell(annotation_path=None, step=SHELL_STEP, progress=None):
    """(vertices float32 (N, 3) atlas um, triangles uint32 (M, 3)) of the outside of the brain; cached."""
    annotation_path = Path(annotation_path or find_ccf_annotation() or "")
    if not annotation_path.is_file():
        raise FileNotFoundError(no_atlas_text())
    st = annotation_path.stat()
    key = f"shell|{str(annotation_path).lower()}|{st.st_size}|{st.st_mtime_ns}|{step}|{SHELL_SMOOTH_ITERATIONS}|v1"
    cache = CACHE_DIR / (hashlib.sha1(key.encode()).hexdigest() + "_shell.npz")
    if cache.is_file():
        try:
            with np.load(cache) as d:
                return d["v"], d["f"]
        except Exception:
            pass
    if progress:
        progress("Reading the atlas")
    labels = read_ccf_labels(annotation_path)
    s = int(step)
    sh = (np.array(labels.shape) // s) * s
    mask = labels[:sh[0], :sh[1], :sh[2]].reshape(sh[0] // s, s, sh[1] // s, s, sh[2] // s, s) > 0
    mask = mask.mean(axis=(1, 3, 5)) >= 0.5
    if progress:
        progress("Making the brain surface")
    v, f = voxel_surface(mask, CCF_VOXEL_UM * s)
    v = taubin_smooth(v, f, SHELL_SMOOTH_ITERATIONS)
    v, f = v.astype(np.float32), f.astype(np.uint32)
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = cache.with_suffix(".partial.npz")
    np.savez_compressed(tmp, v=v, f=f)
    os.replace(tmp, cache)
    return v, f


# ---- sections ------------------------------------------------------------------------------------------------------
def edit_affine(sec, edit):
    """3x3: stack um under the base transform -> stack um with `edit` (as Section.effective applies it)."""
    E = edit.matrix()
    c = sec.center
    A = np.eye(3)
    A[:2, :2], A[:2, 2] = E, c - E @ c + np.array([edit.dx_um, edit.dy_um])
    return A


def unit_to_stack_matrix(sec, stack, is_frame, preview_shape, kx, ky, source_offset=(0.0, 0.0)):
    """3x3 (2D affine, homogeneous): texture (s, t) in 0..1 (t down) -> stack um (x, y), for a section whose preview
    (H, W) has kx, ky source (or canvas, for a frame preview) pixels per preview pixel."""
    ph, pw = preview_shape[:2]
    px = stack.pixel_um
    to_px = np.array([[pw * kx, 0, 0], [0, ph * ky, 0], [0, 0, 1.0]])          # unit -> preview's pixels (edges)
    to_um = np.array([[px, 0, 0], [0, -px, 0], [0, 0, 1.0]])
    if is_frame:     # the frame shows the section as saved: move it by what was edited since
        return edit_affine(sec, sec.edit) @ np.linalg.inv(edit_affine(sec, sec.saved_edit)) @ to_um @ to_px
    dx, dy = source_offset                                                       # preview px q = source px + offset
    shift = np.array([[1, 0, -dx], [0, 1, -dy], [0, 0, 1.0]])
    R, t = sec.effective()
    src = np.eye(3)
    src[:2, :2], src[:2, 2] = R, t
    return src @ to_um @ shift @ to_px


def section_matrix(reg, n, unit_to_stack, z_um):
    """4x4: (s, t, 0, 1) -> atlas um, for registration section n."""
    S = np.eye(4)
    S[:2, :2], S[:2, 3] = unit_to_stack[:2, :2], unit_to_stack[:2, 2]
    S[2, 3] = z_um
    return reg.matrix(n) @ S


def shrink(img, kx, ky, max_px):
    """(img at most max_px on its longer side, kx, ky for it): source pixels per pixel grow by what it shrank."""
    import cv2
    h, w = img.shape[:2]
    if max(h, w) <= max_px:
        return img, kx, ky
    k = max(h, w) / max_px
    size = (max(1, round(w / k)), max(1, round(h / k)))
    small = np.stack([cv2.resize(img[..., c], size, interpolation=cv2.INTER_AREA) for c in range(img.shape[2])], -1)
    return small, kx * w / size[0], ky * h / size[1]


def section_texture(rgb, mask, max_px=TEXTURE_MAX_PX):
    """PNG bytes of an RGB float image (0..1) with alpha = mask (both at the preview's size), at most max_px."""
    import cv2
    h, w = rgb.shape[:2]
    k = max(1.0, max(h, w) / max_px)
    size = (max(1, round(w / k)), max(1, round(h / k)))
    img = np.dstack([np.clip(rgb * 255, 0, 255).astype(np.uint8), mask.astype(np.uint8) * 255])
    img = cv2.resize(img, size, interpolation=cv2.INTER_AREA)
    ok, data = cv2.imencode(".png", cv2.cvtColor(img, cv2.COLOR_RGBA2BGRA))
    if not ok:
        raise RuntimeError("could not encode a section picture")
    return data.tobytes()


def outline_polys(sec, is_frame):
    """The section's outline (without its pieces moved or hidden in Step 4), and those of its pieces moved, shown: in stack um where the frame has
    them (is_frame: the saved placement), else in source um (where the section's own placement puts them now)."""
    if not len(sec.case_points):
        return []
    P = sec.rest_points
    base = sec.effective(sec.saved_edit) if is_frame else sec.effective()
    R, t = base
    polys = [(R @ P.T).T + t if is_frame else P] if len(P) >= 3 else []
    for p in sec.pieces:
        if p.placed and not p.hidden and len(p.points) >= 3:
            Q = sec.piece_points(p, base)                         # (stack um)
            polys.append(Q if is_frame else np.linalg.solve(R, (Q - t).T).T)
    return polys


def outline_unit(sec, stack, is_frame, preview_shape, kx, ky, source_offset=(0.0, 0.0)):
    """The section's outline in texture (s, t) coordinates, (N, 2); empty if it has none. With pieces moved off it (Step 4):
    one outline around it and them (the page takes one)."""
    import neuroinfo_stack as ns
    ph, pw = preview_shape[:2]
    polys = outline_polys(sec, is_frame)
    P = polys[0] if len(polys) == 1 else ns.union_outline(polys) if polys else np.zeros((0, 2))
    if not len(P):
        return np.zeros((0, 2))
    px = stack.pixel_um
    col, row = P[:, 0] / px, -P[:, 1] / px
    if not is_frame:
        col, row = col + source_offset[0], row + source_offset[1]
    return np.c_[col / (pw * kx), row / (ph * ky)]


def pieces_on_texture(sec, stack, rgb, mask, kx, ky, source_offset=(0.0, 0.0)):
    """A section's picture from its source (its preview's pixels, kx, ky source px each) with its pieces moved as Step 4
    has them: blank where they were, drawn where they are (within the picture's square). Returns (rgb, mask)."""
    import neuroinfo_stack as ns
    ox, oy = source_offset
    S = np.array([[kx, 0, 0.5 * kx - 0.5 - ox], [0, ky, 0.5 * ky - 0.5 - oy], [0, 0, 1.0]])     # picture px -> source px
    M = np.vstack([ns.canvas_to_source_matrix(*sec.effective(), stack.pixel_um), [0, 0, 1]])  # canvas px -> source px
    out = np.ascontiguousarray(rgb, np.float32)
    alpha = mask.astype(np.uint8)
    P = np.array([[1 / kx, 0, 0.5 / kx - 0.5], [0, 1 / ky, 0.5 / ky - 0.5], [0, 0, 1.0]])   # (source px + offset) -> picture px
    ns.place_pieces(out, out.copy(), sec, stack.pixel_um, offset=source_offset, out_to_canvas=np.linalg.inv(M) @ S,
                    src_to_image=P, alpha=alpha)
    return out, alpha.astype(bool)


def room_for_pieces(sec, stack, img, kx, ky, source_offset=(0.0, 0.0)):
    """(img, source_offset) of a section's preview, with blank margins added where its moved pieces (Step 4) go past its edges
    (at most its own size on a side): what pieces_on_texture draws them in for the leveling estimates, so that none is cut off."""
    P = [np.linalg.solve(R, (sec.piece_points(p) - t).T).T for R, t in [sec.effective()]
         for p in sec.pieces if p.placed and not p.hidden and len(p.points) >= 3]
    if not P:
        return img, source_offset
    h, w = img.shape[:2]
    P = np.vstack(P) / stack.pixel_um
    x, y = (P[:, 0] + source_offset[0]) / kx, (-P[:, 1] + source_offset[1]) / ky                 # (preview px)
    left, right = (int(np.clip(np.ceil(v) + 2, 0, w)) if v > 0 else 0 for v in (-x.min(), x.max() - w))
    top, bottom = (int(np.clip(np.ceil(v) + 2, 0, h)) if v > 0 else 0 for v in (-y.min(), y.max() - h))
    if left or right or top or bottom:
        img = np.pad(img, ((top, bottom), (left, right)) + ((0, 0),) * (img.ndim - 2))
    return img, (source_offset[0] + left * kx, source_offset[1] + top * ky)


def outline_mask(sec, stack, is_frame, preview_shape, kx, ky, source_offset=(0.0, 0.0)):
    """The section's outline filled, on its preview's pixels (all True if it has no outline); its moved pieces' (Step 4) too."""
    import cv2
    ph, pw = preview_shape[:2]
    polys = outline_polys(sec, is_frame)
    if not polys:
        return np.ones((ph, pw), bool)
    px = stack.pixel_um
    m = np.zeros((ph, pw), np.uint8)
    for P in polys:
        col, row = P[:, 0] / px, -P[:, 1] / px
        if not is_frame:
            col, row = col + source_offset[0], row + source_offset[1]
        # (pixel centres: source pixel j is at j, and preview pixel i averages source pixels i*k .. (i+1)*k - 1, so its centre is
        # at (i + 0.5) k - 0.5. Without this the mask sat half a preview pixel down and right of the picture: a dark rim there,
        # the canvas's black outside the outline, on brightfield sections in Step 6's light 2D view; user, 2026-12-08)
        pts = np.c_[(col + 0.5) / kx - 0.5, (row + 0.5) / ky - 0.5]
        cv2.fillPoly(m, [np.round(pts * 4).astype(np.int32)], 1, shift=2)
    # (one preview pixel in all round: the edge's pixels are part black, averaged with the blanked canvas outside the outline)
    m = cv2.erode(m, np.ones((3, 3), np.uint8))
    return m > 0


# ---- the server ----------------------------------------------------------------------------------------------------
class _Server(ThreadingHTTPServer):
    # Python's default backlog is 5 waiting connections: the page opening asks for its modules, the atlas and a dozen pictures at
    # once, and a connection refused beyond that left a section's picture missing for good (a white square in 3D)
    request_queue_size = 128
    daemon_threads = True


class AtlasView3D:
    """The 3D page's server. Thread-safe: set_scene / set_matrices / select may be called from any thread."""

    def __init__(self, title="Sections in the atlas", on_select=None):
        self.title = title
        self.on_select = on_select
        self.on_edit = None          # on_edit(dict) -> dict: the page's edits of the atlas registration (StackInAtlas.edit)
        # more requests, added by other modules: (method, path) -> fn(query dict, posted JSON dict) returning a dict (sent as
        # JSON) or (body, content type, code[, headers]); errors are sent as {"error": ...}
        self.routes = {}
        self._lock = threading.Lock()
        self._scene = {"shell": None, "sections": [], "frame": None}
        self._shell_vertices = None
        self._textures = {}
        self._shell = b""
        self._clients = []
        self._server = None
        self.url = ""

    # -- data
    def set_shell(self, verts, tris, announce=True):
        """The brain shell; announce: the page loads the whole scene again (False: the caller tells it, see atlas_changed)."""
        with self._lock:
            v = np.ascontiguousarray(verts, "<f4")
            self._shell = v.tobytes() + np.ascontiguousarray(tris, "<u4").tobytes()
            self._scene["shell"] = {"vertices": int(len(v)), "triangles": int(len(tris))}
            self._shell_vertices = v
            self._update_frame_box()
        if announce:
            self._broadcast({"kind": "reload"})

    def set_frame(self, P):
        """The atlas-aligned 2D view's plane frame (atlas_slice.plane_frame); its window is the brain's extent in it."""
        with self._lock:
            self._scene["frame"] = {"m": np.asarray(P, float).ravel().tolist(), "box": None}
            self._update_frame_box()

    def _update_frame_box(self):
        """(under the lock) The frame's window: the brain shell seen in the frame, with a margin (or the CCF's box without a shell)."""
        frame = self._scene.get("frame")
        if frame is None:
            return
        P = np.asarray(frame["m"]).reshape(4, 4)
        if self._shell_vertices is not None and len(self._shell_vertices):
            pts = np.asarray(self._shell_vertices, float)
        else:
            pts = np.array([[x, y, z] for x in (0, 11400) for y in (0, 8000) for z in (0, 13200)], float)
        uv = pts @ P[:2, :3].T + P[:2, 3]
        margin = 300.0
        lo, hi = uv.min(axis=0) - margin, uv.max(axis=0) + margin
        frame["box"] = [round(float(lo[0])), round(float(lo[1])), round(float(hi[0])), round(float(hi[1]))]

    @staticmethod
    def _entry(s):
        return {"id": str(s["id"]), "label": s.get("label", ""), "order": int(s.get("order", 0)),
                "aspect": float(s.get("aspect", 1.0)),
                "m": np.asarray(s["matrix"], float).ravel().tolist(),
                "outline": np.round(np.asarray(s.get("outline", np.zeros((0, 2))), float), 5).ravel().tolist()}

    def set_sections(self, sections):
        """sections: [{"id", "label", "order" (place in the stack), "matrix" (4x4), "png" (bytes), "outline" ((N, 2) in
        texture units)}]; replaces all."""
        with self._lock:
            self._textures = {str(s["id"]): s["png"] for s in sections}
            self._scene["sections"] = [self._entry(s) for s in sections]
        self._broadcast({"kind": "reload"})

    def add_sections(self, sections):
        """The same kind of list as set_sections; these are added (or replace those with the same id)."""
        entries = [self._entry(s) for s in sections]
        with self._lock:
            for s in sections:
                self._textures[str(s["id"])] = s["png"]
            ids = {e["id"] for e in entries}
            self._scene["sections"] = [s for s in self._scene["sections"] if s["id"] not in ids] + entries
        self._broadcast({"kind": "add", "sections": entries})

    def set_expected(self, n, slots=None):
        """How many sections there will be (the page picks how many to show from it while they are still loading), and
        optionally all of them in advance as [{"id", "order", "label"}]: the page's section slider then spans them all
        from the start, rather than growing (and its knob jumping) as their pictures arrive."""
        with self._lock:
            self._scene["expected"] = int(n)
            if slots is not None:
                self._scene["slots"] = [{"id": str(s["id"]), "order": int(s["order"]), "label": str(s.get("label", ""))}
                                        for s in slots]

    def set_matrices(self, matrices):
        """{id: 4x4}: move sections."""
        out = {str(k): np.asarray(v, float).ravel().tolist() for k, v in matrices.items()}
        with self._lock:
            for s in self._scene["sections"]:
                if s["id"] in out:
                    s["m"] = out[s["id"]]
        self._broadcast({"kind": "matrices", "m": out})

    def select(self, section_id):
        self._broadcast({"kind": "select", "id": None if section_id is None else str(section_id)})

    # -- serving
    def start(self, open_browser=True):
        if self._server is None:
            view = self

            class Handler(BaseHTTPRequestHandler):
                def log_message(self, *args):
                    pass

                def _send(self, body, kind, code=200, headers=None):
                    self.send_response(code)
                    self.send_header("Content-Type", kind)
                    for k, v in (headers or {}).items():
                        self.send_header(k, v)
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(body)

                def _route(self, method, path, data=None):
                    fn = view.routes.get((method, path))
                    if fn is None:
                        return False
                    try:
                        reply = fn(self._query(), data or {})
                    except Exception as e:      # (said on the page, not raised in the server's thread)
                        reply = {"error": f"{type(e).__name__}: {e}"}
                    if isinstance(reply, dict):
                        self._send(json.dumps(reply).encode(), "application/json")
                    else:
                        body, kind, code, *headers = reply
                        self._send(body, kind, code, headers[0] if headers else None)
                    return True

                def do_GET(self):
                    path = self.path.split("?", 1)[0]
                    if self._route("GET", path):
                        return
                    if path in ("/", "/index.html"):
                        page = (page_file("index.html") or (b"", ""))[0].decode("utf-8")
                        self._send(page.replace("__TITLE__", html.escape(view.title)).encode("utf-8"), "text/html; charset=utf-8")
                    elif path.startswith("/page/"):
                        found = page_file(path[len("/page/"):])
                        self._send(*found) if found else self._send(b"", "text/plain", 404)
                    elif path == "/scene.json":
                        with view._lock:
                            body = json.dumps(view._scene).encode()
                        self._send(body, "application/json")
                    elif path.startswith("/cut/") and path.endswith(".png"):
                        self._cut(path[5:-4])
                    elif path == "/region":
                        self._region()
                    elif path in ("/labels.json", "/labels.bin"):
                        self._labels(path)
                    elif path == "/shell.bin":
                        self._send(view._shell, "application/octet-stream")
                    elif path.startswith("/tex/") and path.endswith(".png"):
                        data = view._textures.get(path[5:-4])
                        self._send(data, "image/png") if data else self._send(b"", "text/plain", 404)
                    elif path == "/events":
                        self._events()
                    else:
                        self._send(b"", "text/plain", 404)

                def do_POST(self):
                    length = int(self.headers.get("Content-Length") or 0)
                    try:
                        data = json.loads(self.rfile.read(length) or b"{}")
                    except ValueError:
                        data = {}
                    if self._route("POST", self.path.split("?", 1)[0], data):
                        return
                    if self.path == "/select" and view.on_select:
                        try:
                            view.on_select(data.get("id"))
                        except Exception:
                            pass
                    elif self.path == "/edit":
                        if view.on_edit is None:
                            return self._send(json.dumps({"error": "editing is not available here"}).encode(),
                                              "application/json", 503)
                        try:
                            reply = view.on_edit(data)
                        except Exception as e:      # (said on the page, not raised in the server's thread)
                            reply = {"error": f"{type(e).__name__}: {e}"}
                        return self._send(json.dumps(reply).encode(), "application/json")
                    self._send(b"{}", "application/json")

                def _query(self):
                    from urllib.parse import parse_qs, urlsplit
                    return {k: v[-1] for k, v in parse_qs(urlsplit(self.path).query).items()}

                def _section(self, sid):
                    with view._lock:
                        entry = next((s for s in view._scene["sections"] if s["id"] == sid), None)
                    return None if entry is None else (entry["m"], entry.get("aspect", 1.0))

                def _cut(self, sid):
                    found = self._section(sid)
                    if found is None:
                        return self._send(b"", "text/plain", 404)
                    q = self._query()
                    try:
                        import atlas_slice
                        M, aspect = found
                        with view._lock:
                            frame = view._scene.get("frame")
                        if q.get("frame") == "atlas" and frame and frame.get("box"):    # (the atlas-aligned view's fixed window)
                            box = frame["box"]
                            # (seen along the section's own plane, as the page draws it: view2d.js sectionFrame)
                            Ma = np.asarray(M, float).reshape(4, 4)
                            own = atlas_slice.plane_frame([np.cross(Ma[:3, 0], Ma[:3, 1])])
                            M = atlas_slice.window_matrix(M, own, box)
                            aspect = (box[3] - box[1]) / (box[2] - box[0])
                        png = atlas_slice.atlas().overlay_png(M, aspect, q.get("level", "structure"), q.get("fill", "0") == "1",
                                                              scale=float(q.get("scale", 1)), boost=float(q.get("boost", 0)),
                                                              dark=q.get("tone") == "dark", anchor=q.get("anchor") == "1")
                    except Exception as e:      # (no atlas volume: the page says so)
                        return self._send(str(e).encode(), "text/plain", 503)
                    # (the matrix the cut was made with: the page lays it on the section in 3D with it, so it matches even
                    # while the section is being moved)
                    self._send(png, "image/png", headers={"X-Cut-Matrix": ",".join(f"{x:.6g}" for x in np.ravel(M))})

                def _labels(self, path):
                    try:
                        import atlas_slice
                        header, data = atlas_slice.atlas().gpu_payload()
                    except Exception as e:       # (no atlas volume: the page keeps the server's cuts, which say why)
                        return self._send(str(e).encode(), "text/plain", 503)
                    if path == "/labels.json":
                        return self._send(json.dumps(header).encode(), "application/json")
                    self._send(data, "application/octet-stream", headers={"Content-Encoding": "gzip"})   # (unpacked by the browser)

                def _region(self):
                    q = self._query()
                    found = self._section(q.get("id", ""))
                    if found is None:
                        return self._send(b"{}", "application/json", 404)
                    try:
                        import atlas_slice
                        info = atlas_slice.atlas().region_at(found[0], float(q.get("s", 0)), float(q.get("t", 0)))
                    except Exception as e:
                        return self._send(json.dumps({"error": str(e)}).encode(), "application/json", 503)
                    self._send(json.dumps(info).encode(), "application/json")

                def _events(self):
                    # (listening before the page hears that it is connected: the page then fetches the whole scene, and
                    # nothing sent after that fetch may be missed)
                    q = queue.Queue()
                    with view._lock:
                        view._clients.append(q)
                    try:
                        self.send_response(200)
                        self.send_header("Content-Type", "text/event-stream")
                        self.send_header("Cache-Control", "no-store")
                        self.end_headers()
                        while True:
                            try:
                                msg = q.get(timeout=15)
                            except queue.Empty:
                                msg = None
                            if msg is False:
                                break
                            self.wfile.write((f"data: {json.dumps(msg)}\n\n" if msg else ": keep-alive\n\n").encode())
                            self.wfile.flush()
                    except (OSError, ValueError):
                        pass
                    finally:
                        with view._lock:
                            if q in view._clients:
                                view._clients.remove(q)

            self._server = _Server(("127.0.0.1", 0), Handler)
            threading.Thread(target=self._server.serve_forever, daemon=True, name="atlas-view3d").start()
            self.url = f"http://127.0.0.1:{self._server.server_address[1]}/"
            if self not in _open_views:
                _open_views.append(self)
        if open_browser:
            webbrowser.open(self.url)
        return self.url

    def _broadcast(self, msg):
        with self._lock:
            clients = list(self._clients)
        for q in clients:
            q.put(msg)

    def stop(self):
        if self._server is not None:
            self._broadcast(False)
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self in _open_views:
            _open_views.remove(self)


# ---- the aligner's stack in the atlas ------------------------------------------------------------------------------
def _subfolders(folder):
    try:
        with os.scandir(folder) as it:
            return [Path(e.path) for e in it if e.is_dir()]
    except OSError:
        return []


def stack_jpx(stack):
    """The JPX that Step 6 files the stack's transforms by: its own, or (a stack not exported yet) the one it is to be exported to,
    named when Step 6 was first opened (stack.planned_jpx, from the section project: atlas_step5.ask_planned_jpx). "" if neither."""
    return getattr(stack, "jpx_path", "") or getattr(stack, "planned_jpx", "") or ""


def find_transform_folders(jpx_path, progress=None):
    """NeuroInfo's '<name>_transforms' folders beside a JPX (and one level down) holding transforms of this stack,
    newest first, as (folder, number of section files, date of its newest section file). `progress(text)` hears how far it got. Folder listings only
    (os.scandir: on Windows the files' dates come with the listing, not one network request per file)."""
    import atlas_alignment as aa
    folder = Path(jpx_path).parent
    stem = Path(jpx_path).name
    stem = stem[:-4] if stem.lower().endswith(".jpx") else stem
    is_transforms = lambda p: p.name.lower().endswith("_transforms")
    top = _subfolders(folder)
    candidates = [d for d in top if is_transforms(d)]
    others = [d for d in top if not is_transforms(d)]
    for i, d in enumerate(others):
        if progress:
            progress(f"looking in {i + 1} of {len(others)} subfolders")
        candidates += [s for s in _subfolders(d) if is_transforms(s)]
    found = []
    for i, d in enumerate(candidates):
        if progress:
            progress(f"checking {i + 1} of {len(candidates)} transform folders")
        try:
            with os.scandir(d) as it:
                times = [e.stat().st_mtime for e in it if (m := aa.FILE_RE.match(e.name)) and m["stack"].lower() == stem.lower()]
        except OSError:
            continue
        if times:
            found.append((max(times), d, len(times)))
    return [(d, n, t) for t, d, n in sorted(found, key=lambda x: x[0], reverse=True)]


def pieces_out_of_date(stack, folder):
    """Sections whose pieces were changed in Step 4 (Section.pieces_changed_at) after Step 6's work on them was made: their
    transform file in `folder`, and the cells file beside it (<name>_points.csv). {"transforms": [section numbers],
    "cells": [...], "ids": [section ids (frames) in either]}. A section's transform saved again since is no longer listed."""
    import atlas_alignment as aa
    changed = {sec.index + 1: (sec.frame, sec.pieces_changed_at) for sec in stack.sections if sec.pieces_changed_at}
    out = {"transforms": [], "cells": [], "ids": []}
    if not changed or not folder:
        return out
    made = {}
    try:
        with os.scandir(folder) as it:
            for e in it:
                m = aa.FILE_RE.match(e.name)
                if m:
                    made[int(m["n"])] = e.stat().st_mtime
    except OSError:
        pass
    try:
        import transform_chooser
        points = transform_chooser.points_file_of(Path(folder))
        cells_made = os.path.getmtime(points) if points and os.path.isfile(points) else None
    except (OSError, ImportError):
        cells_made = None
    for n, (frame, when) in sorted(changed.items()):
        late_tf = n in made and made[n] < when
        late_cells = cells_made is not None and cells_made < when
        if late_tf:
            out["transforms"].append(n)
        if late_cells:
            out["cells"].append(n)
        if late_tf or late_cells:
            out["ids"].append(frame)
    return out


def frame_of_registration(reg):
    """The atlas-aligned 2D view's frame for these sections (atlas_slice.plane_frame of their planes' normals: each
    section's experiment x and y axes, through its transform)."""
    import atlas_slice
    normals = [np.cross(M[:3, 0], M[:3, 1]) for M in (reg.matrix(n) for n in sorted(reg.sections))]
    return atlas_slice.plane_frame(normals)


class StackInAtlas:
    """Puts an aligner's stack into an AtlasView3D, keeps it up to date (call refresh() after edits; cheap) and follows
    the current section. `colorize(preview image) -> RGB float` and the previews {frame: (img, kx, ky)} come from the
    aligner; frame_previews is the set of frames whose preview is the JPX's own frame."""

    def __init__(self, stack, registration, previews, frame_previews, colorize, view=None, on_select=None):
        self.stack, self.reg = stack, registration
        self.previews, self.frame_previews, self.colorize = previews, frame_previews, colorize
        self.view = view or AtlasView3D(title=f"{Path(stack_jpx(stack)).name} in the atlas" if stack_jpx(stack) else
                                        "Sections in the atlas", on_select=self._picked)
        self.on_select = on_select
        self._sent = {}       # section id -> matrix last sent
        self._offsets = {}
        self._lock = threading.RLock()
        self.editor = None
        self.view.set_frame(frame_of_registration(registration))
        # the page's "Load transforms...": the host (atlas_step5) sets on_load_transforms(), which asks for a folder in its own
        # window and reads it, then calls use_registration(); listeners (e.g. cell detection) are told of the new registration
        self.transforms_folder = None
        self.on_load_transforms = None
        # (the page's Close: the host closes as its window's X does, asking first about unsaved edits; None: no such button)
        self.on_close_request = None
        self.registration_listeners = []
        self._on_saved = None
        self.view.routes[("GET", "/transforms")] = self._transforms_info
        self.view.routes[("POST", "/transforms/load")] = self._transforms_load
        self.view.routes[("POST", "/close")] = self._close_request
        # "Level the sections" (section_symmetry): estimated in the background; the page shows it and applies it (POST /edit
        # {"op": "level"}). One job at a time; its result is kept through edits made since (Apply composes it on top of them,
        # as the page previews it) until applied, estimated again, or other transforms are loaded.
        self._level = {"running": False, "done": 0, "total": 0, "result": None, "version": None, "error": "", "stop": False,
                       "applied": None}
        self.view.routes[("POST", "/level/estimate")] = self._level_estimate
        self.view.routes[("POST", "/level/cancel")] = self._level_cancel
        self.view.routes[("POST", "/level/blank")] = self._level_blank
        self.view.routes[("GET", "/level")] = lambda query, data: self._level_status()

    def section_number(self, sec):
        """Which of NeuroInfo's sections this is: its place in the stack (1 = first), as the JPX's frames were when
        NeuroInfo registered it."""
        return sec.index + 1

    def _parts(self, sec):
        pv = self.previews.get(sec.frame)
        n = self.section_number(sec)
        if pv is None or n not in self.reg.sections:
            return None
        img, kx, ky = pv
        is_frame = sec.frame in self.frame_previews
        if not is_frame and sec.frame not in self._offsets:
            import neuroinfo_stack as ns
            try:
                self._offsets[sec.frame] = ns.section_source_offset(sec, self.stack)
            except Exception:
                self._offsets[sec.frame] = (0.0, 0.0)
        off = (0.0, 0.0) if is_frame else self._offsets[sec.frame]
        return img, kx, ky, is_frame, off, n

    def _matrix(self, sec, parts):
        img, kx, ky, is_frame, off, n = parts
        U = unit_to_stack_matrix(sec, self.stack, is_frame, img.shape, kx, ky, off)
        return section_matrix(self.reg, n, U, self.reg.section_z(n))

    def colorize_of(self, frame):
        """The colorize for one section's picture (channel_levels: its levels made up for its exposure), else the one for all."""
        cl = getattr(self, "channel_levels", None)
        return cl.colorize_of(frame) if cl is not None else self.colorize

    def section_item(self, sec):
        """The page's entry for one section (its picture made here: slow), or None if it has no picture or transform."""
        parts = self._parts(sec)
        if parts is None or sec.placeholder:
            return None
        img, kx, ky, is_frame, off, n = parts
        small, skx, sky = shrink(img, kx, ky, TEXTURE_MAX_PX)     # (colour and mask only what is shown)
        rgb = self.colorize_of(sec.frame)(small)
        if len(sec.case_points):
            mask = outline_mask(sec, self.stack, is_frame, small.shape, skx, sky, off)
        else:                       # (no outline, e.g. a JPX opened read-only: what is not black)
            mask = rgb.max(axis=2) > NO_OUTLINE_THRESHOLD
        if not is_frame and any(p.placed for p in sec.pieces):
            rgb, mask = pieces_on_texture(sec, self.stack, rgb, mask, skx, sky, off)
        import neuroinfo_stack as ns
        self.__dict__.setdefault("_pieces_sent", {})[sec.frame] = ns.pieces_key(sec.pieces)   # (as drawn: _refresh)
        M = self._matrix(sec, parts)
        self._sent[str(sec.frame)] = M
        return {"id": sec.frame, "label": f"{n}: {sec.name}", "order": n - 1, "matrix": M,
                "aspect": (small.shape[0] * sky) / (small.shape[1] * skx),       # (height / width of its square)
                "png": section_texture(rgb, mask), "outline": outline_unit(sec, self.stack, is_frame, img.shape, kx, ky, off)}

    def build(self, progress=None):
        """Every section's picture and place (slow: pictures are made here). Call from a worker thread."""
        out = []
        secs = [s for s in self.stack.sections if not s.placeholder]
        for i, sec in enumerate(secs):
            item = self.section_item(sec)
            if item is not None:
                out.append(item)
            if progress:
                progress(i + 1, len(secs))
        self.view.set_sections(out)

    def add(self, sections):
        """Add (or replace) these sections' pictures on the page, e.g. as they load."""
        items = [it for it in (self.section_item(s) for s in sections) if it is not None]
        if items:
            self.view.add_sections(items)
        return len(items)

    def start_editing(self, base_folder, on_saved=None, restore=False):
        """Let the page edit the atlas registration (atlas_edit.RegistrationEditor); its edits come in through view.on_edit.
        restore: the folder was chosen in the transforms list, so its unsaved edits kept on this computer (if any) are put
        back at once (one Undo step; the page says so), rather than offered (Restore them)."""
        import atlas_edit
        self.transforms_folder, self._on_saved = Path(base_folder), on_saved
        self._level.update(result=None, version=None, applied=None)   # (an estimate of the transforms before: not for these)
        pivots, extents = {}, {}        # (extents: what each section covers, stack um (x0, y0, x1, y1): for the crossing check)
        for sec in self.stack.sections:
            n = self.section_number(sec)
            if n not in self.reg.sections:
                continue
            if len(sec.case_points):
                # (the centre of what its outline covers where it is now, in stack um: not sec.center, the aligner's edit pivot,
                # an area centroid that an outline drawn as a figure eight throws far off the section)
                import neuroinfo_stack as ns
                cx, cy = ns.filled_centroid(sec.stack_points)
                pts = np.asarray(sec.stack_points, float).reshape(-1, 2)
                extents[n] = (*pts.min(axis=0), *pts.max(axis=0))
            else:                       # (no outline: the whole canvas, x 0 to its width, y down from 0)
                cx, cy = self.stack.canvas_w * self.stack.pixel_um / 2, -self.stack.canvas_h * self.stack.pixel_um / 2
                extents[n] = (0.0, 2 * cy, 2 * cx, 0.0)
            pivots[n] = np.array([cx, cy, self.reg.section_z(n)])
        frame = np.asarray(self.view._scene["frame"]["m"]).reshape(4, 4)
        self.editor = atlas_edit.RegistrationEditor(self.reg, pivots, frame, stack_jpx(self.stack), base_folder,
                                                    CACHE_DIR, on_saved=on_saved, extents=extents)
        self.editor.cells = lambda: getattr(self, "detector", None)      # (Save writes the cells found with the transforms)
        if restore and self.editor.pending_restore and self.editor.pending_kept:    # (left by a crash: the page asks instead)
            when = self.editor.pending_restore
            self.editor.apply({"op": "restore"})
            self.editor.auto_restored, self.editor.auto_restored_undo = when, self.editor.undo_count
        self.view.on_edit = self.edit
        try:                                        # (an estimate not applied yet, with its hand adjustments: kept on disk)
            rows = json.loads(self._level_file().read_text(encoding="utf-8")).get("result")
            ids = {self.section_number(s): str(s.frame) for s in self.stack.sections}
            rows = [dict(r, id=ids[r["n"]]) for r in rows or [] if r.get("n") in ids and r.get("n") in self.reg.sections]
            if rows:
                self._level["result"] = rows
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            pass

    def _level_file(self):
        """Where the estimate waiting to be applied is kept (beside the editor's autosave): hand adjustments survive a restart."""
        p = self.editor.autosave_path
        return p.with_name(p.stem + "_level.json")

    def _keep_level(self):
        """(lock held) Write the waiting estimate to disk, or remove the file when there is none."""
        try:
            f = self._level_file()
            if self._level["result"]:
                f.parent.mkdir(parents=True, exist_ok=True)
                tmp = f.with_suffix(".tmp")
                tmp.write_text(json.dumps({"result": self._level["result"]}), encoding="utf-8")
                os.replace(tmp, f)
            elif f.is_file():
                f.unlink()
        except (OSError, AttributeError):
            pass

    # ---- Level the sections (section_symmetry) -------------------------------------------------------------------
    def _level_items(self):
        """(lock held) What section_symmetry.level_stack needs, for every section with a picture, in stack order."""
        import atlas_alignment as aa
        import atlas_slice
        ed = self.editor
        items, ids = [], {}
        for sec in sorted(self.stack.sections, key=lambda s: s.index):
            if sec.placeholder:
                continue
            parts = self._parts(sec)
            if parts is None:
                continue
            img, kx, ky, is_frame, off, n = parts
            if len(sec.case_points) and not outline_polys(sec, is_frame):
                continue                                                    # (all of it deleted in Step 4: nothing to measure)
            moved = not is_frame and any(p.placed for p in sec.pieces)      # (measured as repaired; frames have them already)
            if moved:
                img, off = room_for_pieces(sec, self.stack, img, kx, ky, off)
                parts = img, kx, ky, is_frame, off, n
            if len(sec.case_points):
                mask = outline_mask(sec, self.stack, is_frame, img.shape, kx, ky, off)
            elif self.colorize is not None:
                mask = self.colorize_of(sec.frame)(img).max(axis=2) > NO_OUTLINE_THRESHOLD
            else:
                mask = img.max(axis=2) > 0
            if moved:
                img, mask = pieces_on_texture(sec, self.stack, np.array(img, np.float32), mask, kx, ky, off)      # (a copy: drawn on)
            F = ed.view_frame(n)                                            # (the 2D view's frame for it: its own plane)
            A = atlas_slice.plane_affine(self._matrix(sec, parts), F)
            pivot = ed.pivots.get(n, self.reg.sections[n].center)
            piv = ed._frame_point(n, pivot, F)[:2]
            p = self.reg.experiment_to_atlas(n, pivot)[0].copy()
            p[0] = aa.ATLAS_CENTRE_UM[0]                                     # (the atlas's midline, at the pivot's height and depth)
            midline_u = float(F[0, :3] @ p + F[0, 3])
            items.append((n, np.asarray(img, np.float32), mask, A, piv, midline_u))
            ids[n] = str(sec.frame)
        return items, ids

    def _level_status(self):
        j = self._level
        return {k: j[k] for k in ("running", "done", "total", "result", "error")}

    def _level_estimate(self, query, data):
        """(server thread) Start estimating; progress and the result come as {"kind": "level", ...} events."""
        if self.editor is None:
            return {"error": "editing is not available here"}
        j = self._level
        if j["running"]:
            return {"running": True}
        with self._lock:
            items, ids = self._level_items()
            # (anchors are estimated like any other section: Level adjusts each section on its own, anchors too)
            version, anchors = self.editor.version, []
        if len(items) < 2:
            return {"error": "the sections' pictures are not loaded yet"}
        # (what there was: back if the estimate is stopped or fails; with keep, its hand-levelled rows stay as they are)
        before = j["result"]
        kept = {r["n"]: r for r in before or [] if r.get("tweaked")} if data.get("keep") else {}
        # (which corrections: turn "deg", left-right "du", up-down "dv"; the others stay as they are in the chart)
        params = tuple(p for p in ("deg", "du", "dv") if p in (data.get("params") or ("deg", "du", "dv")))
        j.update(running=True, done=0, total=2 * len(items), result=None, error="", stop=False, version=version, applied=None)
        self.view._broadcast({"kind": "level", "running": True, "done": 0, "total": j["total"]})

        def work():
            import section_symmetry as sy
            last = [0.0]
            import time as _time

            def progress(done, total):
                j["done"] = done
                now = _time.monotonic()
                if now - last[0] > 0.3 or done == total:
                    last[0] = now
                    self.view._broadcast({"kind": "level", "running": True, "done": done, "total": total})
            try:
                result = sy.level_stack(items, progress, stop=lambda: j["stop"], fixed=anchors, params=params)
                if result is not None:
                    pivots = {it[0]: it[4] for it in items}
                    for r in result:
                        r["id"] = ids.get(r["n"], "")
                        r["pivot"] = [float(pivots[r["n"]][0]), float(pivots[r["n"]][1])]   # (frame u, v: the page's preview turns about it)
                    result = self._merge_level(before, result, params, kept)
                j.update(running=False, result=result if result is not None else before,
                         error="" if result is not None else "stopped")
            except Exception as e:
                j.update(running=False, result=before, error=f"{type(e).__name__}: {e}")
            with self._lock:
                self._keep_level()
            self.view._broadcast(dict(kind="level", **self._level_status()))
        threading.Thread(target=work, daemon=True, name="level-sections").start()
        return {"running": True}

    @staticmethod
    def _merge_level(before, new, params, kept):
        """A new estimate of some corrections (params) put into the chart there was: each row takes the new values of those,
        and keeps its others (and its pivot, which they turn about). Rows levelled by hand stay as they are when kept; rows
        not estimated (no picture) stay too."""
        sym = "deg" in params or "du" in params
        old = {r["n"]: r for r in before or []}
        merged = {}
        for r in new:
            b = old.get(r["n"])
            if b is None:
                row = dict(r)
                for p in ("deg", "du", "dv"):
                    if row.get(p) is None:
                        row[p] = 0.0
            else:
                row = dict(b, anchor=r["anchor"])
                if not (r["n"] in kept and not r["anchor"]):
                    for p in params:
                        row[p] = r[p]
            if sym:
                row.update(own_deg=r["own_deg"], own_du=r["own_du"], conf=r["conf"], flag=r["flag"], blank=False)
            merged[r["n"]] = row
        if not before:
            return list(merged.values())
        return [merged.get(b["n"], b) for b in before] + [r for n, r in merged.items() if n not in old]

    def _level_blank(self, query, data):
        """(server thread) No estimate yet: one of zeros for every section (the page's B opened), so that sections can be
        levelled by hand in the 2D view and applied, without estimating. An estimate there already is kept."""
        if self.editor is None:
            return {"error": "editing is not available here"}
        j = self._level
        with self._lock:
            if not j["running"] and not j["result"]:
                ed, rows = self.editor, []
                for sec in sorted(self.stack.sections, key=lambda s: s.index):
                    n = self.section_number(sec)
                    if sec.placeholder or n not in self.reg.sections:
                        continue
                    piv = ed._frame_point(n, ed.pivots.get(n, self.reg.sections[n].center), ed.view_frame(n))[:2]
                    rows.append({"n": n, "own_deg": None, "own_du": None, "conf": 0.0, "deg": 0.0, "du": 0.0, "dv": 0.0,
                                 "flag": False, "anchor": n in ed.anchors, "blank": True, "id": str(sec.frame),
                                 "pivot": [float(piv[0]), float(piv[1])]})
                if rows:
                    j.update(result=rows, error="")         # (not "applied": Undo of an Apply still brings that back)
                    self._keep_level()
        self.view._broadcast(dict(kind="level", **self._level_status()))
        return {"ok": True}

    def _level_cancel(self, query, data):
        self._level["stop"] = True
        return {"ok": True}

    def _transforms_info(self, query, data):
        return {"available": self.on_load_transforms is not None, "can_close": self.on_close_request is not None,
                "folder": self.transforms_folder.name if self.transforms_folder else "",
                "path": str(self.transforms_folder or ""), "pieces": pieces_out_of_date(self.stack, self.transforms_folder)}

    def _close_request(self, query, data):
        """(server thread) The page's Close: passed to the host (its window asks about unsaved edits, as its X does)."""
        if self.on_close_request is None:
            return {"available": False}
        self.on_close_request()
        return {"ok": True}

    def _transforms_load(self, query, data):
        """(server thread) The page's Load transforms button: the host asks for the folder (in its window) and reads it."""
        if self.on_load_transforms is None:
            return {"available": False}
        self.on_load_transforms()
        return {"ok": True}

    def use_registration(self, registration, folder, restore=False):
        """Other transforms for the same stack (read in full already): every section moves to its place in them, the
        atlas-aligned view's frame follows, and editing starts afresh on them. The pictures stay as they are."""
        with self._lock:
            self.reg = registration
            self.view.set_frame(frame_of_registration(registration))
            if self.editor is not None and self.editor._autosave_timer is not None:
                self.editor._autosave_timer.cancel()
                if self.editor.dirty:
                    self.editor._autosave()          # (asked about by the host already; one made at the last instant is offered again)
            self.start_editing(folder, self._on_saved, restore=restore)
            self._refresh()
        for listener in list(self.registration_listeners):
            try:
                listener(registration)
            except Exception as e:
                print(f"atlas_view3d: after new transforms: {type(e).__name__}: {e}", flush=True)
        with self.view._lock:
            frame = dict(self.view._scene["frame"])
        self.view._broadcast({"kind": "transforms", "folder": Path(folder).name, "path": str(folder), "frame": frame,
                              "pieces": pieces_out_of_date(self.stack, folder)})

    def edit(self, data):
        """(server thread) One edit from the page; the sections it moved are sent on; returns the editor's state."""
        n = None
        sid = data.get("id")
        if sid not in (None, ""):
            sec = next((s for s in self.stack.sections if str(s.frame) == str(sid)), None)
            n = self.section_number(sec) if sec is not None else None
        with self._lock:
            if data.get("op") == "level_tweak":
                # (the page's hand adjustments of sections' corrections, one or many (rows: [{id, deg, du, dv, tweaked}]):
                # not edits of the sections yet)
                # (every section, anchors too. The page counts what was taken ("ok") against what it sent ("sent") and says so
                # loudly if any was not.)
                j = self._level
                rows = {str(r.get("id")): r for r in j["result"] or []}      # (anchors too: Level adjusts each on its own)
                asked = data.get("rows") or ([dict(data, id=sid)] if sid not in (None, "") else [])
                done = 0
                for t in asked:
                    row = rows.get(str(t.get("id")))
                    if row is not None:
                        row.update(deg=float(t.get("deg", row["deg"])), du=float(t.get("du", row["du"])),
                                   dv=float(t.get("dv", row.get("dv", 0.0))), tweaked=bool(t.get("tweaked", True)))
                        done += 1
                if done:
                    self._keep_level()
                return {"ok": done, "sent": len(asked), "has_estimate": bool(j["result"])}
            if data.get("op") == "level":
                # (the estimate's corrections, as the page previews them: on top of the sections as they are now, turned
                # about where each pivot was when estimated. So edits made since, by hand or not, do not void it.)
                j = self._level
                if not j["result"]:
                    state = self.editor.state(n)
                    state["error"] = "There is no estimate to apply: Estimate first."
                    return state
                # (every row: the editor leaves the sections that are anchors now as they are)
                data = dict(data, corrections=[[r["n"], r["deg"], r["du"], r.get("dv", 0.0), r["pivot"][0], r["pivot"][1]]
                                               for r in j["result"]])
                applied, j["result"] = j["result"], None
            state = self.editor.apply(data, n) if data.get("op") != "state" else self.editor.state(n)
            j = self._level
            if data.get("op") == "level":                   # (kept: Undo of the Apply brings the estimate back, adjustments too)
                j["applied"] = (applied, self.editor.undo_count)
                self._keep_level()
            elif data.get("op") == "undo" and j.get("applied") and self.editor.undo_count < j["applied"][1]:
                untouched_blank = j["result"] and all(r.get("blank") and not r.get("tweaked") for r in j["result"])
                if (not j["result"] or untouched_blank) and not j["running"]:
                    j["result"] = j["applied"][0]
                    j["unapplied"] = j["applied"]           # (Redo applies it again)
                    self._keep_level()
                    self.view._broadcast(dict(kind="level", **self._level_status()))
                j["applied"] = None
            elif data.get("op") == "redo" and j.get("unapplied") and self.editor.undo_count == j["unapplied"][1]:
                # (the Apply redone: its corrections are in the sections again, so the estimate goes, as after Apply)
                if not j["running"]:
                    j["applied"], j["result"] = j["unapplied"], None
                    self._keep_level()
                    self.view._broadcast(dict(kind="level", **self._level_status()))
                j["unapplied"] = None
            elif data.get("op") not in ("undo", "redo", "state", "save", "save_check", "discard"):
                j["unapplied"] = None                       # (a new edit: Redo is gone, the Apply with it)
            self.refresh()
            state["level_current"] = bool(self._level["result"])      # (an estimate is waiting to be applied)
        # (the page knows sections by their id: the anchors' ids and numbers, for its anchor list)
        ids = {self.section_number(s): str(s.frame) for s in self.stack.sections}       # (the page's ids are strings)
        for key in ("next_undo", "next_redo"):          # (where Undo and Redo are to be shown: edit.js)
            if state.get(key):
                state[key]["id"] = ids.get(state[key]["number"])
        state["anchor_ids"] = [[a, ids[a]] for a in state.get("anchors", []) if a in ids]
        det = getattr(self, "detector", None)
        if det is not None:                             # (a file its cells were exported to may be out of date now)
            det.sections_moved()
        return state

    def refresh(self):
        """Send the matrices of sections that moved since last sent (call from the aligner after any edit)."""
        with self._lock:
            self._refresh()

    def _refresh(self):
        changed = {}
        for sec in self.stack.sections:
            key = str(sec.frame)
            if key not in self._sent:
                continue
            parts = self._parts(sec)
            if parts is None:
                continue
            M = self._matrix(sec, parts)
            if not np.allclose(M, self._sent[key], atol=1e-6):
                changed[key] = M
                self._sent[key] = M
        if changed:
            self.view.set_matrices(changed)
        # (pieces moved in Step 4: those sections' pictures made again, a moment after the last change, off this thread)
        import neuroinfo_stack as ns
        keys = self.__dict__.setdefault("_pieces_sent", {})
        redo = []
        for sec in self.stack.sections:
            k = ns.pieces_key(sec.pieces)
            if keys.get(sec.frame, ()) != k and (sec.pieces or sec.frame in keys):
                keys[sec.frame] = k
                if str(sec.frame) in self._sent:
                    redo.append(sec)
        if redo:
            pending = self.__dict__.setdefault("_pieces_redo", {})
            pending.update({s.frame: s for s in redo})
            old = getattr(self, "_pieces_timer", None)
            if old is not None:
                old.cancel()
            self._pieces_timer = threading.Timer(0.4, self._redo_pieces)
            self._pieces_timer.daemon = True
            self._pieces_timer.start()

    def _redo_pieces(self):
        with self._lock:
            secs = list(self.__dict__.get("_pieces_redo", {}).values())
            self._pieces_redo = {}
        try:
            self.add(secs)
        except Exception:
            pass

    def select(self, sec):
        self.view.select(None if sec is None else sec.frame)

    def _picked(self, section_id):
        if self.on_select is not None and section_id is not None:
            self.on_select(int(section_id))

    def mismatch(self):
        """Why NeuroInfo's transforms may not fit this stack (empty if nothing is seen)."""
        problems = []
        n_reg, n_sec = len(self.reg.sections), len(self.stack.sections)
        if n_reg != n_sec:
            problems.append(f"the transforms are for {n_reg} sections, the stack has {n_sec}")
        if self.stack.reordered:
            problems.append("sections were moved or deleted since the JPX was opened")
        return problems

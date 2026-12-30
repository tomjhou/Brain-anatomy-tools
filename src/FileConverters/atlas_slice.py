"""The atlas cut along a section's plane: for the 2D view of step 6 (atlas_view3d). A section's 4x4 matrix takes its
texture square (s, t in 0..1) to atlas um; sampling the 25 um CCF annotation there gives the regions the section should
show, drawn as their borders (and optionally filled) over its picture, and named under the pointer.

Labels: the ABC atlas's annotation_25.nii.gz holds parcellation indices (not Allen structure ids); their names, at three
levels (division, structure, substructure), are the ABC's parcellation_to_parcellation_term_membership_{acronym,name}.csv
beside it in the download (metadata/Allen-CCF-2020/<version>/views). NeuroInfo's atlases (and custom ones with an
Allen-style ontology .csv) hold Allen structure ids instead: their levels come from the ontology's st_level (division: the
level-5 ancestor, as Isocortex or TH; structure: the deepest at level 8 or above, as MOp or VTA; substructure: the region
itself, as MOp1), and their ids are renumbered 1, 2, ... (they go past 16 bits; the page's volume is 16-bit)."""
import csv
import threading
from pathlib import Path

import numpy as np

import atlas_view3d as v3

LEVELS = ("division", "structure", "substructure")
CUT_MAX_PX = 900                   # longest side of a cut (the 2D view's overlay)
BORDER_RGBA = (255, 255, 255, 230)
OUTSIDE_RGBA = (91, 155, 255, 255)    # the brain's own outline: blue, or on an anchor section orange (as gpucut.js)
OUTSIDE_ANCHOR_RGBA = (255, 214, 102, 255)
SHADE_RGBA = (219, 227, 245, 70)      # Fill: the brain tinted, all but the ventricles (as atlas_page/js/gpucut.js)
# the same for brightfield sections (a light background): the page's Outlines "Dark" (atlas_page/js/tone.js; user, 2026-12-08)
BORDER_DARK_RGBA = (20, 20, 20, 230)
OUTSIDE_DARK_RGBA = (30, 95, 210, 255)
OUTSIDE_ANCHOR_DARK_RGBA = (190, 90, 0, 255)
SHADE_DARK_RGBA = (70, 85, 120, 70)
VENTRICLE_DIVISIONS = ("VL", "V3", "V4", "AQ", "c")

_lock = threading.Lock()
_atlas = None


class Atlas:
    """The annotation volume [AP, DV, ML] at 25 um, and the names of its labels."""

    def __init__(self, annotation_path=None, ontology_path=None):
        if annotation_path is None:
            annotation_path, ontology_path = v3.atlas_files()
        path = Path(annotation_path or "")
        if not path.is_file():
            raise FileNotFoundError(v3.no_atlas_text())
        labels = v3.read_ccf_labels(path)
        self.names = {}                      # index -> {level: (acronym, name)}
        if ontology_path:                    # (Allen structure ids: renumbered, and named from the ontology)
            ids = np.unique(labels)
            if ids[0] != 0:                  # (0: outside the brain, kept as 0)
                ids = np.concatenate([[0], ids])
            if len(ids) > 65535:
                raise ValueError(f"{path.name}: {len(ids)} regions; at most 65535 can be shown")
            labels = np.searchsorted(ids, labels).astype(np.uint16)
            self.names = self._ontology_names(Path(ontology_path), ids)
        self.labels = np.ascontiguousarray(labels)
        self.shape = np.array(self.labels.shape)
        n = int(self.labels.max()) + 1
        views = None if ontology_path else self._views_folder(path)
        if views is not None:
            acr = self._read(views / "parcellation_to_parcellation_term_membership_acronym.csv")
            full = self._read(views / "parcellation_to_parcellation_term_membership_name.csv")
            for idx, row in acr.items():
                f = full.get(idx, row)
                self.names[idx] = {lv: (row.get(lv, ""), f.get(lv, "")) for lv in LEVELS}
        # per level: label -> small integer code of its region at that level (borders are where the code changes)
        self.codes = {}
        for lv in LEVELS:
            lut = np.zeros(max(n, max(self.names, default=0) + 1), np.int32)
            keys = {}
            for idx, nm in self.names.items():
                if idx == 0 or nm[lv][0] in ("", "unassigned"):
                    continue
                lut[idx] = keys.setdefault(nm[lv][0], len(keys) + 1)
            if not self.names:          # (no names: every label is its own region)
                lut = np.arange(lut.size, dtype=np.int32)
            self.codes[lv] = lut
        self.tissue = np.zeros(self.codes["division"].size, bool)      # label -> brain tissue (not ventricle, not outside)
        for idx, nm in self.names.items():
            if 0 < idx < self.tissue.size and nm["division"][0] not in VENTRICLE_DIVISIONS:
                self.tissue[idx] = True
        self.path = path
        self.ontology = Path(ontology_path) if ontology_path else None
        self._gpu = None
        self._gpu_lock = threading.Lock()

    def gpu_payload(self):
        """(header dict, gzip bytes) for the page's own drawing of cuts (WebGL, atlas_page/js/gpucut.js): the volume cropped to the
        brain, uint16 little-endian, x = left-right fastest, then dorsal-ventral, then anterior-posterior (its own [AP, DV, ML]
        order, as a WebGL 3D texture wants it); the header gives its size, where it starts (voxels), each label's region code
        at every level, and the names. Made once and cached on disk (compressing takes some seconds)."""
        import gzip
        import hashlib
        import json
        with self._gpu_lock:
            if self._gpu is not None:
                return self._gpu
            st = self.path.stat()
            onto = ""
            if self.ontology is not None:
                ot = self.ontology.stat()
                onto = f"{str(self.ontology).lower()}|{ot.st_size}|{ot.st_mtime_ns}"
            key = hashlib.sha1(f"labels|{str(self.path).lower()}|{st.st_size}|{st.st_mtime_ns}|{onto}|v2".encode()).hexdigest()[:16]
            cache = v3.CACHE_DIR / f"labels_{key}"
            bin_path, json_path = cache.with_suffix(".bin.gz"), cache.with_suffix(".json")
            if bin_path.is_file() and json_path.is_file():
                try:
                    self._gpu = (json.loads(json_path.read_text(encoding="utf-8")), bin_path.read_bytes())
                    return self._gpu
                except (OSError, ValueError):
                    pass
            inside = self.labels > 0
            ranges = []
            for axis in range(3):                                      # (the brain's extent along AP, DV, ML)
                hit = np.flatnonzero(inside.any(axis=tuple(a for a in range(3) if a != axis)))
                ranges.append((int(hit[0]), int(hit[-1]) + 1))
            del inside
            (a0, a1), (d0, d1), (m0, m1) = ranges
            crop = np.ascontiguousarray(self.labels[a0:a1, d0:d1, m0:m1].astype("<u2"))
            data = gzip.compress(crop.tobytes(), compresslevel=4)
            n = max(int(self.labels.max()) + 1, max((lut.size for lut in self.codes.values()), default=0))
            header = {"dims": [m1 - m0, d1 - d0, a1 - a0], "origin": [m0, d0, a0], "voxel_um": v3.CCF_VOXEL_UM,
                      "levels": list(LEVELS), "labels": n,
                      "codes": [np.pad(self.codes[lv], (0, n - self.codes[lv].size)).astype(int).tolist() for lv in LEVELS],
                      "names": {str(i): [list(nm[lv]) for lv in LEVELS] for i, nm in self.names.items()}}
            try:
                v3.CACHE_DIR.mkdir(parents=True, exist_ok=True)
                bin_path.write_bytes(data)
                json_path.write_text(json.dumps(header), encoding="utf-8")
            except OSError:
                pass
            self._gpu = (header, data)
            return self._gpu

    @staticmethod
    def _views_folder(annotation_path):
        # .../image_volumes/Allen-CCF-2020/<version>/annotation_25.nii.gz -> .../metadata/Allen-CCF-2020/*/views
        try:
            root = annotation_path.parents[3]
            found = sorted((root / "metadata" / "Allen-CCF-2020").glob("*/views"))
            return found[-1] if found else None
        except IndexError:
            return None

    @staticmethod
    def _ontology_names(path, ids):
        """{new index: {level: (acronym, name)}} for the Allen structure ids `ids` (index i is ids[i]), from an Allen-style
        ontology .csv (id, name, acronym, st_level, parent_structure_id). Ventricles (under VS) take their own structure as
        their division too, as the ABC's tables do, so that Fill leaves them empty."""
        rows = {}
        try:
            with open(path, encoding="utf-8-sig", errors="replace", newline="") as f:
                for r in csv.DictReader(f):
                    try:
                        rows[int(r["id"])] = r
                    except (KeyError, ValueError, TypeError):
                        pass
        except OSError:
            return {}

        def level(r):
            try:
                return int(r.get("st_level") or -1)
            except ValueError:
                return -1

        def chain(i):                        # (the region, then its parents up to the root)
            out, seen = [], set()
            while i in rows and i not in seen:
                seen.add(i)
                out.append(rows[i])
                try:
                    i = int(rows[i].get("parent_structure_id") or rows[i].get("parent_id") or -1)
                except ValueError:
                    break
            return out

        names = {}
        for idx, sid in enumerate(ids):
            sid = int(sid)
            if idx == 0 or sid not in rows:
                continue
            c = chain(sid)
            pick = lambda r: (r.get("acronym", "").strip(), r.get("name", "").strip())
            ventricle = any(r.get("acronym", "").strip() == "VS" for r in c)
            structure = next((r for r in c if 5 < level(r) <= 8), None)
            division = next((r for r in c if 0 < level(r) <= 5), None)
            whole = next((r for r in c if r.get("acronym", "").strip() in ("CB", "fiber tracts")), None)
            if whole is not None:            # (one division each, as the ABC has them: not cerebellar cortex / nuclei, or each tract)
                division = whole
            if ventricle:
                division = structure or c[0]
            structure = structure or division or c[0]
            division = division or structure
            names[idx] = {"division": pick(division), "structure": pick(structure), "substructure": pick(c[0])}
        return names

    @staticmethod
    def _read(path):
        try:
            with open(path, encoding="utf-8", newline="") as f:
                return {int(r["parcellation_index"]): r for r in csv.DictReader(f)}
        except (OSError, ValueError, KeyError):
            return {}

    def sample(self, matrix, width, height):
        """Labels (height x width) at the centres of a width x height grid over the texture square under `matrix`."""
        M = np.asarray(matrix, float).reshape(4, 4)
        s = (np.arange(width) + 0.5) / width
        t = (np.arange(height) + 0.5) / height
        P = M[:3, 3] + s[None, :, None] * M[:3, 0] + t[:, None, None] * M[:3, 1]      # (h, w, 3) atlas um (ML, DV, AP)
        idx = np.floor(P[..., ::-1] / v3.CCF_VOXEL_UM).astype(np.int64)               # -> [AP, DV, ML]
        inside = np.all((idx >= 0) & (idx < self.shape), axis=-1)
        out = np.zeros((height, width), self.labels.dtype)
        i = idx[inside]
        out[inside] = self.labels[i[:, 0], i[:, 1], i[:, 2]]
        return out

    def overlay_png(self, matrix, aspect, level="structure", fill=False, max_px=CUT_MAX_PX, scale=1.0, boost=0.0, dark=False,
                    anchor=False):
        """PNG (RGBA) of the regions' borders over the texture square; `aspect` = its height / width. Fill: the brain
        tinted in one shade, all but the ventricles; level "off": nothing. boost > 0 (the page's Opacity slider past its
        starting value): every drawn pixel's alpha a becomes mix(a * scale, 255, boost), as the page's own drawing does.
        dark: dark borders, for brightfield sections (the *_DARK_RGBA colours). anchor: the
        section is one (its brain outline orange)."""
        import cv2
        w, h = (max_px, max(1, round(max_px * aspect))) if aspect <= 1 else (max(1, round(max_px / aspect)), max_px)
        lab = self.sample(matrix, w, h)
        rgba = np.zeros((h, w, 4), np.uint8)
        if level == "off":
            ok, data = cv2.imencode(".png", rgba)
            return data.tobytes()
        if level == "division_shaded":         # (an older page's name for Divisions with Fill)
            level, fill = "division", True
        if fill:                               # (without names the ventricles are not known: the whole brain tinted)
            rgba[self.tissue[lab] if self.names else lab > 0] = SHADE_DARK_RGBA if dark else SHADE_RGBA
        code = self.codes.get(level, self.codes["structure"])[lab]
        edge = np.zeros((h, w), bool)
        edge[:, 1:] |= code[:, 1:] != code[:, :-1]
        edge[1:, :] |= code[1:, :] != code[:-1, :]
        brain = lab > 0
        rim = np.zeros((h, w), bool)
        rim[:, 1:] |= brain[:, 1:] != brain[:, :-1]
        rim[1:, :] |= brain[1:, :] != brain[:-1, :]
        rgba[edge] = BORDER_DARK_RGBA if dark else BORDER_RGBA
        rim = cv2.dilate(rim.astype(np.uint8), np.ones((2, 2), np.uint8)) > 0
        rgba[rim] = ((OUTSIDE_ANCHOR_DARK_RGBA if dark else OUTSIDE_ANCHOR_RGBA) if anchor else
                     OUTSIDE_DARK_RGBA if dark else OUTSIDE_RGBA)
        boost = min(max(boost, 0.0), 1.0)
        if boost > 0:
            a = rgba[..., 3].astype(np.float32)
            drawn = a > 0
            a[drawn] = a[drawn] * min(max(scale, 0.0), 1.0) * (1 - boost) + 255 * boost
            rgba[..., 3] = np.round(a).astype(np.uint8)
        ok, data = cv2.imencode(".png", cv2.cvtColor(rgba, cv2.COLOR_RGBA2BGRA))
        return data.tobytes()

    def region_at(self, matrix, s, t):
        """{'atlas': [x, y, z] um, 'levels': {level: [acronym, name]}} of the texture point (s, t)."""
        M = np.asarray(matrix, float).reshape(4, 4)
        p = M[:3, 3] + s * M[:3, 0] + t * M[:3, 1]
        idx = np.floor(p[::-1] / v3.CCF_VOXEL_UM).astype(int)
        label = int(self.labels[tuple(idx)]) if np.all((idx >= 0) & (idx < self.shape)) else 0
        names = self.names.get(label)
        return {"atlas": [round(float(v)) for v in p], "label": label,
                "levels": {lv: list(names[lv]) for lv in LEVELS} if names and label else {}}


# ---- the atlas-aligned 2D view: one plane frame for every section -------------------------------------------------
# The 2D view's "aligned to the atlas" mode holds the atlas still and moves each picture into it. All sections are drawn in
# one 2D frame: a plane through the atlas whose normal is the mean of the sections' normals, with u along left-right
# (the atlas x projected onto that plane) and v along dorsal-ventral (pointing down, as the atlas y does), both in um.
#
# A section's place in that frame: its plane's points, written in (u, v, w), are an affine function of its texture
# (s, t); the (u, v) part is a 2D affine map, the picture's transform. NeuroInfo's sections share one tilt, so their planes
# are parallel to the frame and that map is exact. If tilts ever differ between sections, each plane makes a small angle
# with the frame: the picture is then shown as seen straight along the frame's normal (shortened by the cosine of that
# angle, 0.4 % at 5 degrees), and its atlas cut is still sampled on the section's OWN plane (window_matrix below goes from
# (u, v) to the point of the section's plane with those coordinates, along the normal), so the borders always belong to
# where the section really is.

def plane_frame(normals):
    """4x4 P: atlas um -> (u, v, w) um, for planes with these normals ((N, 3), any signs)."""
    n = np.asarray(normals, float).reshape(-1, 3)
    n = n * np.sign(n[:, 2:3] + (n[:, 2:3] == 0))           # (all pointing posterior, +z, before averaging)
    n = n.sum(axis=0)
    n = n / np.linalg.norm(n)
    u = np.array([1.0, 0, 0]) - n[0] * n                       # (left-right, in the plane)
    u /= np.linalg.norm(u)
    v = np.cross(n, u)                                         # (n ~ +z, u ~ +x: v ~ +y, ventral)
    P = np.eye(4)
    P[0, :3], P[1, :3], P[2, :3] = u, v, n
    return P


def plane_affine(M, P):
    """3x3 (2D homogeneous): texture (s, t) -> frame (u, v), for the section placed by M (texture -> atlas)."""
    A = np.asarray(P, float).reshape(4, 4) @ np.asarray(M, float).reshape(4, 4)
    return np.array([[A[0, 0], A[0, 1], A[0, 3]], [A[1, 0], A[1, 1], A[1, 3]], [0, 0, 1.0]])


def window_matrix(M, P, box):
    """4x4: the unit square of the frame window box = (u0, v0, u1, v1) -> atlas um, ON the section's plane (texture
    coordinates from the inverse of plane_affine, then the section's own matrix): sampling it gives the section's cut in
    the fixed window of the atlas-aligned view."""
    M = np.asarray(M, float).reshape(4, 4)
    u0, v0, u1, v1 = box
    to_uv = np.array([[u1 - u0, 0, u0], [0, v1 - v0, v0], [0, 0, 1.0]])
    st = np.linalg.inv(plane_affine(M, P)) @ to_uv              # window unit -> texture (s, t)
    G = np.zeros((4, 4))
    G[:2, :2], G[:2, 3], G[3, 3] = st[:2, :2], st[:2, 2], 1.0
    return M @ G


def forget():
    """The atlas is read again when next needed (another one was chosen in Settings)."""
    global _atlas
    with _lock:
        _atlas = None


def atlas():
    """The shared Atlas, read on first use (a few seconds); raises FileNotFoundError without the volume."""
    global _atlas
    with _lock:
        if _atlas is None:
            _atlas = Atlas()
        return _atlas

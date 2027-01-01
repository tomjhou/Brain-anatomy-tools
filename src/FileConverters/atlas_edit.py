"""Editing the atlas registration (NeuroInfo's stage 2) from step 6's page. Python owns the numbers: the page sends each
edit (a drag step, a slider value) and gets the new state back; the moved sections reach both views through the page's
usual live updates (StackInAtlas.refresh). Only the registration changes, never the JPX: what is saved is a new folder of
NeuroInfo's per-section ITK files, '<stack>_edited_transforms' beside the JPX, for NeuroInfo to import.

The model (atlas_alignment): atlas = F * (Rtilt * S * (Rz * (e - c) + t) + c) + f.

Shared by all sections (each file holds its own copy; they are set together):
  altitude, azimuth   the cutting angle: Rtilt = versor(vx, vy, 0) with vx = sin(-altitude / 2), vy = sin(-azimuth / 2)
                      (NeuroInfo's summary.csv values: G3 2.049 and 0.365 degrees)
  scale_x, scale_y    S, left-right and dorsal-ventral (%)
  ap_shift            all sections moved along anterior-posterior (um, from NeuroInfo's registration)
  spacing             the distance between sections (um); the middle section stays where it is (with one anchor: from it;
                      with two or more, the anchors decide: see Anchors)
The last two have no field of their own in NeuroInfo's files: they are written into each section's t_z (its shift
along the stack axis, in experiment um, before the scale), so the files carry them exactly.

Per section: its rotation in its own plane (Rz) and its shift (t_x, t_y). Moving a section by (du, dv) in the 2D view's
plane frame solves for the t that does it; rotating keeps the section's centre (its pivot) where it is.

Anchors (Step 7): sections marked as anchors set a baseline for the rest. A section's in-plane place is (theta, q): its rotation,
and q = t + (I - Rz)(p - c), where its pivot p goes, which a turn about the pivot leaves as it is. The baseline at section n is
(theta, q) interpolated in a straight line between the anchors on either side (beyond the first or last anchor: that anchor's).
Every section is its baseline plus its own offset, which is never stored: it is what the files say minus the baseline.
  - Moving or turning an anchor moves the baseline, so the sections up to the next anchors on either side follow it, fading to
    nothing at those anchors; each keeps its own offset. Editing any other section changes only its offset.
  - After a change of the scale, and with "Anchors hold" on (the default) of the cutting angle (which turn and stretch the stack about its
    centre, so sections far from it move most), each anchor is put back where it was in the 2D view's plane frame and along
    AP, and the sections between follow as above.
  - Along AP (the page's stage B owns it once there are anchors): each anchor has its own place (its AP position, um from the
    atlas's front); the sections between two anchors are spaced evenly between them, and those beyond the first and last
    anchor go on at the spacing of the two nearest anchors (one anchor only: at the spacing setting, from it). Without
    anchors, the spacing is about the middle section. Positions are along the stack (section z + t_z), so this holds whatever
    the loaded files' t_z were. Making a section an anchor moves nothing; removing one respaces the sections around it.
    (_depth)
  - Choose anchors automatically (default_anchors): the sections at 1/6, 1/2 and 5/6 of the stack (fewer than 8 sections:
    1/4 and 3/4), so that no section is more than about a sixth (a quarter) of the stack from one. Clear anchors drops them
    all: the AP spacing goes back to even at the spacing setting about the middle section (_clear_to_uniform), in-plane
    nothing moves. There are no anchors until one of
    these, or a section's own Anchor button, makes some (a stack saved with anchors has them when it is opened).
  - Level the sections adjusts each section on its own, anchors too: nothing is carried along (_level; the page's moves
    with "alone" while leveling is open, or with an anchor's Adjust alone on).
  - Per-anchor scale: each anchor has its own size factor, left-right and dorsal-ventral (anchor_scale, 1 = the scale
    setting). A section's scale is the scale setting times a factor taken in a straight line between the anchors either
    side of it (beyond the first or last anchor: that anchor's). Changing an anchor's factor resizes the sections whose
    factor changes about their own centres (each stays where it is in the 2D view). A new anchor takes the factor it has
    there (nothing changes); without a removed one, the sections around it follow the anchors left; Clear anchors puts
    every section back at the scale setting. Saved in ANCHOR_FILE ("scale") and with unsaved edits.
  - Per-anchor cutting angle: the same, for the angle: each anchor has its own altitude and azimuth, as offsets from the
    cutting angle setting (anchor_angle, degrees; 0 = the setting), and a section's angle is the setting plus an offset
    taken in a straight line between the anchors either side of it. A section whose angle changes turns about its own
    centre (it stays where it is in the 2D view; an anchor stays where it is along AP too). Sections at different angles
    are no longer parallel: where two neighbours' planes meet inside the sections, they cross (crossing(): the page shows
    the Cutting angle sliders red). Saved in ANCHOR_FILE ("angle") and with unsaved edits; each section's file holds its
    own angle, as it always has (NeuroInfo itself sets one angle for all).
What is saved is still NeuroInfo's files, each with its section's whole values, so NeuroInfo reads them as before; the anchors
are listed in ANCHOR_FILE in the same folder (NeuroInfo leaves other files alone).

Undo: a snapshot before each gesture (a whole drag is one) or each typed value. Work in progress is saved every second
or so to the picture cache (atlas_edits_<key>.json) and offered back when the stack is opened again with the same
transforms; saving the transforms removes it. Save writes the cells found beside them too (<name>_points.csv: detect_session.save_prepare). Closing with edits not saved asks (atlas_step5.ok_to_leave_edits), and so does loading other transforms: save
them or discard them (discard_edits removes the file). So a file is left only by a crash (or a program ended some other way), or
when Step 6 is closed by an export or a changed project: it is offered back, on the page (Restore them / Discard), never put back
by itself (user, 2026-12-08), except one marked "kept" by Keep for later, a choice at the close until 2026-12-30. Edits offered back but not restored (yet) are moved aside to
atlas_edits_<key>_earlier.json before this session's own are kept, so working on without restoring never writes over
them; unsaved_edits() lists them all, for the transforms chooser to point at (the page doesn't: only the loaded transforms' edits)."""
import copy
import hashlib
import os
import json
import math
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import numpy as np

import atlas_alignment as aa

UNDO_MAX = 200
SUFFIX = "_transforms"          # (a saved folder's name ends so: atlas_view3d.find_transform_folders looks for such folders)
BAD_NAME_CHARS = set('\\/:*?"<>|')


def points_path(folder):
    """The cells' _points.csv that goes with a transforms folder (transform_chooser.points_file_of)."""
    folder = Path(folder)
    return folder.with_name(folder.name[:-len(SUFFIX)] + "_points.csv")


def saved_folders():
    """The folders Step 6 has saved transforms into (on this computer), as normalized paths: they may be written over again,
    unlike NeuroInfo's own. Kept in the aligner's settings."""
    try:
        import jpx_aligner as ja
        known = ja.load_settings().get("atlas_saved_folders", [])
        return {os.path.normcase(os.path.abspath(p)) for p in known if isinstance(p, str)}
    except Exception:
        return set()


def _add_saved_folder(folder):
    try:
        import jpx_aligner as ja
        known = [p for p in ja.load_settings().get("atlas_saved_folders", []) if isinstance(p, str)]
        if os.path.normcase(os.path.abspath(folder)) not in {os.path.normcase(os.path.abspath(p)) for p in known}:
            ja.save_settings(atlas_saved_folders=known + [str(folder)])
    except Exception:
        pass


def is_ours(folder):
    """Whether a transforms folder was saved from Step 6 (the default name, or one it saved under another name)."""
    folder = Path(folder)
    return folder.name.lower().endswith("_edited" + SUFFIX) or os.path.normcase(os.path.abspath(folder)) in saved_folders()
AUTOSAVE_DELAY_S = 1.0
GLOBAL_KEYS = ("altitude", "azimuth", "scale_x", "scale_y", "ap_shift", "spacing")
ANGLE_KEYS = ("altitude", "azimuth")          # (the anchors keep their places through these with "anchors hold" on)
SCALE_KEYS = ("scale_x", "scale_y")           # (and through these always; user, 2026-12-30)
ANCHOR_FILE = "step6_anchors.json"
ATLAS_AP_UM = 13200.0          # (the CCF's length front to back: Move all along AP's range covers it)
ANGLE_OFFSET_MAX = 20.0         # (an anchor's cutting angle: at most this many degrees from the setting)
CROSS_HALF_UM = 3000.0          # (crossing(): a section's half width where its extent isn't known)


def read_anchor_file(folder, stack_name=""):
    """(anchor section numbers, anchors hold) saved with a transforms folder, or ([], True) if there are none."""
    try:
        doc = json.loads((Path(folder) / ANCHOR_FILE).read_text(encoding="utf-8"))
        if stack_name and doc.get("stack") not in (None, "", stack_name):
            return [], True
        return sorted({int(n) for n in doc.get("anchors", [])}), bool(doc.get("anchors_hold", True))
    except (OSError, ValueError, TypeError, AttributeError):
        return [], True


def _read_anchor_pairs(folder, key, stack_name):
    try:
        doc = json.loads((Path(folder) / ANCHOR_FILE).read_text(encoding="utf-8"))
        if stack_name and doc.get("stack") not in (None, "", stack_name):
            return {}
        return {int(n): [float(v[0]), float(v[1])] for n, v in (doc.get(key) or {}).items()}
    except (OSError, ValueError, TypeError, AttributeError, IndexError):
        return {}


def read_anchor_scales(folder, stack_name=""):
    """{anchor number: [x factor, y factor]} saved with a transforms folder (per-anchor scale), or {} if there are none."""
    return _read_anchor_pairs(folder, "scale", stack_name)


def read_anchor_angles(folder, stack_name=""):
    """{anchor number: [altitude, azimuth offset, degrees]} saved with a transforms folder (per-anchor cutting angle), or {}."""
    return _read_anchor_pairs(folder, "angle", stack_name)


AUTO_FRACTIONS = (1 / 6, 1 / 2, 5 / 6)       # (three anchors: no section is more than ~1/6 of the stack from one)
AUTO_FRACTIONS_FEW = (1 / 4, 3 / 4)          # (fewer than AUTO_FEW sections: two, no section more than ~1/4 from one)
AUTO_FEW = 8


def default_anchors(numbers):
    """Choose anchors automatically: the sections at 1/6, 1/2 and 5/6 along the stack (front to back), so that no
    section is more than about a sixth of the stack from an anchor; with fewer than AUTO_FEW sections, at 1/4 and 3/4."""
    numbers = sorted(numbers)
    if not numbers:
        return []
    fractions = AUTO_FRACTIONS if len(numbers) >= AUTO_FEW else AUTO_FRACTIONS_FEW
    last = len(numbers) - 1

    def place(f):                    # (halves rounded toward the nearer end, the back ones mirroring the front: symmetric)
        if f <= 0.5:
            return int(math.ceil(f * last - 0.5))
        return last - int(math.ceil((1 - f) * last - 0.5))
    return sorted({numbers[place(f)] for f in fractions})


def _autosave_files(cache_dir):
    return sorted(Path(cache_dir).glob("atlas_edits_*.json"))


def autosave_key(jpx_path, base_folder):
    """The autosave files' key for edits of a JPX made on a transforms folder: the same however the paths are written ("G:/x" or
    "G:\\x", either case). (For the usual absolute backslash paths it is the key used before it was normalized.)"""
    norm = lambda p: os.path.normcase(os.path.abspath(str(p))) if p else ""
    return hashlib.sha1(f"{norm(jpx_path)}|{norm(base_folder)}".encode()).hexdigest()[:16]


def unsaved_edits(jpx_path, cache_dir):
    """{normalized transforms folder: (folder, "YYYY-MM-DD HH:MM")}: the unsaved atlas edits kept on this computer for this
    JPX, by the transforms folder they were made on (the newest, where there are two)."""
    out = {}
    jpx = os.path.normcase(os.path.abspath(str(jpx_path)))
    for p in _autosave_files(cache_dir):
        try:
            doc = json.loads(p.read_text(encoding="utf-8"))
            if os.path.normcase(os.path.abspath(doc["jpx"])) != jpx:
                continue
            key, when = os.path.normcase(os.path.abspath(doc["base"])), str(doc.get("time", ""))
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if key not in out or when > out[key][1]:
            out[key] = (doc["base"], when)
    return out


def _copy(st):
    return replace(st, flip=st.flip.copy(), flip_offset=st.flip_offset.copy(), flip_center=st.flip_center.copy(),
                   versor=st.versor.copy(), shift=st.shift.copy(), scale=st.scale.copy(), center=st.center.copy())


def _rot_z(theta):
    c, s = math.cos(theta), math.sin(theta)
    return np.array([[c, -s, 0], [s, c, 0], [0, 0, 1.0]])


STEP_WORDS = {"move": "move", "rotate": "turn", "set_section": "rotation or shift", "reset_section": "reset", "anchor_ap": "place along AP",
              "anchor_scale": "scale", "anchor_angle": "cutting angle"}
STEP_WORDS_ALL = {"reset_all": "reset of every section", "level": "leveling of the sections",
                  "auto_anchors": "automatic anchors", "clear_anchors": "clearing of the anchors"}
CHECKBOX_WORDS = {"anchors_hold": "Anchors hold position", "anchors_same_scale": "Same scale for all anchors",
                  "anchors_same_angle": "Same cutting angle for all anchors"}         # (B's checkboxes: op {on})
GLOBAL_WORDS = {"altitude": "cutting angle, up-down", "azimuth": "cutting angle, left-right", "scale_x": "scale left-right",
                "scale_y": "scale dorsal-ventral", "ap_shift": "move of all along AP", "spacing": "section spacing"}


class RegistrationEditor:
    """Edits `reg` (an atlas_alignment.Registration) in place. `pivots` {section number: experiment um (x, y, z)}: each
    section's centre (it stays put when the section is rotated). `frame` (4x4, atlas -> u, v, w): the 2D view's plane frame,
    in which moves arrive. `key`: what the autosave belongs to (the JPX and the folder the transforms came from).
    `extents` {section number: (x0, y0, x1, y1) experiment um}: what each section covers (for crossing(); without one,
    CROSS_HALF_UM about its centre)."""

    def __init__(self, reg, pivots, frame, jpx_path, base_folder, cache_dir, on_saved=None, extents=None):
        self.reg = reg
        self.extents = dict(extents or {})
        self.original = {n: _copy(s) for n, s in reg.sections.items()}
        self.pivots = pivots
        self.frame = np.asarray(frame, float).reshape(4, 4)
        self.jpx_path, self.base_folder = str(jpx_path), str(base_folder)
        self.on_saved = on_saved
        self.lock = threading.RLock()
        self.tz0 = {n: float(s.shift[2]) for n, s in reg.sections.items()}
        self.spacing0 = abs(reg.z_spacing_um) or 50.0
        self.ap_shift, self.spacing = 0.0, self.spacing0
        numbers = sorted(reg.sections)
        self.middle = numbers[len(numbers) // 2] if numbers else 1
        anchors, self.anchors_hold = read_anchor_file(base_folder, reg.stack_name)
        self.anchors = [n for n in anchors if n in reg.sections]
        self.anchor_depth = {a: 0.0 for a in self.anchors}     # (each anchor's t_z from the loaded files': see _depth)
        known = read_anchor_scales(base_folder, reg.stack_name)
        self.anchor_scale = {a: np.array(known.get(a, [1.0, 1.0]), float) for a in self.anchors}   # (per-anchor size factor)
        mid = reg.sections[self.middle] if self.middle in reg.sections else None    # (the scale setting: the middle's, less its factor)
        self.scale_global = (np.asarray(mid.scale[:2], float) / self._scale_factor(self.middle) if mid is not None
                             else np.ones(2))
        known = read_anchor_angles(base_folder, reg.stack_name)
        self.anchor_angle = {a: np.array(known.get(a, [0.0, 0.0]), float) for a in self.anchors}   # (per-anchor angle offset)
        self.angle_global = (self._section_angles(self.middle) - self._angle_offset(self.middle) if mid is not None
                             else np.zeros(2))       # (the cutting angle setting: the middle's, less its offset)
        self.original_anchors, self.original_hold = list(self.anchors), self.anchors_hold
        self.same_scale = not self._differ(self.anchor_scale, 1.0)     # (B's checkboxes: one scale, one cutting angle for all anchors)
        self.same_angle = not self._differ(self.anchor_angle, 0.0)
        self.undo, self.gesture = [], None
        self.redo = []                 # (what Undo took back, newest last: Redo puts it back; any new edit forgets it)
        self.undo_count = 0            # (undo steps taken minus undone, never trimmed: the page orders its own Undo by it)
        self.dirty = False
        self.version = 0               # (counts changes: an estimate made on one state is not applied to another)
        self.saved_to = ""             # (the folder that holds them as they are: a Save, or an export of everything)
        self.save_folder = ""          # (where Save put them last: the name it offers again)
        self.saved_state = None        # (the sections, AP shift and spacing in saved_to: what dirty compares with; None: as loaded)
        self.cells = None              # (a function giving the session's DetectionSession, or None: Save writes its cells too)
        key = autosave_key(self.jpx_path, self.base_folder)
        self.autosave_path = Path(cache_dir) / f"atlas_edits_{key}.json"
        self.earlier_path = Path(cache_dir) / f"atlas_edits_{key}_earlier.json"
        self._autosave_timer = None
        self.pending_restore = ""      # (the time of the edits offered back, while they are; their file: restore_path)
        self.pending_kept = False      # (and whether they were kept on purpose: by Keep for later, a choice until 2026-12-30)
        self.final = None              # ("discarded": the session closed so; no autosave after that)
        self.auto_restored, self.auto_restored_undo = "", -1     # (restored by themselves at the start: when, and the undo count then)
        self.restore_path = None
        for p in (self.autosave_path, self.earlier_path):
            try:
                if p.is_file():
                    doc = json.loads(p.read_text(encoding="utf-8"))
                    self.pending_restore = doc.get("time", "") or "earlier"
                    self.pending_kept = bool(doc.get("kept", False))
                    self.restore_path = p
                    break
            except (OSError, ValueError):
                pass

    @staticmethod
    def _differ(pairs, same):
        """Whether any anchor's own scale factor (same = 1) or cutting angle offset (same = 0) differs from the setting."""
        return any(np.any(np.abs(np.asarray(v, float) - same) > 1e-8) for v in pairs.values())

    # ---- reading the numbers -------------------------------------------------------------------------------------
    def globals(self):
        return {"altitude": float(self.angle_global[0]), "azimuth": float(self.angle_global[1]),
                "scale_x": 100 * float(self.scale_global[0]), "scale_y": 100 * float(self.scale_global[1]),
                "ap_shift": self.ap_shift, "spacing": self.spacing, "ap_range": self.ap_shift_range()}

    def ap_shift_range(self):
        """[lo, hi] um: the Move all along AP values that put the middle section's centre anywhere from the atlas's front to
        its back (ATLAS_AP_UM), wherever the transforms placed the stack."""
        if self.middle not in self.reg.sections:
            return [-ATLAS_AP_UM / 2, ATLAS_AP_UM / 2]
        base = self.ap_position(self.middle) - self.ap_shift          # (where it is with no shift)
        return [-base, ATLAS_AP_UM - base]

    def section_state(self, n):
        if n not in self.reg.sections:
            return None
        s = self.reg.sections[n]
        pivot = self._frame_point(n, self.pivots.get(n), self.view_frame(n))
        return {"number": n, "rotation": s.in_plane_deg, "shift_x": float(s.shift[0]), "shift_y": float(s.shift[1]),
                "changed": not self._same_section(n), "pivot": [float(pivot[0]), float(pivot[1])] if pivot is not None else None,
                "anchor": n in self.anchors, "offset": self.offset(n) if n not in self.anchors else None,
                "ap": self.ap_position(n), "scale": [100 * float(v) for v in s.scale[:2]],
                "angle": [float(v) for v in self._section_angles(n)]}

    def state(self, n=None):
        with self.lock:
            return {"globals": self.globals(), "section": self.section_state(n) if n is not None else None,
                    "anchors": list(self.anchors), "anchors_hold": self.anchors_hold,
                    "same_scale": self.same_scale, "same_angle": self.same_angle, "from_scratch": self.from_scratch,
                    "anchor_ap": {str(a): self.ap_position(a) for a in self.anchors},
                    "anchor_scale": {str(a): [100 * float(v) for v in self.anchor_scale.get(a, (1.0, 1.0))] for a in self.anchors},
                    "anchor_angle": {str(a): [float(v) for v in self.anchor_angle.get(a, (0.0, 0.0))] for a in self.anchors},
                    "crossing": self.crossing(),
                    "anchor_gaps": self.anchor_gaps(),
                    "dirty": self.dirty, "can_undo": bool(self.undo), "can_redo": bool(self.redo), "undo_count": self.undo_count, "saved_to": self.saved_to,
                    "next_undo": self._next_step(self.undo, n), "next_redo": self._next_step(self.redo, n, redo=True),
                    "pending_restore": self.pending_restore, "pending_kept": self.pending_kept,
                    "auto_restored": self.auto_restored, "auto_restored_undo": self.auto_restored_undo,
                    "save_name": self.default_save_name(), "save_suffix": SUFFIX, "save_dir": str(Path(self.jpx_path).parent)}

    def _same_section(self, n):
        a, b = self.reg.sections[n], self.original[n]
        return abs(a.versor[2] - b.versor[2]) < 1e-12 and np.allclose(a.shift[:2], b.shift[:2], atol=1e-9)

    def view_frame(self, n):
        """The 2D view's frame for section n, as the page draws it (view2d.js sectionFrame): its own plane (atlas_slice.plane_frame
        of its normal), so the view looks straight at the section whatever its cutting angle, the picture at its true size. Moves
        and turns made in the 2D view, the pivot shown there and Level's estimates are in it. (self.frame, fixed when the
        transforms were loaded, is kept for holding sections in place while a global setting changes: one frame before and after.)"""
        import atlas_slice
        M = self.reg.matrix(n)
        return atlas_slice.plane_frame([np.cross(M[:3, 0], M[:3, 1])])

    def _frame_point(self, n, e, frame=None):
        """Experiment point e of section n in a frame (default self.frame), (u, v, w) um."""
        if e is None:
            return None
        F = self.frame if frame is None else frame
        p = self.reg.experiment_to_atlas(n, np.asarray(e, float))[0]
        return F[:3, :3] @ p + F[:3, 3]

    # ---- changing them -------------------------------------------------------------------------------------------
    def apply(self, op, n=None):
        """One edit from the page: {"op": ..., ...}. Returns the new state (with section n's)."""
        with self.lock:
            kind = op.get("op")
            if kind == "undo":
                if self.undo:
                    self.redo.append(self._snapshot(self.undo[-1][-1]))
                    self._restore_snapshot(self.undo.pop())
                    self.undo_count -= 1
                    self.gesture = None
                    self._changed()
                return self.state(n)
            if kind == "redo":
                if self.redo:
                    self.undo.append(self._snapshot(self.redo[-1][-1]))
                    self.undo_count += 1
                    self._restore_snapshot(self.redo.pop())
                    self.gesture = None
                    self._changed()
                return self.state(n)
            if kind == "save_check":
                st = self.state(n)
                st["check"] = self.save_check(op.get("name", ""))
                return st
            if kind == "save":
                folder = self.save(op.get("name"), overwrite=bool(op.get("replace")))
                st = self.state(n)
                st["saved_to"] = folder
                return st
            if kind == "restore":
                self._restore_autosave()
                return self.state(n)
            if kind == "discard":
                if self.restore_path is not None:
                    try:
                        self.restore_path.unlink()
                    except OSError:
                        pass
                self.restore_path, self.pending_restore, self.pending_kept = None, "", False
                return self.state(n)
            if kind in ("global", "move", "rotate", "set_section", "reset_section", "reset_all", "anchor", "anchors_hold",
                        "anchor_ap", "anchor_scale", "level", "auto_anchors", "clear_anchors", "anchors_same_scale",
                        "anchor_angle", "anchors_same_angle"):
                g = op.get("gesture")
                if g is None or g != self.gesture:            # (a whole drag is one undo step)
                    self.undo.append(self._snapshot(self._step_of(op, n)))
                    self.undo_count += 1
                    del self.undo[:-UNDO_MAX]
                    self.redo.clear()
                self.gesture = g
                # (an anchor moved: the sections up to the next anchors follow it; see the module's text)
                # (op "alone": leveling open, or Adjust alone on, in the page: an anchor is adjusted on its own, as any section)
                carries = n in self.anchors and not op.get("alone") and kind in ("move", "rotate", "set_section",
                                                                                 "reset_section")
                before = self._anchor_params() if carries else None
                if kind == "global":
                    self._set_global(op.get("key"), float(op.get("value")))
                elif kind == "anchors_hold":
                    self.anchors_hold = bool(op.get("on"))
                elif kind == "anchor":
                    a = int(op.get("number", n if n is not None else -1))       # (stage C's table names the anchor itself)
                    if a in self.reg.sections:
                        on = bool(op.get("on", a not in self.anchors))
                        self._set_anchors(sorted(set(self.anchors) | {a}) if on else [b for b in self.anchors if b != a])
                elif kind == "anchor_ap":
                    a = int(op.get("number", n if n is not None else -1))       # (stage C's table names the anchor itself)
                    if a in self.anchors:
                        self._set_anchor_ap(a, float(op.get("value")))
                elif kind == "anchor_scale":
                    # ({number, key: scale_x | scale_y, value: % of the scale setting; or with "absolute", the anchor's own scale
                    # in %, as the Scale slider shows it while on an anchor; with "all" too (Shift-drag), every anchor changes by
                    # the same amount as this one)
                    a = int(op.get("number", n if n is not None else -1))
                    i = 0 if op.get("key") == "scale_x" else 1
                    if a in self.anchors and op.get("absolute"):
                        target = float(op.get("value")) / 100
                        g = float(self.scale_global[i])
                        if op.get("all"):
                            d = target - g * float(self._scale_factor(a)[i])
                            self._set_anchor_scales(i, {b: (g * float(self._scale_factor(b)[i]) + d) / g for b in self.anchors})
                        else:
                            self._set_anchor_scale(a, i, target / g)
                    elif a in self.anchors:
                        self._set_anchor_scale(a, i, float(op.get("value")) / 100)
                elif kind == "anchor_angle":
                    # ({number, key: altitude | azimuth, value: the anchor's own angle in degrees, as the Cutting angle slider
                    # shows it while on an anchor; with "all" too (Shift-drag), every anchor turns by the same amount as this one)
                    a = int(op.get("number", n if n is not None else -1))
                    i = 0 if op.get("key") == "altitude" else 1
                    if a in self.anchors:
                        d = float(op.get("value")) - float(self.angle_global[i] + self._angle_offset(a)[i])
                        which = self.anchors if op.get("all") else [a]
                        self._set_anchor_angles(i, {b: float(self._angle_offset(b)[i]) + d for b in which})
                elif kind == "anchors_same_angle":
                    # (every anchor at one cutting angle again: the average of theirs, which becomes the setting; each section
                    # turned about its centre)
                    self.same_angle = bool(op.get("on", True))
                    if self.same_angle and self._differ(self.anchor_angle, 0.0):
                        self.angle_global = np.mean([self.angle_global + self._angle_offset(a) for a in self.anchors], axis=0)
                        self.anchor_angle = {a: np.zeros(2) for a in self.anchors}
                        self._set_angles()
                elif kind == "auto_anchors":                    # (replacing any there are: they go first, nothing moving)
                    new = default_anchors(self.reg.sections)
                    factors = {a: self._scale_factor(a) for a in new}      # (each takes the size and angle it has there)
                    tilts = {a: self._angle_offset(a) for a in new}
                    self._bake_depths()
                    self.anchor_scale, self.anchor_angle = factors, tilts
                    self._set_anchors(new)
                elif kind == "clear_anchors":            # (even spacing again; the in-plane places stay)
                    self._clear_to_uniform()
                elif kind == "anchors_same_scale":
                    # (every anchor at one scale again: the average of theirs, which becomes the Scale setting; each section
                    # resized about its centre)
                    self.same_scale = bool(op.get("on", True))
                    if self.same_scale and self._differ(self.anchor_scale, 1.0):
                        self.scale_global = np.mean([self.scale_global * self._scale_factor(a) for a in self.anchors], axis=0)
                        self.anchor_scale = {a: np.ones(2) for a in self.anchors}
                        self._set_scales()
                        self._set_depths()
                elif kind == "level":
                    self._level(op.get("corrections") or [])
                elif n in self.reg.sections:
                    if kind == "move":
                        self._move(n, float(op.get("du", 0)), float(op.get("dv", 0)))
                    elif kind == "rotate":
                        self._rotate(n, math.radians(float(op.get("deg", 0))), in_frame=True)
                    elif kind == "set_section":
                        s = self.reg.sections[n]
                        if "rotation" in op:
                            self._rotate(n, math.radians(float(op["rotation"]) - s.in_plane_deg), in_frame=False)
                        if "shift_x" in op:
                            s.shift[0] = float(op["shift_x"])
                        if "shift_y" in op:
                            s.shift[1] = float(op["shift_y"])
                    elif kind == "reset_section":
                        self._reset_section(n)
                if before is not None:
                    self._propagate(before)
                if kind == "reset_all":
                    for m in self.reg.sections:
                        self._reset_section(m)
                self._changed()
            return self.state(n)

    def _set_global(self, key, value):
        if key not in GLOBAL_KEYS:
            raise ValueError(f"unknown setting {key!r}")
        held = None
        if self.anchors and (key in SCALE_KEYS or (key in ANGLE_KEYS and self.anchors_hold)):      # (where each anchor's centre is now: 2D view and AP)
            held = {a: (self._frame_point(a, self._pivot(a))[:2], self.ap_position(a)) for a in self.anchors}
        self._set_global_values(key, value)
        if held:
            for _ in range(3):                  # (the tilt couples the two a little: a few rounds put both back)
                before = self._anchor_params()
                for a, ((u, v), _ap) in held.items():
                    now = self._frame_point(a, self._pivot(a))
                    self._move(a, u - now[0], v - now[1], frame=self.frame)
                self._propagate(before)
                for a, (_uv, ap) in held.items():
                    k = self._ap_gain(a)
                    if abs(k) > 1e-9:
                        self.anchor_depth[a] += (ap - self.ap_position(a)) / k
                self._set_depths()

    def _level(self, corrections):
        """Level the sections (section_symmetry): [[number, deg, du(, dv(, pu, pv))], ...], each turned by deg in the 2D
        view's frame about (pu, pv) (the frame point its pivot was at when estimated; default: where it is now), then moved
        du um left-right (and dv up-down: the page's hand adjustment of the estimate). Turning about the estimate's point,
        not today's pivot, keeps Apply exactly what the page previewed after the section was edited since. Anchors are
        levelled like any other section, each on its own: nothing is carried along (the positions are what is kept; the
        anchors' line through the stack is derived from them, so the sections between keep their places)."""
        for c in corrections:
            n, deg, du = int(c[0]), float(c[1]), float(c[2])
            dv = float(c[3]) if len(c) > 3 else 0.0
            if n not in self.reg.sections:
                continue
            if len(c) > 5:                  # (a turn about the old point = the same turn about today's pivot + a shift)
                now = self._frame_point(n, self.pivots.get(n, self.reg.sections[n].center), self.view_frame(n))[:2]
                t = math.radians(deg)
                R = np.array([[math.cos(t), -math.sin(t)], [math.sin(t), math.cos(t)]])
                d = (np.eye(2) - R) @ (np.array([float(c[4]), float(c[5])]) - now)
                du, dv = du + float(d[0]), dv + float(d[1])
            self._rotate(n, math.radians(deg), in_frame=True)
            self._move(n, du, dv)

    # ---- anchors ---------------------------------------------------------------------------------------------------
    def _set_anchors(self, anchors):
        """The anchor list becomes `anchors`: a new anchor keeps its depth where it is now (nothing moves); without a removed
        one, the sections around it are spaced evenly again between the anchors left (see _depth)."""
        anchors = sorted(set(anchors))
        new = {a: self._depth(a) for a in anchors if a not in self.anchor_depth}
        self.anchor_depth = {a: self.anchor_depth.get(a, new.get(a, 0.0)) for a in anchors}
        sizes = {a: self._scale_factor(a) for a in anchors if a not in self.anchor_scale}   # (a new one: the size it has there)
        self.anchor_scale = {a: self.anchor_scale[a] if a in self.anchor_scale else sizes[a] for a in anchors}
        varies = any(not np.allclose(f, 1.0) for f in self.anchor_scale.values()) or any(
            not np.allclose(s.scale[:2], self.scale_global) for s in self.reg.sections.values())
        tilts = {a: self._angle_offset(a) for a in anchors if a not in self.anchor_angle}  # (and the angle it has there)
        self.anchor_angle = {a: self.anchor_angle[a] if a in self.anchor_angle else tilts[a] for a in anchors}
        tilted = any(np.any(np.abs(o) > 1e-9) for o in self.anchor_angle.values()) or any(
            not np.allclose(self._section_angles(n), self.angle_global, atol=1e-7) for n in self.reg.sections)
        self.anchors = anchors
        if varies:                          # (uniform and staying so: the loaded scales are left exactly as they are)
            self._set_scales()
        if tilted:                          # (likewise the angles)
            self._set_angles()
        self._set_depths()

    def _scale_factor(self, n):
        """Section n's size factor [x, y] (1 = the scale setting): in a straight line between the anchors either side,
        beyond the first or last anchor that anchor's; no anchors (or none with a factor yet): 1."""
        return self._along_anchors(getattr(self, "anchor_scale", None) or {}, n, 1.0)

    def _along_anchors(self, f, n, default):
        """A per-anchor pair ({anchor: [x, y]}) at section n: in a straight line between the anchors either side, beyond the
        first or last anchor that anchor's; no anchors (or none in f): [default, default]."""
        nums = sorted(a for a in f if a in self.anchors) if hasattr(self, "anchors") else sorted(f)
        if not nums:
            return np.full(2, float(default))
        if n <= nums[0]:
            return np.asarray(f[nums[0]], float)
        if n >= nums[-1]:
            return np.asarray(f[nums[-1]], float)
        i = int(np.searchsorted(nums, n))
        a, b = nums[i - 1], nums[i]
        w = (n - a) / (b - a)
        return (1 - w) * np.asarray(f[a], float) + w * np.asarray(f[b], float)

    def _angle_offset(self, n):
        """Section n's cutting angle offset [altitude, azimuth] (degrees from the setting), as _scale_factor."""
        return self._along_anchors(getattr(self, "anchor_angle", None) or {}, n, 0.0)

    def _section_angles(self, n):
        """Section n's own cutting angle [altitude, azimuth] (degrees), from its file's versor."""
        v = self.reg.sections[n].versor
        return np.array([-math.degrees(2 * math.asin(max(-1.0, min(1.0, float(v[i]))))) for i in (0, 1)])

    def _set_angles(self, keep_centres=True):
        """Every section's cutting angle: the setting plus its offset (_angle_offset). keep_centres: a section whose angle
        changes turns about its own centre (it stays where it is in the 2D view, and an anchor along AP); else about the
        transform's centre, as the Cutting angle setting does (and "anchors hold" puts the anchors back)."""
        held = ({n: (self._frame_point(n, self._pivot(n))[:2], self.ap_position(n)) for n in self.reg.sections}
                if keep_centres else {})
        changed = []
        for n, s in self.reg.sections.items():
            alt, azi = self.angle_global + self._angle_offset(n)
            v = np.array([math.sin(math.radians(-alt) / 2), math.sin(math.radians(-azi) / 2)])
            if not np.allclose(s.versor[:2], v, atol=1e-15, rtol=0):
                s.versor[:2] = v
                changed.append(n)
        if not keep_centres:
            return
        for _ in range(3):                  # (the tilt couples the in-plane place and AP a little: a few rounds put both back)
            for n in changed:
                now = self._frame_point(n, self._pivot(n))
                self._move(n, held[n][0][0] - now[0], held[n][0][1] - now[1], frame=self.frame)
                k = self._ap_gain(n)
                if n in self.anchor_depth and abs(k) > 1e-9:
                    self.anchor_depth[n] += (held[n][1] - self.ap_position(n)) / k
            self._set_depths()

    def _set_anchor_angles(self, i, offsets):
        """Anchors' angle offset i (0: altitude, 1: azimuth) at once ({anchor: degrees from the setting}); the sections whose
        angle changes turn about their own centres (_set_angles)."""
        for a, d in offsets.items():
            self.anchor_angle[a] = np.array(self.anchor_angle.get(a, np.zeros(2)), float)
            self.anchor_angle[a][i] = min(max(d, -ANGLE_OFFSET_MAX), ANGLE_OFFSET_MAX)
        self._set_angles()

    def crossing(self):
        """[[n, next], ...]: neighbouring sections that cross. Sections at different cutting angles are not parallel; two
        neighbours cross where their planes meet inside them (each section's extent: `extents`, else CROSS_HALF_UM about its
        centre), i.e. where the next one is no longer on its own side of this one. (Also two whose centres have changed
        places along the stack.)"""
        nums = sorted(self.reg.sections)
        if len(nums) < 2:
            return []
        centre = {n: self.reg.experiment_to_atlas(n, self._pivot(n))[0] for n in nums}
        ahead = centre[nums[-1]] - centre[nums[0]]          # (the way the stack runs: front section to back)

        def corners(n):
            p = self._pivot(n)
            x0, y0, x1, y1 = self.extents.get(n) or (p[0] - CROSS_HALF_UM, p[1] - CROSS_HALF_UM,
                                                    p[0] + CROSS_HALF_UM, p[1] + CROSS_HALF_UM)
            return self.reg.experiment_to_atlas(n, [[x0, y0, p[2]], [x1, y0, p[2]], [x0, y1, p[2]], [x1, y1, p[2]]])

        def normal(n):
            v = np.linalg.inv(self.reg.matrix(n)[:3, :3]).T @ np.array([0.0, 0.0, 1.0])
            v /= np.linalg.norm(v)
            return v if v @ ahead >= 0 else -v

        box = {n: corners(n) for n in nums}
        out = []
        for a, b in zip(nums, nums[1:]):
            na, nb = normal(a), normal(b)
            if min((box[b] - centre[a]) @ na) <= 0 or max((box[a] - centre[b]) @ nb) >= 0:
                out.append([a, b])
        return out

    def _set_scales(self, keep_centres=True):
        """Every section's scale x, y: the scale setting times its factor (_scale_factor). keep_centres: a section whose
        scale changes is resized about its own centre (it stays where it is in the 2D view); else about the transform's
        centre, as the scale setting does (and _set_global puts the anchors back)."""
        held = {n: self._frame_point(n, self._pivot(n))[:2] for n in self.reg.sections} if keep_centres else {}
        changed = []
        for n, s in self.reg.sections.items():
            new = self.scale_global * self._scale_factor(n)
            if not np.allclose(s.scale[:2], new, atol=1e-12, rtol=0):
                s.scale[:2] = new
                changed.append(n)
        for n in changed if keep_centres else ():
            now = self._frame_point(n, self._pivot(n))
            self._move(n, held[n][0] - now[0], held[n][1] - now[1], frame=self.frame)

    def _set_anchor_scales(self, i, factors):
        """Several anchors' size factor i at once ({anchor: factor}), then the sections resized once (see _set_anchor_scale)."""
        for a, factor in factors.items():
            self.anchor_scale[a] = np.array(self.anchor_scale.get(a, np.ones(2)), float)
            self.anchor_scale[a][i] = min(max(factor, 0.5), 2.0)
        self._set_scales()
        self._set_depths()

    def _set_anchor_scale(self, a, i, factor):
        """Anchor a's size factor i (0: left-right, 1: dorsal-ventral) becomes `factor`. The sections whose factor changes
        (between it and the next anchors, or beyond it at an end) are resized about their own centres: each stays where it
        is in the 2D view, and along AP."""
        factor = min(max(factor, 0.5), 2.0)
        self.anchor_scale[a] = np.array(self.anchor_scale.get(a, np.ones(2)), float)
        self.anchor_scale[a][i] = factor
        self._set_scales()
        self._set_depths()

    def _base_place(self, n):
        """Section n's place along the stack as loaded (or as Clear anchors left it): its z plus its t_z, the AP shift aside."""
        return self.reg.section_z(n) + self.tz0[n]

    def _depth(self, n):
        """Section n's t_z relative to tz0 (the AP shift aside). No anchors: the spacing, about the middle section. Anchors:
        places along the stack (_base_place + anchor_depth) on a straight line between two anchors (the sections between spaced
        evenly); beyond the first and last, on at the spacing of the two nearest anchors (one anchor: the spacing setting)."""
        sign = 1.0 if self.reg.z_spacing_um > 0 else -1.0
        d = self.anchor_depth
        if not d:
            return sign * (self.spacing - self.spacing0) * (n - self.middle)
        nums = sorted(d)
        place = {a: self._base_place(a) + d[a] for a in nums}
        if len(nums) == 1:
            a = nums[0]
            p = place[a] + sign * self.spacing * (n - a)
        elif n <= nums[0] or n >= nums[-1]:
            a, b = (nums[0], nums[1]) if n <= nums[0] else (nums[-2], nums[-1])
            step = (place[b] - place[a]) / (b - a)
            end = nums[0] if n <= nums[0] else nums[-1]
            p = place[end] + step * (n - end)
        else:
            i = int(np.searchsorted(nums, n))
            a, b = nums[i - 1], nums[i]
            w = (n - a) / (b - a)
            p = (1 - w) * place[a] + w * place[b]
        return p - self._base_place(n)

    def _bake_depths(self):
        """Clear the anchors, every section staying where it is: its present t_z becomes its baseline (tz0), less what the
        AP shift and spacing settings add without anchors."""
        sign = 1.0 if self.reg.z_spacing_um > 0 else -1.0
        for n, s in self.reg.sections.items():
            k = self._ap_gain(n)
            self.tz0[n] = (float(s.shift[2]) - (self.ap_shift / k if abs(k) > 1e-9 else 0.0)
                           - sign * (self.spacing - self.spacing0) * (n - self.middle))
        self.anchors, self.anchor_depth = [], {}
        self._set_depths()

    def _clear_to_uniform(self):
        """Clear the anchors (the page's Clear anchors), the stack going back to even spacing along AP at the spacing setting,
        about the middle section, which stays where it is (the AP places the anchors gave are dropped; in-plane, nothing moves)."""
        sign = 1.0 if self.reg.z_spacing_um > 0 else -1.0
        m = self.middle
        mid = self._base_place(m) + self._depth(m)                    # (the middle section's place along the stack now)
        for n in self.reg.sections:
            place = mid + sign * self.spacing * (n - m)
            self.tz0[n] = place - self.reg.section_z(n) - sign * (self.spacing - self.spacing0) * (n - m)
        self.anchors, self.anchor_depth = [], {}
        varies = any(not np.allclose(f, 1.0) for f in self.anchor_scale.values())
        self.anchor_scale = {}
        if varies:                          # (every section back at the scale setting, each about its own centre)
            self._set_scales()
        tilted = any(np.any(np.abs(o) > 1e-9) for o in self.anchor_angle.values())
        self.anchor_angle = {}
        if tilted:                          # (and at the cutting angle setting)
            self._set_angles()
        self._set_depths()

    def average_spacing(self):
        """The distance between sections as they are placed now along the stack (section z + t_z): from the first section to
        the last, per section between them (um). None with fewer than two sections."""
        with self.lock:
            nums = sorted(self.reg.sections)
            if len(nums) < 2:
                return None
            place = lambda n: self.reg.section_z(n) + float(self.reg.sections[n].shift[2])
            return abs(place(nums[-1]) - place(nums[0])) / (nums[-1] - nums[0])

    def respace(self, new_um):
        """The stack's distance between sections is new_um now (written into its JPX: atlas_step5.attach_respace): every
        section stays exactly where it is in the atlas. Section n's z moves by D(n) = sign (new - old)(n - 1), so its t_z
        (and the loaded files', `original`, as atlas_step5.respace_step6_work changes them on disk, and the undo/redo
        snapshots') takes D(n) off; its pivot's z moves with it. The spacing setting stays as it is (what the sections are
        spaced at, with no anchors): its part of t_z, sign (spacing - spacing0)(n - middle), changes by -D(n) + D(middle),
        so the baselines (tz0) only take off the constant D(middle), and each anchor's own depth takes off D(a) - D(middle)."""
        with self.lock:
            sign = 1.0 if self.reg.z_spacing_um > 0 else -1.0
            old, new = abs(float(self.reg.z_spacing_um)), abs(float(new_um))
            if not new or abs(new - old) < 1e-9:
                return
            D = lambda n: sign * (new - old) * (n - 1)
            # (from scratch: the stack's centre c is the middle section's z, made again at each opening (aa.scratch_registration),
            # so it moves with it, by D(middle), and f with it; t_z then takes off D(n) - D(middle), as respace_step6_work
            # does to those unsaved edits: restored on a scratch made at the new distance, they put each section where it is)
            dm = D(self.middle) if self.from_scratch else 0.0
            g = lambda n: D(n) - dm

            def fit(n, s):
                s.shift = np.asarray(s.shift, float).copy()
                s.shift[2] -= g(n)
                if dm:
                    s.center = np.asarray(s.center, float).copy()
                    s.center[2] += dm
                    s.flip_offset = np.asarray(s.flip_offset, float) - s.flip @ np.array([0.0, 0.0, dm])
            base = D(self.middle) - dm                   # (what the baselines take off: the same for every section)
            self.reg.z_spacing_um = sign * new
            for a in self.anchor_depth:
                self.anchor_depth[a] -= D(a) - D(self.middle)
            for n, s in self.reg.sections.items():
                fit(n, s)
                self.tz0[n] -= base
                if n in self.original:
                    fit(n, self.original[n])
                if self.saved_state is not None and n in self.saved_state[0]:
                    fit(n, self.saved_state[0][n])           # (and those saved: on disk respace_step6_work changes them too)
                if self.pivots.get(n) is not None:
                    p = np.asarray(self.pivots[n], float).copy()
                    p[2] += D(n)
                    self.pivots[n] = p
            self.spacing0 = new

            def moved(snap):
                snap = list(snap)                        # (see _snapshot: 0 sections, 5 anchor depths, 6 tz0)
                for n, s in snap[0].items():
                    fit(n, s)
                snap[5] = {a: v - D(a) + D(self.middle) for a, v in snap[5].items()}
                snap[6] = {n: v - base for n, v in snap[6].items()}
                return tuple(snap)
            self.undo = [moved(s) for s in self.undo]
            self.redo = [moved(s) for s in self.redo]
            self._changed()

    def _ap_gain(self, n):
        """Atlas AP um per um of section n's t_z."""
        s = self.reg.sections[n]
        return (s.flip @ s.tilt_matrix @ np.diag(s.scale))[2, 2]

    def ap_position(self, n):
        """Where section n's centre is along the atlas's anterior-posterior axis (um from its front)."""
        return float(self.reg.experiment_to_atlas(n, self._pivot(n))[0][2])

    def _set_anchor_ap(self, n, value):
        """Anchor n's centre to `value` um along AP; the sections between it and the next anchors are spaced evenly again, and
        those beyond the end anchors go on at the end pair's spacing."""
        k = self._ap_gain(n)
        if abs(k) < 1e-9:
            return
        self.anchor_depth[n] = self.anchor_depth.get(n, self._depth(n)) + (value - self.ap_position(n)) / k
        self._set_depths()

    def anchor_gaps(self):
        """[[anchor, next anchor, um per section between them]] for the anchor list: the section thickness, i.e. the distance
        between neighbouring sections measured square to them (along their shared normal), which is what the cryostat was set
        to. (The sections are parallel, so it is the same between any two. Not the AP distance between their centres, which is
        thickness x cos of the cutting angle, plus however far apart the centres sit in their planes.)"""
        out = []
        for a, b in zip(self.anchors, self.anchors[1:]):
            out.append([a, b, self.section_thickness(a, b)])
        return out

    def section_thickness(self, a, b):
        """Sections a and b's distance apart measured square to section a's plane, per section between them (um)."""
        lin = self.reg.matrix(a)[:3, :3]
        normal = np.linalg.inv(lin).T @ np.array([0.0, 0.0, 1.0])
        normal /= np.linalg.norm(normal)
        pa = self.reg.experiment_to_atlas(a, self._pivot(a))[0]
        pb = self.reg.experiment_to_atlas(b, self._pivot(b))[0]
        return abs(float(normal @ (pb - pa))) / abs(b - a)

    def _pivot(self, n):
        return np.asarray(self.pivots.get(n, self.reg.sections[n].center), float)

    def params(self, n):
        """Section n's in-plane place as (theta radians, q_x, q_y): see the module's text."""
        s = self.reg.sections[n]
        theta = 2 * math.asin(max(-1.0, min(1.0, s.versor[2])))
        d = (self._pivot(n) - s.center)[:2]
        c, si = math.cos(theta), math.sin(theta)
        return np.array([theta, s.shift[0] + c * d[0] - si * d[1] - d[0], s.shift[1] + si * d[0] + c * d[1] - d[1]])

    def set_params(self, n, p):
        s = self.reg.sections[n]
        theta = float(p[0])
        s.versor[2] = math.sin(theta / 2)
        d = (self._pivot(n) - s.center)[:2]
        c, si = math.cos(theta), math.sin(theta)
        s.shift[0] = p[1] - (c * d[0] - si * d[1]) + d[0]
        s.shift[1] = p[2] - (si * d[0] + c * d[1]) + d[1]

    def _anchor_params(self):
        return {a: self.params(a) for a in self.anchors}

    def baseline(self, anchor_params, n):
        """The baseline (theta, q_x, q_y) at section n from the anchors' {number: params}, or None with no anchors."""
        if not anchor_params:
            return None
        nums = sorted(anchor_params)
        if n <= nums[0]:
            return anchor_params[nums[0]]
        if n >= nums[-1]:
            return anchor_params[nums[-1]]
        i = int(np.searchsorted(nums, n))
        a, b = nums[i - 1], nums[i]
        w = (n - a) / (b - a)
        return (1 - w) * anchor_params[a] + w * anchor_params[b]

    def _propagate(self, before):
        """The anchors have moved from `before` ({number: params}) to where they are now: every other section moves by the
        change of its baseline, keeping its own offset."""
        after = self._anchor_params()
        if not after or set(before) != set(after):
            return
        anchors = set(self.anchors)
        for m in self.reg.sections:
            if m in anchors:
                continue
            delta = self.baseline(after, m) - self.baseline(before, m)
            if np.any(np.abs(delta) > 1e-12):
                self.set_params(m, self.params(m) + delta)

    def offset(self, n):
        """Section n's own offset from the baseline (theta degrees, q_x, q_y um), or None with no anchors."""
        b = self.baseline(self._anchor_params(), n)
        if b is None:
            return None
        o = self.params(n) - b
        return float(math.degrees(o[0])), float(o[1]), float(o[2])

    def _set_global_values(self, key, value):
        if key in ("altitude", "azimuth"):
            self.angle_global[0 if key == "altitude" else 1] = value
            self._set_angles(keep_centres=False)
        elif key in ("scale_x", "scale_y"):
            self.scale_global[0 if key == "scale_x" else 1] = max(value, 1.0) / 100
            self._set_scales(keep_centres=False)
        else:
            if key == "ap_shift":
                self.ap_shift = value
            else:
                self.spacing = max(value, 1.0)
            self._set_depths()

    def _set_depths(self):
        """Every section's t_z from the loaded transforms', the AP shift, and the spacing and anchors (_depth)."""
        for n, s in self.reg.sections.items():
            k = self._ap_gain(n)                                          # (atlas AP um per experiment um along the stack)
            s.shift[2] = self.tz0[n] + self._depth(n) + (self.ap_shift / k if abs(k) > 1e-9 else 0.0)

    def _move(self, n, du, dv, frame=None):
        """Move section n by (du, dv) um in a frame: the 2D view's (view_frame, the default), or the one given."""
        s = self.reg.sections[n]
        F = self.view_frame(n) if frame is None else frame
        J = F[:2, :3] @ s.flip @ s.tilt_matrix @ np.diag(s.scale)[:, :2]   # (t_x, t_y) -> (u, v)
        s.shift[:2] += np.linalg.solve(J, np.array([du, dv]))

    def _rotate(self, n, angle, in_frame):
        """Rotate section n about its pivot: by `angle` as seen in the 2D view's frame (in_frame), or in its own plane."""
        s = self.reg.sections[n]
        if in_frame:                                 # (which way the frame shows a turn of the section: the flip mirrors it)
            J = self.view_frame(n)[:2, :3] @ s.flip @ s.tilt_matrix @ np.diag(s.scale)[:, :2]
            angle = angle if np.linalg.det(J) > 0 else -angle
        theta = 2 * math.asin(max(-1.0, min(1.0, s.versor[2])))
        Rz = s.in_plane_matrix
        new = theta + angle
        s.versor[2] = math.sin(new / 2)
        e = np.asarray(self.pivots.get(n, s.center), float)
        s.shift[:] = s.shift + (Rz - s.in_plane_matrix) @ (e - s.center)        # (the pivot stays where it was)

    def _reset_section(self, n):
        s, o = self.reg.sections[n], self.original[n]
        s.versor[2] = o.versor[2]
        s.shift[:2] = o.shift[:2]

    def _step_of(self, op, n):
        """What an edit is, for Undo and Redo to say and show: (the number of the section it was made on, or None for one of all the
        sections, what it is in words, (its op, the op's key, the section or anchor it names), for _amount)."""
        a, what = self._step_words(op, n)
        return a, what, (op.get("op"), op.get("key"), a)

    def _step_words(self, op, n):
        kind = op.get("op")
        if kind == "global":
            return None, GLOBAL_WORDS.get(op.get("key"), "a setting of every section")
        if kind in CHECKBOX_WORDS:
            return None, f'"{CHECKBOX_WORDS[kind]}" {"checked" if op.get("on", True) else "unchecked"}'
        if kind in STEP_WORDS_ALL:
            return None, STEP_WORDS_ALL[kind]
        a = int(op.get("number", n if n is not None else -1)) if kind.startswith("anchor") else n
        if a not in self.reg.sections:
            return None, "the last change"
        name = f"{'anchor' if a in self.anchors else 'section'} {a}"
        if kind == "anchor":
            return a, f"section {a} {'made an anchor' if op.get('on', a not in self.anchors) else 'no longer an anchor'}"
        return a, f"{STEP_WORDS[kind]} of {name}" + (" and every other anchor" if op.get("all") else "")

    def _next_step(self, steps, n, redo=False):
        """What Undo (or Redo) would do now: {"number": the section to show it on, or None: any, or the one on show (n) does, "what": in
        words, "how": by how much, or ""}; None if there is nothing. One of all the sections is shown on n, if it changes n, else on the nearest that it changes."""
        if not steps:
            return None
        at, what, *op = steps[-1][-1]
        how = self._amount(op[0], steps[-1], redo) if op else ""
        if at is None and n in self.reg.sections:
            then = steps[-1][0]
            for m in sorted(then, key=lambda m: (abs(m - n), m)):
                a, b = self.reg.sections[m], then[m]
                if not (np.array_equal(a.versor, b.versor) and np.array_equal(a.shift, b.shift) and np.array_equal(a.scale, b.scale)):
                    at = m if m != n else None
                    break
        return {"number": at, "what": what, "how": how}

    def _amount(self, op, snap, redo):
        """By how much a step changed (or, redone, will change) what it is about, in words, "" where the step's own words say it all.
        snap: the snapshot Undo (Redo) would put back."""
        kind, key, a = op
        now = (self.reg.sections, self.ap_shift, self.spacing, self.anchors, self.anchors_hold, self.anchor_depth, self.tz0,
               self.anchor_scale, self.scale_global, self.anchor_angle, self.angle_global)          # (as _snapshot)
        old, new = (now, snap) if redo else (snap, now)
        i = 1 if key in ("scale_y", "azimuth") else 0
        side = {"scale_x": "left-right ", "scale_y": "dorsal-ventral ", "altitude": "up-down ", "azimuth": "left-right "}.get(key, "")
        if kind == "global" and key in ("scale_x", "scale_y"):
            return f"{100 * old[8][i]:.1f}% → {100 * new[8][i]:.1f}%"
        if kind == "global" and key in ("altitude", "azimuth"):
            return f"{round(old[10][i], 2) + 0.0:.2f}° → {round(new[10][i], 2) + 0.0:.2f}°"
        if kind == "global" and key in ("ap_shift", "spacing"):
            j, d = (1, 0) if key == "ap_shift" else (2, 1)
            return f"{old[j]:,.{d}f} → {new[j]:,.{d}f} µm"
        if kind in ("anchors_same_scale", "anchors_same_angle"):              # (checked while they differed: the average for all)
            f, unit, j, same = (100, "%", 7, 1.0) if kind == "anchors_same_scale" else (1, "°", 9, 0.0)
            if not self._differ(old[j], same) or self._differ(new[j], same):
                return ""
            v = [round(f * float(x), 2) + 0.0 for x in new[j + 1]]
            words = ("left-right", "dorsal-ventral") if j == 7 else ("up-down", "left-right")
            return "every section at " + " and ".join(f"{x:.{1 if j == 7 else 2}f}{unit} {w}" for x, w in zip(v, words))
        if a not in old[0] or a not in new[0]:
            return ""
        if kind == "anchor_scale":
            was, then = (100 * st[8][i] * np.asarray(st[7].get(a, (1.0, 1.0)))[i] for st in (old, new))
            return f"{side}{was:.1f}% → {then:.1f}%"
        if kind == "anchor_angle":
            was, then = (st[10][i] + np.asarray(st[9].get(a, (0.0, 0.0)))[i] for st in (old, new))
            return f"{side}{round(was, 2) + 0.0:.2f}° → {round(then, 2) + 0.0:.2f}°"
        s0, s1 = old[0][a], new[0][a]
        p = np.append(self._pivot(a), 1.0)
        p0, p1 = (s0.matrix() @ p)[:3], (s1.matrix() @ p)[:3]                # (its centre in the atlas, before and after)
        if kind == "anchor_ap":
            return f"{p0[2]:,.0f} → {p1[2]:,.0f} µm"
        if kind not in ("move", "rotate", "set_section", "reset_section"):
            return ""
        F = self.view_frame(a)[:3, :3]                                       # (as the 2D view shows it: u right, v down)
        du, dv = (F @ (p1 - p0))[:2]
        parts = [f"{abs(d):,.0f} µm {words[int(d > 0)]}" for d, words in ((du, ("left", "right")), (dv, ("up", "down"))) if abs(d) >= 0.5]
        J = F[:2] @ s1.flip @ s1.tilt_matrix @ np.diag(s1.scale)[:, :2]      # (which way it shows a turn: as _rotate)
        turn = ((s1.in_plane_deg - s0.in_plane_deg + 180) % 360 - 180) * (1 if np.linalg.det(J) > 0 else -1)
        if abs(turn) >= 0.005:
            parts.append(f"{abs(turn):.2f}° {'clockwise' if turn > 0 else 'counterclockwise'}")
        return ", ".join(parts)

    def _snapshot(self, step=(None, "the last change")):
        """Everything an edit can change, and last what the edit was (see _step_of)."""
        return ({n: _copy(s) for n, s in self.reg.sections.items()}, self.ap_shift, self.spacing, list(self.anchors),
                self.anchors_hold, dict(self.anchor_depth), dict(self.tz0),
                {a: np.array(v, float) for a, v in self.anchor_scale.items()}, np.array(self.scale_global, float),
                {a: np.array(v, float) for a, v in self.anchor_angle.items()}, np.array(self.angle_global, float),
                self.same_scale, self.same_angle, step)

    def _restore_snapshot(self, snap):
        (sections, self.ap_shift, self.spacing, anchors, self.anchors_hold, depth, tz0, scales, scale_global,
         angles, angle_global, self.same_scale, self.same_angle, _step) = snap
        self.anchors, self.anchor_depth, self.tz0 = list(anchors), dict(depth), dict(tz0)
        self.anchor_scale = {a: np.array(v, float) for a, v in scales.items()}
        self.scale_global = np.array(scale_global, float)
        self.anchor_angle = {a: np.array(v, float) for a, v in angles.items()}
        self.angle_global = np.array(angle_global, float)
        for n, s in sections.items():
            self.reg.sections[n] = _copy(s)

    def _changed(self):
        self.version += 1
        self.same_scale = self.same_scale and not self._differ(self.anchor_scale, 1.0)      # (unchecked by itself once they differ)
        self.same_angle = self.same_angle and not self._differ(self.anchor_angle, 0.0)
        self.dirty = self._differs()
        self._schedule_autosave()

    def _differs(self):
        """(lock held) Whether anything differs from what was saved last (or loaded)."""
        sections, ap_shift, spacing = self.saved_state or (self.original, 0, self.spacing0)
        return (any(not self._same_all(n, sections) for n in self.reg.sections) or self.ap_shift != ap_shift or self.spacing != spacing
                or self.anchors != self.original_anchors or self.anchors_hold != self.original_hold)

    def _same_all(self, n, sections):
        a, b = self.reg.sections[n], sections[n]
        return (np.allclose(a.versor, b.versor, atol=1e-12) and np.allclose(a.shift, b.shift, atol=1e-9)
                and np.allclose(a.scale, b.scale, atol=1e-12))

    # ---- keeping them ------------------------------------------------------------------------------------------
    def _schedule_autosave(self):
        if self._autosave_timer is not None:
            self._autosave_timer.cancel()
        self._autosave_timer = threading.Timer(AUTOSAVE_DELAY_S, self._autosave)
        self._autosave_timer.daemon = True
        self._autosave_timer.start()

    def _set_aside(self):
        """(lock held) Edits offered back and not restored are still in the autosave file: moved aside before it is written
        (or removed) for this session's own, so that they are never lost by working on without restoring them."""
        if self.restore_path == self.autosave_path and self.pending_restore:
            try:
                os.replace(self.autosave_path, self.earlier_path)
                self.restore_path = self.earlier_path
            except OSError:
                pass

    def discard_edits(self):
        """Closing without saving, Discard edits: this session's autosave removed (edits offered back and not restored are other
        edits: set aside, they stay offered); nothing is written after this."""
        if self._autosave_timer is not None:
            self._autosave_timer.cancel()
        with self.lock:
            self.final = "discarded"
            self._set_aside()
            self._remove_autosave()

    def _autosave(self):
        with self.lock:
            if self.final is not None:         # (closed: Discard removed them)
                return
            self._set_aside()
            if not self.dirty:
                self._remove_autosave()
                return
            doc = {"jpx": self.jpx_path, "base": self.base_folder, "time": time.strftime("%Y-%m-%d %H:%M"),
                   "ap_shift": self.ap_shift, "spacing": self.spacing,
                   "anchors": list(self.anchors), "anchors_hold": self.anchors_hold,
                   "tz0": {str(n): v for n, v in self.tz0.items()},
                   "anchor_depth": {str(a): v for a, v in self.anchor_depth.items()},
                   "anchor_scale": {str(a): [float(x) for x in v] for a, v in self.anchor_scale.items()},
                   "scale_global": [float(x) for x in self.scale_global],
                   "anchor_angle": {str(a): [float(x) for x in v] for a, v in self.anchor_angle.items()},
                   "angle_global": [float(x) for x in self.angle_global],
                   "sections": {str(n): {"versor": s.versor.tolist(), "shift": s.shift.tolist(), "scale": s.scale.tolist()}
                                for n, s in self.reg.sections.items()}}
        try:
            self.autosave_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.autosave_path.with_suffix(".partial")
            tmp.write_text(json.dumps(doc), encoding="utf-8")
            tmp.replace(self.autosave_path)
        except OSError:
            pass

    def _restore_autosave(self):
        path, self.restore_path = self.restore_path, None
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, AttributeError):
            self.pending_restore = ""
            return
        self.undo.append(self._snapshot((None, "the return of your unsaved edits")))
        self.undo_count += 1
        self.redo.clear()
        for key, d in doc.get("sections", {}).items():
            s = self.reg.sections.get(int(key))
            if s is not None:
                s.versor[:] = d["versor"]
                s.shift[:] = d["shift"]
                s.scale[:] = d["scale"]
        self.ap_shift, self.spacing = float(doc.get("ap_shift", 0.0)), float(doc.get("spacing", self.spacing0))
        if "anchors" in doc:
            self.anchors = sorted({int(a) for a in doc["anchors"] if int(a) in self.reg.sections})
            self.anchors_hold = bool(doc.get("anchors_hold", True))
            depth = {int(a): float(v) for a, v in (doc.get("anchor_depth") or {}).items()}
            self.anchor_depth = {a: depth.get(a, 0.0) for a in self.anchors}
            sizes = {int(a): v for a, v in (doc.get("anchor_scale") or {}).items()}
            self.anchor_scale = {a: np.array(sizes.get(a, [1.0, 1.0]), float) for a in self.anchors}
            tilts = {int(a): v for a, v in (doc.get("anchor_angle") or {}).items()}
            self.anchor_angle = {a: np.array(tilts.get(a, [0.0, 0.0]), float) for a in self.anchors}
        if "scale_global" in doc:
            self.scale_global = np.array(doc["scale_global"], float)
        else:                              # (edits kept before per-anchor scale: the middle's scale is the setting)
            self.scale_global = np.asarray(self.reg.sections[self.middle].scale[:2], float) / self._scale_factor(self.middle)
        if "angle_global" in doc:
            self.angle_global = np.array(doc["angle_global"], float)
        else:                              # (edits kept before per-anchor angles: the middle's angle is the setting)
            self.angle_global = self._section_angles(self.middle) - self._angle_offset(self.middle)
        for key, v in (doc.get("tz0") or {}).items():          # (Clear anchors keeps places by moving this baseline: see _bake_depths)
            if int(key) in self.tz0:
                self.tz0[int(key)] = float(v)
        self.pending_restore = ""
        if path == self.earlier_path:      # (they are this session's edits now: kept in its own autosave from here on)
            try:
                path.unlink()
            except OSError:
                pass
        self._changed()

    def _remove_autosave(self):
        try:
            self.autosave_path.unlink()
        except OSError:
            pass

    def output_folder(self):
        jpx = Path(self.jpx_path)
        return jpx.parent / f"{self.reg.stack_name or jpx.stem}_edited_transforms"

    def default_save_name(self):
        """The Save as dialog's name (without SUFFIX): where these were saved last, or the folder they came from if
        Step 6 saved it; from scratch, the stack's name; else '<stack>_edited'."""
        for folder in (self.save_folder, self.base_folder):
            if folder and is_ours(folder) and Path(folder).name.endswith(SUFFIX):
                return Path(folder).name[:-len(SUFFIX)]
        if self.from_scratch:   # (the stack's name, not '<stack>_edited', which may hold edits of NeuroInfo's registration;
            if getattr(self, "_scratch_name", None) is None:            # if that is one of NeuroInfo's folders, '<stack> 2', ...;
                stem = self.reg.stack_name or Path(self.jpx_path).stem  # looked for once: every state() asks)
                self._scratch_name = next((m for m in [stem] + [f"{stem} {i}" for i in range(2, 100)]
                                           if not self._folder_check(m)["error"]), stem)
            return self._scratch_name
        return self.output_folder().name[:-len(SUFFIX)]

    @property
    def from_scratch(self):
        """Whether this started from no transforms (atlas_step5.scratch_folder: a folder name that is never made)."""
        return Path(self.base_folder).name.endswith(" (from scratch)")

    def save_target(self, name):
        """The folder a name (SUFFIX added) means: beside the JPX. ValueError says what is wrong with the name."""
        name = (name or "").strip()
        if name.lower().endswith(SUFFIX):
            name = name[:-len(SUFFIX)]
        if not name:
            raise ValueError("Type a name.")
        bad = sorted(set(name) & BAD_NAME_CHARS)
        if bad or name.endswith(".") or name.endswith(" "):
            raise ValueError("A name cannot contain " + " ".join(bad) if bad else "A name cannot end with a dot or a space.")
        return Path(self.jpx_path).parent / (name + SUFFIX)

    def save_check(self, name):
        """What saving under `name` would do: {"folder", "exists" (something there is replaced or removed), "ours", "error",
        "note" (what to know before replacing), "writes" (the files, in words)}: the transforms, and the cells with them
        (detect_session.save_check). Both Save as dialogs show these (the page's, and atlas_step5.save_as_from_window)."""
        check = dict(self._folder_check(name), note="", writes="")
        if check["error"]:
            return check
        folder = Path(check["folder"])
        det = self.cells() if self.cells is not None else None
        cells = det.save_check(points_path(folder)) if det is not None else {"exists": False, "error": "", "note": "", "writes": ""}
        check["exists"] = check["exists"] or cells["exists"]
        check["error"] = cells["error"]
        check["note"] = " ".join(t for t in ("This name was saved before: saving replaces it." if check["exists"] else "", cells["note"]) if t)
        check["writes"] = f"{folder.name} (the transforms, one file per section)" + (f" and {cells['writes']}" if cells["writes"] else "")
        return check

    def _folder_check(self, name):
        try:
            folder = self.save_target(name)
        except ValueError as e:
            return {"folder": "", "exists": False, "ours": False, "error": str(e)}
        exists = folder.is_dir() and any(aa.FILE_RE.match(p.name) for p in folder.iterdir())
        ours = is_ours(folder)
        error = "" if not exists or ours else ("That is one of NeuroInfo's folders: Step 6 never writes into those. "
                                               "Choose another name.")
        return {"folder": str(folder), "exists": exists, "ours": ours, "error": error}

    def anchor_doc(self, stack_name=None):
        """ANCHOR_FILE's text for the anchors as they are now (saved or not): which sections, anchors hold, each one's scale.
        Written beside the transforms by save, and by the cells export (detect_session.export_neuroinfo)."""
        with self.lock:
            anchors = list(self.anchors)
            return json.dumps({"stack": stack_name or self.reg.stack_name, "anchors": anchors, "anchors_hold": self.anchors_hold,
                               "scale": {str(a): [float(x) for x in self.anchor_scale.get(a, (1.0, 1.0))] for a in anchors},
                               "angle": {str(a): [float(x) for x in self.anchor_angle.get(a, (0.0, 0.0))] for a in anchors},
                               "note": "Step 6 of the section assembler: which sections are anchors. NeuroInfo does not use this file."},
                              indent=1)

    def save(self, name=None, overwrite=False):
        """Writes every section's ITK file into the output folder (eight at a time: a network drive costs a request per
        file), and the kept cells beside it (detect_session.save_prepare: <name>_points.csv, which opens with the folder): the default '<stack>_edited_transforms', or `name` + SUFFIX, beside the JPX. NeuroInfo's own folders are never
        written to; one saved before is written over only with overwrite. Returns the folder."""
        if name is not None:
            check = self.save_check(name)
            if check["error"]:
                raise ValueError(check["error"])
            if check["exists"] and not overwrite:
                raise ValueError(f"{Path(check['folder']).name} exists already.")
        folder = self.output_folder() if name is None else self.save_target(name)
        snap = self.snapshot_now()
        name = snap["reg"].stack_name
        texts = [(folder / f"{name}s{n:08d}.txt", aa.transform_text(s)) for n, s in sorted(snap["reg"].sections.items())]
        det = self.cells() if self.cells is not None else None
        job = det.save_prepare(points_path(folder), snap["reg"]) if det is not None else None     # (refused: before anything is written)
        folder.mkdir(parents=True, exist_ok=True)
        with ThreadPoolExecutor(8) as pool:
            list(pool.map(lambda pt: pt[0].write_text(pt[1], encoding="latin-1", newline="\r\n"), texts))
        (folder / ANCHOR_FILE).write_text(snap["anchor_doc"], encoding="utf-8")
        if job is not None:
            det.save_write(job)
        self.save_folder = str(folder)
        self.mark_saved(folder, snap)
        return str(folder)

    def snapshot_now(self):
        """The transforms as they are now, all of one moment, to write and then mark_saved."""
        with self.lock:
            return {"reg": copy.deepcopy(self.reg), "anchors": list(self.anchors), "hold": self.anchors_hold, "ap_shift": self.ap_shift,
                    "spacing": self.spacing, "anchor_doc": self.anchor_doc(self.reg.stack_name)}

    def mark_saved(self, folder, snap):
        """`folder` holds the transforms as they were at `snap` (written by save, or by an export of everything): they count as
        saved, unless edited since, and the stack opens with that folder next time."""
        with self.lock:
            self.saved_to = str(folder)
            self.saved_state = ({n: _copy(s) for n, s in snap["reg"].sections.items()}, snap["ap_shift"], snap["spacing"])
            self.original_anchors, self.original_hold = snap["anchors"], snap["hold"]
            self.dirty = self._differs()
            if not self.dirty:
                if self._autosave_timer is not None:
                    self._autosave_timer.cancel()
                self._set_aside()                  # (edits still offered back are other edits: they stay offered)
                self._remove_autosave()
        _add_saved_folder(folder)
        if self.on_saved is not None:
            try:
                self.on_saved(folder)
            except Exception:
                pass

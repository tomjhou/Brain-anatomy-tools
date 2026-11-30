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
  spacing             the distance between sections (um); the middle section stays where it is
The last two have no field of their own in NeuroInfo's files: they are written into each section's t_z (its shift
along the stack axis, in experiment um, before the scale), so the files carry them exactly.

Per section: its rotation in its own plane (Rz) and its shift (t_x, t_y). Moving a section by (du, dv) in the 2D view's
plane frame solves for the t that does it; rotating keeps the section's centre (its pivot) where it is.

Undo: a snapshot before each gesture (a whole drag is one) or each typed value. Work in progress is saved every second
or so to the picture cache (atlas_edits_<key>.json) and offered back when the stack is opened again with the same
transforms; saving the transforms removes it. Edits offered back but not restored (yet) are moved aside to
atlas_edits_<key>_earlier.json before this session's own are kept, so working on without restoring never writes over
them; unsaved_edits() lists them all, for the page and the transforms chooser to point at."""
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


def _autosave_files(cache_dir):
    return sorted(Path(cache_dir).glob("atlas_edits_*.json"))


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


class RegistrationEditor:
    """Edits `reg` (an atlas_alignment.Registration) in place. `pivots` {section number: experiment um (x, y, z)}: each
    section's centre (it stays put when the section is rotated). `frame` (4x4, atlas -> u, v, w): the 2D view's plane frame,
    in which moves arrive. `key`: what the autosave belongs to (the JPX and the folder the transforms came from)."""

    def __init__(self, reg, pivots, frame, jpx_path, base_folder, cache_dir, on_saved=None):
        self.reg = reg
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
        self.undo, self.gesture = [], None
        self.dirty = False
        self.saved_to = ""
        key = hashlib.sha1(f"{self.jpx_path.lower()}|{self.base_folder.lower()}".encode()).hexdigest()[:16]
        self.autosave_path = Path(cache_dir) / f"atlas_edits_{key}.json"
        self.earlier_path = Path(cache_dir) / f"atlas_edits_{key}_earlier.json"
        self._autosave_timer = None
        self.pending_restore = ""      # (the time of the edits offered back, while they are; their file: restore_path)
        self.restore_path = None
        for p in (self.autosave_path, self.earlier_path):
            try:
                if p.is_file():
                    self.pending_restore = json.loads(p.read_text(encoding="utf-8")).get("time", "") or "earlier"
                    self.restore_path = p
                    break
            except (OSError, ValueError):
                pass
        # (unsaved edits made on other transforms of this JPX: the page says where, so that they are not forgotten)
        here = os.path.normcase(os.path.abspath(self.base_folder))
        try:
            self.elsewhere = [{"folder": f, "name": Path(f).name, "time": t}
                              for k, (f, t) in sorted(unsaved_edits(self.jpx_path, cache_dir).items(), key=lambda kv: kv[1][1],
                                                      reverse=True) if k != here]
        except OSError:
            self.elsewhere = []

    # ---- reading the numbers -------------------------------------------------------------------------------------
    def globals(self):
        s = self.reg.sections[self.middle]
        return {"altitude": -math.degrees(2 * math.asin(max(-1.0, min(1.0, s.versor[0])))),
                "azimuth": -math.degrees(2 * math.asin(max(-1.0, min(1.0, s.versor[1])))),
                "scale_x": 100 * float(s.scale[0]), "scale_y": 100 * float(s.scale[1]),
                "ap_shift": self.ap_shift, "spacing": self.spacing}

    def section_state(self, n):
        if n not in self.reg.sections:
            return None
        s = self.reg.sections[n]
        pivot = self._frame_point(n, self.pivots.get(n))
        return {"number": n, "rotation": s.in_plane_deg, "shift_x": float(s.shift[0]), "shift_y": float(s.shift[1]),
                "changed": not self._same_section(n), "pivot": [float(pivot[0]), float(pivot[1])] if pivot is not None else None}

    def state(self, n=None):
        with self.lock:
            return {"globals": self.globals(), "section": self.section_state(n) if n is not None else None,
                    "dirty": self.dirty, "can_undo": bool(self.undo), "saved_to": self.saved_to,
                    "pending_restore": self.pending_restore, "elsewhere": self.elsewhere,
                    "save_name": self.default_save_name(), "save_suffix": SUFFIX, "save_dir": str(Path(self.jpx_path).parent)}

    def _same_section(self, n):
        a, b = self.reg.sections[n], self.original[n]
        return abs(a.versor[2] - b.versor[2]) < 1e-12 and np.allclose(a.shift[:2], b.shift[:2], atol=1e-9)

    def _frame_point(self, n, e):
        if e is None:
            return None
        p = self.reg.experiment_to_atlas(n, np.asarray(e, float))[0]
        return self.frame[:3, :3] @ p + self.frame[:3, 3]

    # ---- changing them -------------------------------------------------------------------------------------------
    def apply(self, op, n=None):
        """One edit from the page: {"op": ..., ...}. Returns the new state (with section n's)."""
        with self.lock:
            kind = op.get("op")
            if kind == "undo":
                if self.undo:
                    self._restore_snapshot(self.undo.pop())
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
                self.restore_path, self.pending_restore = None, ""
                return self.state(n)
            if kind in ("global", "move", "rotate", "set_section", "reset_section", "reset_all"):
                g = op.get("gesture")
                if g is None or g != self.gesture:            # (a whole drag is one undo step)
                    self.undo.append(self._snapshot())
                    del self.undo[:-UNDO_MAX]
                self.gesture = g
                if kind == "global":
                    self._set_global(op.get("key"), float(op.get("value")))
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
                if kind == "reset_all":
                    for m in self.reg.sections:
                        self._reset_section(m)
                self._changed()
            return self.state(n)

    def _set_global(self, key, value):
        if key not in GLOBAL_KEYS:
            raise ValueError(f"unknown setting {key!r}")
        if key in ("altitude", "azimuth"):
            i = 0 if key == "altitude" else 1
            v = math.sin(math.radians(-value) / 2)
            for s in self.reg.sections.values():
                s.versor[i] = v
        elif key in ("scale_x", "scale_y"):
            i = 0 if key == "scale_x" else 1
            for s in self.reg.sections.values():
                s.scale[i] = max(value, 1.0) / 100
        else:
            if key == "ap_shift":
                self.ap_shift = value
            else:
                self.spacing = max(value, 1.0)
            self._set_depths()

    def _set_depths(self):
        """Every section's t_z from NeuroInfo's, the AP shift and the spacing (the middle section keeps its place)."""
        sign = 1.0 if self.reg.z_spacing_um > 0 else -1.0
        for n, s in self.reg.sections.items():
            k = (s.flip @ s.tilt_matrix @ np.diag(s.scale))[2, 2]        # (atlas AP um per experiment um along the stack)
            s.shift[2] = (self.tz0[n] + sign * (self.spacing - self.spacing0) * (n - self.middle)
                          + (self.ap_shift / k if abs(k) > 1e-9 else 0.0))

    def _move(self, n, du, dv):
        s = self.reg.sections[n]
        J = self.frame[:2, :3] @ s.flip @ s.tilt_matrix @ np.diag(s.scale)[:, :2]   # (t_x, t_y) -> (u, v)
        s.shift[:2] += np.linalg.solve(J, np.array([du, dv]))

    def _rotate(self, n, angle, in_frame):
        """Rotate section n about its pivot: by `angle` as seen in the 2D view's frame (in_frame), or in its own plane."""
        s = self.reg.sections[n]
        if in_frame:                                 # (which way the frame shows a turn of the section: the flip mirrors it)
            J = self.frame[:2, :3] @ s.flip @ s.tilt_matrix @ np.diag(s.scale)[:, :2]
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

    def _snapshot(self):
        return ({n: _copy(s) for n, s in self.reg.sections.items()}, self.ap_shift, self.spacing)

    def _restore_snapshot(self, snap):
        sections, self.ap_shift, self.spacing = snap
        for n, s in sections.items():
            self.reg.sections[n] = _copy(s)

    def _changed(self):
        self.dirty = any(not self._same_all(n) for n in self.reg.sections) or self.ap_shift != 0 or self.spacing != self.spacing0
        self._schedule_autosave()

    def _same_all(self, n):
        a, b = self.reg.sections[n], self.original[n]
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

    def _autosave(self):
        with self.lock:
            self._set_aside()
            if not self.dirty:
                self._remove_autosave()
                return
            doc = {"jpx": self.jpx_path, "base": self.base_folder, "time": time.strftime("%Y-%m-%d %H:%M"),
                   "ap_shift": self.ap_shift, "spacing": self.spacing,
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
        self.undo.append(self._snapshot())
        for key, d in doc.get("sections", {}).items():
            s = self.reg.sections.get(int(key))
            if s is not None:
                s.versor[:] = d["versor"]
                s.shift[:] = d["shift"]
                s.scale[:] = d["scale"]
        self.ap_shift, self.spacing = float(doc.get("ap_shift", 0.0)), float(doc.get("spacing", self.spacing0))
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
        """The Save transforms as dialog's name (without SUFFIX): where these were saved last, or the folder they came from if
        Step 6 saved it, else '<stack>_edited'."""
        for folder in (self.saved_to, self.base_folder):
            if folder and is_ours(folder) and Path(folder).name.endswith(SUFFIX):
                return Path(folder).name[:-len(SUFFIX)]
        return self.output_folder().name[:-len(SUFFIX)]

    def save_target(self, name):
        """The folder a name (SUFFIX added) means: beside the JPX. ValueError says what is wrong with the name."""
        name = (name or "").strip()
        if name.lower().endswith(SUFFIX):
            name = name[:-len(SUFFIX)]
        if not name:
            raise ValueError("Type a name for the folder.")
        bad = sorted(set(name) & BAD_NAME_CHARS)
        if bad or name.endswith(".") or name.endswith(" "):
            raise ValueError("A folder name cannot contain " + " ".join(bad) if bad else "A folder name cannot end with a dot or a space.")
        return Path(self.jpx_path).parent / (name + SUFFIX)

    def save_check(self, name):
        """What saving under `name` would do: {"folder", "exists" (it holds transforms already), "ours", "error"}."""
        try:
            folder = self.save_target(name)
        except ValueError as e:
            return {"folder": "", "exists": False, "ours": False, "error": str(e)}
        exists = folder.is_dir() and any(aa.FILE_RE.match(p.name) for p in folder.iterdir())
        ours = is_ours(folder)
        error = "" if not exists or ours else ("That is one of NeuroInfo's folders: Step 6 never writes into those. "
                                               "Choose another name.")
        return {"folder": str(folder), "exists": exists, "ours": ours, "error": error}

    def save(self, name=None, overwrite=False):
        """Writes every section's ITK file into the output folder (eight at a time: a network drive costs a request per
        file): the default '<stack>_edited_transforms', or `name` + SUFFIX, beside the JPX. NeuroInfo's own folders are never
        written to; one saved before is written over only with overwrite. Returns the folder."""
        if name is not None:
            check = self.save_check(name)
            if check["error"]:
                raise ValueError(check["error"])
            if check["exists"] and not overwrite:
                raise ValueError(f"{Path(check['folder']).name} exists already.")
        with self.lock:
            folder = self.output_folder() if name is None else self.save_target(name)
            folder.mkdir(parents=True, exist_ok=True)
            name = self.reg.stack_name
            items = sorted(self.reg.sections.items())
            texts = [(folder / f"{name}s{n:08d}.txt", aa.transform_text(s)) for n, s in items]
        with ThreadPoolExecutor(8) as pool:
            list(pool.map(lambda pt: pt[0].write_text(pt[1], encoding="latin-1", newline="\r\n"), texts))
        with self.lock:
            self.saved_to = str(folder)
            self.dirty = False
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
        return str(folder)

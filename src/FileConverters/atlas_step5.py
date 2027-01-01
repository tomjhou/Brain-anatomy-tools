"""Step 6 of the section assembler (after step 5, exporting the JPX): the aligner's stack placed in the atlas (atlas_view3d), with NeuroInfo's atlas
registration (atlas_alignment). The aligner calls:

    open_atlas_view(app)     menu "Step 6: sections in the atlas (3D)" and the button "Step 6: View in the atlas (3D)"
    after_redraw(app)        at the end of every redraw: sends moved sections and the current one (cheap)
    close_atlas_view(app)    when the aligner closes

Which NeuroInfo section is which: section n of the transforms is the stack's n-th section (placeholders count), as the
JPX was when NeuroInfo registered it. Edits made in the aligner since then move the sections in 3D with them (the
transforms are on top of the stack's placement), but a reordered stack no longer matches: that is warned about.
"""
import gc
import os
import threading
import time
from pathlib import Path

import numpy as np
from tkinter import messagebox, simpledialog

import atlas_alignment as aa
import atlas_view3d as v3
from modal import hold_input

REBUILD_CHECK_MS = 3000     # how often to look for section pictures that arrived since the 3D view was made


def _settings_key(stack):
    jpx = v3.stack_jpx(stack)
    return os.path.normcase(os.path.abspath(jpx)) if jpx else ""


def _remembered_folder(stack):
    import jpx_aligner as ja
    folder = ja.load_settings().get("atlas_transforms", {}).get(_settings_key(stack))
    return Path(folder) if folder and (Path(folder).is_dir() or is_scratch(folder)) else None


def _remembered_folder_of(jpx_path):
    import jpx_aligner as ja
    key = os.path.normcase(os.path.abspath(jpx_path))
    folder = ja.load_settings().get("atlas_transforms", {}).get(key)
    return Path(folder) if folder and (Path(folder).is_dir() or is_scratch(folder)) else None


SCRATCH_SUFFIX = " (from scratch)"


def scratch_folder(stack):
    """What a registration started from scratch is known by (the transforms chooser's "Start from scratch"): a folder name that
    is never made ('<stack> (from scratch)' beside the JPX); unsaved edits on it are kept and offered back by it, as for a real
    one. Saving writes a real folder, as always."""
    p = Path(v3.stack_jpx(stack)) if v3.stack_jpx(stack) else Path(stack.folder) / "stack"
    return p.parent / (p.stem + SCRATCH_SUFFIX)


def is_scratch(folder):
    return folder is not None and Path(folder).name.endswith(SCRATCH_SUFFIX) and not Path(folder).is_dir()


def _from_chooser(stack, folder):
    """The chooser's answer as (folder, restore): SCRATCH (the Start from scratch button: a fresh start) becomes
    scratch_folder(stack) with restore False; a folder chosen in the list (its "From scratch (unsaved edits)" row too) has
    restore True: its unsaved edits, if it has any, are restored by themselves (StackInAtlas.start_editing)."""
    import transform_chooser
    if folder is transform_chooser.SCRATCH:
        return scratch_folder(stack), False
    return folder, folder is not None


def scratch_registration(stack, px, z0, dz):
    """A plain registration of every section of the stack (atlas_alignment.scratch_registration)."""
    name = Path(v3.stack_jpx(stack)).stem if v3.stack_jpx(stack) else "stack"
    return aa.scratch_registration([sec.index + 1 for sec in stack.sections], name, px, z0, dz,
                                   stack.canvas_w * stack.pixel_um / px if px else stack.canvas_w,
                                   stack.canvas_h * stack.pixel_um / px if px else stack.canvas_h)


def _remember_folder(stack, folder):
    """The folder used, for the chooser's "(used last time)": a start from scratch too (its row, while it has unsaved edits)."""
    import jpx_aligner as ja
    known = ja.load_settings().get("atlas_transforms", {})
    known = known if isinstance(known, dict) else {}
    known[_settings_key(stack)] = str(folder)
    ja.save_settings(atlas_transforms=known)


def stack_geometry(stack):
    """(pixel um, z of the first section, spacing (negative: NeuroInfo stacks go down in z), where it came from)."""
    xml = Path(stack.jpx_path).with_suffix(".xml") if stack.jpx_path else None
    if xml is not None and xml.is_file():
        try:
            px, z0, dz, _ = aa.read_stack_geometry(xml)
            if px and dz:
                return px, z0 or 0.0, dz, xml.name
        except OSError:
            pass
    dz = -abs(stack.z_spacing_um) if stack.z_spacing_um else None
    return stack.pixel_um, 0.0, dz, "the JPX"


def read_in_background(folder, stack, report, done):
    """(worker thread) NeuroInfo's transforms in `folder` and the stack's geometry (both read from what may be a network
    drive, slowly), then done(reg, geometry, error) through the caller's queue. report(done, total) as files are read.
    A scratch folder (is_scratch): reg is None, to be made by scratch_registration once the spacing is known."""
    def work():
        try:
            reg = None if is_scratch(folder) else aa.read_transforms(folder, progress=report)
            geometry = stack_geometry(stack)
        except (OSError, ValueError) as e:
            done(None, None, e)
            return
        done(reg, geometry, None)
    threading.Thread(target=work, daemon=True, name="atlas-read").start()


def load_other_transforms(root, call, status, sia, stack):
    """(Tk thread) The Step 6 page's "Load transforms...": find the stack's transform folders (worker), ask which (the list
    even for one; "Another folder..." browses), read it (worker), then put the sections where it says (sia.use_registration),
    keeping their pictures. Atlas edits not saved: saved or thrown away first, asked once the new transforms are read (nothing is
    set aside for later; user, 2026-12-30). call(fn) runs fn on the Tk thread; status(text, busy) shows how it goes."""
    if getattr(sia, "_loading_transforms", False):
        return
    sia._loading_transforms = True
    view = sia.view
    # The start window's Step 6 minimizes its window once the page is open. A dialog made transient for a minimized window
    # is minimized with it (Tk: a transient window takes its master's state when first shown), so the list never appeared.
    # The window comes back while this runs (its status line says how it goes) and is minimized again afterwards.
    try:
        was_minimized = root.state() in ("iconic", "withdrawn")
        if was_minimized:
            root.deiconify()
            root.lift()
    except Exception:
        was_minimized = False

    def finish(message="", ok=False):
        sia._loading_transforms = False
        status(message, False)
        if not ok:
            view._broadcast({"kind": "transforms", "message": message})
        if was_minimized:
            try:
                root.iconify()
            except Exception:
                pass

    status("Looking for the atlas transforms of this stack...", True)

    def find():
        try:
            folders = v3.find_transform_folders(v3.stack_jpx(stack)) if v3.stack_jpx(stack) else []
        except OSError:
            folders = []
        call(lambda: choose(folders))

    def choose(folders):
        import transform_chooser
        status("Choose the atlas transforms (in the Section Assembler's window)...", False)
        folder, restore = _from_chooser(stack, transform_chooser.choose_transform_folder(
            root, v3.stack_jpx(stack) or stack.folder, folders, sia.transforms_folder,
            open_folder=None if is_scratch(sia.transforms_folder) else sia.transforms_folder))
        if folder is None:
            finish("")
            return
        status("Starting from scratch..." if is_scratch(folder) else f"Reading the atlas transforms in {folder.name}...", True)
        read_in_background(folder, stack, lambda i, n: None,
                           lambda reg, geometry, error: call(lambda: use(folder, reg, geometry, error, restore)))

    def use(folder, reg, geometry, error, restore):
        if error is not None:
            messagebox.showerror("Step 6", f"Couldn't read the transforms in\n{folder}\n\n{error}", parent=root)
            finish(f"Couldn't read the transforms in {folder.name}")
            return
        px, z0, dz, _source = geometry
        dz = dz or sia.reg.z_spacing_um
        if reg is None:
            reg = scratch_registration(stack, px, z0, dz)
        reg.pixel_um, reg.z0_um, reg.z_spacing_um = px, z0, dz
        editor = sia.editor
        if editor is not None and editor.dirty:
            status("Your atlas edits are not saved: save or discard them (in the Section Assembler's window)...", False)
            _bring_forward(root)                            # (reading may have taken a while: back in the browser by now)
            name = "a start from scratch" if is_scratch(folder) else Path(folder).name
            if not ok_to_leave_edits(root, sia, f"throws the transforms away for good, and loads {name}.", cells=False):
                finish("")
                return
            same = lambda p: os.path.normcase(os.path.abspath(p))
            if editor.final is None and editor.saved_to and same(editor.saved_to) == same(folder):
                # (just saved into the very folder to load: what was read of it is what it held before)
                read_in_background(folder, stack, lambda i, n: None,
                                   lambda reg, geometry, error: call(lambda: use(folder, reg, geometry, error, restore)))
                return
        _remember_folder(stack, folder)
        sia.use_registration(reg, folder, restore=restore)
        finish("Started from scratch" if is_scratch(folder) else f"Atlas transforms from {folder.name}", ok=True)
        problems = sia.mismatch()
        if problems:
            messagebox.showwarning("Step 6: the transforms may not fit this stack",
                                   "These atlas transforms may not fit this stack:\n\n- " + "\n- ".join(problems), parent=root)

    threading.Thread(target=find, daemon=True, name="atlas-find").start()


def _colorizer(app):
    """A colorize(img) that works off the Tk thread: the channel settings as they are now."""
    levels = [(bool(vis.get()), float(lo.get()), float(hi.get())) for vis, lo, hi in app.chan_vars]
    return colorizer(levels, app.stack.channel_info)


def colorizer(levels, channel_info):
    """colorize(img) -> RGB 0..1 for levels [(visible, low, high)] per channel, in the channels' colors."""
    colors = [np.array(c.color, np.float32) / 255 for c in channel_info]

    def colorize(img):
        rgb = np.zeros(img.shape[:2] + (3,), np.float32)
        for c, (vis, lo, hi) in enumerate(levels):
            if c < img.shape[2] and vis and c < len(colors):
                rgb += np.clip((img[..., c] - lo) / max(hi - lo, 1), 0, 1)[..., None] * colors[c]
        return np.clip(rgb, 0, 1)
    return colorize


# ---- a stack not exported yet: Step 6 files its work by the JPX it is to be exported to ----------------------------------------
# The JPX export takes long, so Step 6 can be used before it: the stack is given the name and place of its JPX-to-be (asked once,
# kept in the section project as planned_jpx), and Step 6 treats that path as the stack's JPX (atlas_view3d.stack_jpx): its
# transforms are saved beside it, named as NeuroInfo names them for that JPX, and its unsaved edits are filed by it. The export
# suggests that name; exported under another, rename_step6_work renames what Step 6 made to go with the JPX (asked first).

def _project_of(app):
    import section_project as sp
    proj = getattr(app, "project_obj", None)
    if proj is None and getattr(app, "project_path", ""):
        try:
            proj = sp.Project.load(app.project_path)
        except (OSError, ValueError):
            proj = None
    return proj


def planned_jpx_of(app):
    """The JPX the open stack is to be exported to, if it was named ("" if not)."""
    proj = _project_of(app)
    return (proj.planned_jpx if proj is not None else "") or getattr(app.stack, "planned_jpx", "") or ""


def set_planned_jpx(app, path):
    """Note `path` as the stack's JPX-to-be: on the stack (for Step 6) and in its section project (kept for next time)."""
    app.stack.planned_jpx = path
    proj = _project_of(app)
    if proj is not None and getattr(app, "project_path", ""):
        proj.planned_jpx = path
        try:
            proj.save(app.project_path)
            app.project_obj = proj
        except OSError:
            pass


OUTPUT_FOLDER = "JhouSectionAssembler"     # (below a project's folder: the JPX and what Step 6 saves beside it, apart from the scans)


def suggested_jpx_name(app):
    """(folder, name) offered for the JPX-to-be: for a stack made from a section project, the project's folder's OUTPUT_FOLDER
    (the project file itself stays beside the scans, the .xlef for Leica), named after the Leica project's .xlef and brain folder,
    else after the section project; else the stack's folder and reconstructionN. The folder may not exist yet: see
    make_folder_for_dialog."""
    import section_project as sp
    proj = _project_of(app)
    folder = os.path.join(proj.folder(), OUTPUT_FOLDER) if proj is not None and proj.slides else app.stack.folder
    if proj is not None and proj.slides and sp.is_leica(proj.slides[0].path):
        import leica_images
        return folder, leica_images.stack_name(proj.slides[0].path) + ".jpx"
    if proj is not None and proj.path and proj.path.endswith(sp.PROJECT_SUFFIX):
        return folder, os.path.basename(proj.path)[:-len(sp.PROJECT_SUFFIX)] + ".jpx"
    return folder, ns_next_free_name(folder)


def make_folder_for_dialog(folder):
    """A save dialog starts in `folder` only if it exists: made if it is missing. Returns a function that removes it again if it
    is still empty (call it after the dialog: a canceled one, or a file put elsewhere, leaves no empty folder behind)."""
    if not folder or os.path.isdir(folder):
        return lambda: None
    try:
        os.makedirs(folder)
    except OSError:
        return lambda: None

    def tidy():
        try:
            if os.path.isdir(folder) and not os.listdir(folder):
                os.rmdir(folder)
        except OSError:
            pass
    return tidy


def ns_next_free_name(folder):
    import neuroinfo_stack as ns
    return ns.next_free_name(folder)


def ask_planned_jpx(app):
    """(Tk thread) A stack not exported yet, opened in Step 6: its JPX-to-be, asked for once (then kept in the project). None if
    the user cancelled."""
    known = planned_jpx_of(app)
    if known:
        app.stack.planned_jpx = known
        return known
    from tkinter import filedialog
    folder, name = suggested_jpx_name(app)
    messagebox.showinfo(
        "Step 6: name the stack",
        "This stack hasn't been exported to a JPX yet. Step 6 can be used before the export: it needs only the name the JPX will "
        "have, so that the atlas transforms it saves (beside the JPX, named as NeuroInfo names them) and its unsaved edits go "
        "with that JPX once it is made.\n\nChoose the JPX's name and folder in the next dialog (nothing is written now). The "
        "export (step 5) will suggest the same name.", parent=app.root)
    tidy = make_folder_for_dialog(folder)
    while True:
        chosen = filedialog.asksaveasfilename(parent=app.root, title="Step 6: the name of this stack's JPX (to be exported)",
                                              initialdir=folder, initialfile=name, defaultextension=".jpx",
                                              confirmoverwrite=False, filetypes=[("JPX stacks", "*.jpx")])
        if not chosen:
            tidy()
            return None
        chosen = os.path.normpath(chosen)
        if not chosen.lower().endswith(".jpx"):
            chosen += ".jpx"
        if os.path.exists(chosen):
            messagebox.showinfo("Step 6: name the stack", f"A JPX of this name exists already:\n\n{chosen}\n\nChoose another name "
                                "(the export would replace that file, and its NeuroInfo transforms are not this stack's).",
                                parent=app.root)
            folder, name = os.path.dirname(chosen), os.path.basename(chosen)
            continue
        set_planned_jpx(app, chosen)
        if os.path.normcase(os.path.dirname(chosen)) != os.path.normcase(os.path.normpath(folder)):
            tidy()          # (put elsewhere: the suggested folder goes if it was made for nothing; the chosen one stays, for Step 6's saves)
        return chosen


def step6_work_of(jpx_path):
    """What Step 6 made for a stack filed by `jpx_path`: (transforms folders it saved beside it, its unsaved-edit files in the
    cache). Only folders Step 6 saved (its anchors file, or noted as saved: atlas_edit.is_ours), never NeuroInfo's."""
    import atlas_edit as ae
    import json
    jpx = Path(jpx_path)
    stem = jpx.stem
    folders = []
    try:
        for d in sorted(jpx.parent.iterdir()):
            if not d.is_dir() or not d.name.endswith(ae.SUFFIX):
                continue
            mine = (d / ae.ANCHOR_FILE).is_file() or ae.is_ours(d)
            if mine and any(f.name.startswith(stem + "s") and f.suffix == ".txt" for f in d.iterdir()):
                folders.append(d)
    except OSError:
        pass
    key = os.path.normcase(os.path.abspath(str(jpx_path)))
    saves = []
    for p in ae._autosave_files(v3.CACHE_DIR):
        try:
            doc = json.loads(p.read_text(encoding="utf-8"))
            if os.path.normcase(os.path.abspath(doc.get("jpx", ""))) == key:
                saves.append(p)
        except (OSError, ValueError, TypeError):
            continue
    return folders, saves


def _refit_points(folder, change):
    """The cells saved beside a transforms folder of Step 6's (<name>_points.csv, with our settings file), after the stack's canvas
    or its distance between sections changed: change(x, y, z) -> the Experiment um they are at now (their atlas places stay).
    Returns [what was done, ...], and says which other exports of the set are not changed."""
    import hashlib
    import json
    import atlas_edit as ae
    import detect_session
    import marker_settings
    points = ae.points_path(folder)
    side = marker_settings.beside(points)
    done = []
    if points.is_file() and side.is_file():
        try:
            raw = points.read_bytes()
            doc = json.loads(side.read_text(encoding="utf-8"))
            if doc.get("points_sha256") != hashlib.sha256(raw).hexdigest():
                raise ValueError("it was changed since it was saved")
            lines = raw.decode("latin-1").split("\r\n")
            at = lines[1].split(",").index("x")              # (a marker's name with a comma is in quotes: counted from there)
            for i in range(2, len(lines)):
                if not lines[i]:
                    continue
                cut = lines[i].index('"', 1) + 1 if lines[i].startswith('"') else lines[i].index(",")
                while lines[i][cut:cut + 1] == '"':          # ("" in it: a quote)
                    cut = lines[i].index('"', cut + 1) + 1
                f = lines[i][cut:].split(",")
                f[at:at + 3] = [f"{v:.6g}" for v in change(*map(float, f[at:at + 3]))]
                lines[i] = lines[i][:cut] + ",".join(f)
            text = "\r\n".join(lines)
            doc["points_sha256"] = marker_settings.sha(text.encode("latin-1"))
            detect_session._check_not_open([points])
            detect_session._write_replacing(points, text)
            side.write_text(json.dumps(doc, indent=1), encoding="utf-8")
            marker_settings.remember_export(doc)
            done.append(f"{points.name}: its cells too")
        except (OSError, ValueError, IndexError) as e:
            done.append(f"{points.name}: NOT changed ({e})")
    xml = points.with_name(points.name.replace("_points.csv", ".xml"))
    if xml.is_file():
        done.append(f"{xml.name}: not changed (open the set in Step 6 and export it again)")
    return done


def shift_step6_work(jpx_path, d_um, dc_um=(0.0, 0.0)):
    """The export fitted the canvas to the sections: every section moved by d_um (stack um, x right, y up) on the new canvas, and
    the canvas's centre by dc_um. Step 6's work for the stack (step6_work_of) was made on the old canvas, so it is moved back
    to fit: in each section's transform the experiment point e is now e + d, so its shift t becomes t - Rz d (exactly the same
    place in the atlas). Unsaved edits made from scratch sit on a scratch registration centred on the canvas's centre, which moved
    too: t - Rz (d - dc) for those. Returns [what was done, ...]."""
    import json
    d = np.array([float(d_um[0]), float(d_um[1]), 0.0])
    dc = np.array([float(dc_um[0]), float(dc_um[1]), 0.0])
    if not np.any(np.abs(d) > 1e-9):
        return []
    folders, saves = step6_work_of(jpx_path)
    done = []
    for f in folders:
        try:
            reg = aa.read_transforms(f)
            for s in reg.sections.values():
                s.shift = np.asarray(s.shift, float) - s.in_plane_matrix @ d
            aa.write_transforms(reg, f)
            done.append(f"{f.name}: moved to fit the exported canvas")
            done += _refit_points(f, lambda x, y, z: (x + d[0], y + d[1], z))
        except (OSError, ValueError) as e:
            done.append(f"{f.name}: not moved ({e})")
    for p in saves:
        try:
            doc = json.loads(p.read_text(encoding="utf-8"))
            g = d - dc if is_scratch(doc.get("base", "")) else d
            for sd in doc.get("sections", {}).values():
                Rz = aa.versor_matrix(0.0, 0.0, float(sd["versor"][2]))
                sd["shift"] = (np.asarray(sd["shift"], float) - Rz @ g).tolist()
            p.write_text(json.dumps(doc), encoding="utf-8")
            done.append("unsaved Step 6 edits: moved to fit the exported canvas")
        except (OSError, ValueError, TypeError, KeyError) as e:
            done.append(f"unsaved Step 6 edits: not moved ({e})")
    return done


def respace_step6_work(jpx_path, old_um, new_um):
    """The distance between sections changed from old_um to new_um (the stack's; NeuroInfo stacks go down in z, so section n
    is at z0 - spacing (n - 1)): Step 6's work for the stack (step6_work_of) is moved back to fit, every section staying
    exactly where it is in the atlas. In the model, atlas = F (Rtilt S (Rz (e - c) + t) + c) + f, Rz turns about the stack
    axis, so only e_z + t_z counts along it: section n's z moved by dn = -(new - old)(n - 1), and its t_z becomes t_z - dn.
    Unsaved edits: their sections' t_z the same (a start from scratch is centred on the middle section, whose z moved too:
    t_z - (dn - d_middle) for those); the spacing setting stays (what the sections are spaced at), so the baselines (tz0) take
    off only d_middle (none from scratch), and each anchor's depth dn - d_middle (as atlas_edit.RegistrationEditor.respace).
    Returns [what was done, ...]."""
    import json
    old, new = abs(float(old_um)), abs(float(new_um))
    if not old or not new or abs(new - old) < 1e-9:
        return []
    dz = lambda n: -(new - old) * (n - 1)
    folders, saves = step6_work_of(jpx_path)
    done = []
    for f in folders:
        try:
            reg = aa.read_transforms(f)
            for n, s in reg.sections.items():
                s.shift = np.asarray(s.shift, float).copy()
                s.shift[2] -= dz(n)
            aa.write_transforms(reg, f)
            done.append(f"{f.name}: changed to fit")
            done += _refit_points(f, lambda x, y, z: (x, y, z - (new - old) * round(abs(z) / old)))
        except (OSError, ValueError) as e:
            done.append(f"{f.name}: NOT changed ({e})")
    for p in saves:
        try:
            doc = json.loads(p.read_text(encoding="utf-8"))
            numbers = sorted(int(k) for k in doc.get("sections", {}))
            mid = numbers[len(numbers) // 2] if numbers else 1
            g = (lambda n: dz(n) - dz(mid)) if is_scratch(doc.get("base", "")) else dz
            for k, sd in doc.get("sections", {}).items():
                sh = [float(x) for x in sd["shift"]]
                sh[2] -= g(int(k))
                sd["shift"] = sh
            base = dz(mid) - (dz(mid) if is_scratch(doc.get("base", "")) else 0.0)
            doc["tz0"] = {k: float(v) - base for k, v in (doc.get("tz0") or {}).items()}
            doc["anchor_depth"] = {k: float(v) - (dz(int(k)) - dz(mid)) for k, v in (doc.get("anchor_depth") or {}).items()}
            tmp = p.with_suffix(".partial")
            tmp.write_text(json.dumps(doc), encoding="utf-8")
            tmp.replace(p)
            done.append("unsaved Step 6 edits: changed to fit")
        except (OSError, ValueError, TypeError, KeyError) as e:
            done.append(f"unsaved Step 6 edits: NOT changed ({e})")
    return done


def record_spacing(root, stack, um, app=None):
    """Step 6 was opened on a JPX with no distance between sections and asked for it (`um`): for a JPX exported here, it is
    written into the JPX in place (jpx_spacing_patches) and, with the aligner `app`, into its field and the project. Returns
    [what was done]; a JPX that can't take it is said, and Step 6 goes on with `um` all the same."""
    done = []
    jpx = getattr(stack, "jpx_path", "") or ""
    if jpx and os.path.isfile(jpx) and not Path(jpx).with_suffix(".xml").is_file():
        try:
            patch_jpx(jpx, jpx_spacing_patches(jpx, um))
            done.append(f"{os.path.basename(jpx)}: {um:g} µm")
        except (OSError, ValueError) as e:
            messagebox.showwarning("Distance between sections", f"Couldn't write {um:g} µm into {os.path.basename(jpx)}: {e}\n\n"
                                   "Step 6 uses it all the same; NeuroInfo won't see it.", parent=root)
    stack.z_spacing_um = um
    if app is not None and hasattr(app, "var_spacing"):
        app.var_spacing.set(f"{um:g}")
        if getattr(app, "save_project_state", None):
            app.save_project_state(force=True)
    return done


def _spacing_question(stack):
    jpx = getattr(stack, "jpx_path", "") or ""
    text = "Distance between sections (µm)?"
    if jpx and os.path.isfile(jpx) and not Path(jpx).with_suffix(".xml").is_file():
        text += (f"\n\n{os.path.basename(jpx)} has none. It will be written into it, in place (a few bytes; its pictures are not "
                 "touched), for NeuroInfo too.")
    return text


def attach_respace(sia, stack, call, app=None):
    """Step 6's "Distance between sections..." (stage B): change the distance recorded in the JPX while Step 6 is open, every
    section staying where it is in the atlas. GET /spacing: {available, now, average (as placed now: the editor's
    average_spacing), jpx, error (why it can't), theirs (NeuroInfo's own folders, which won't fit)}; POST /spacing {um}: the
    JPX patched in place (jpx_spacing_patches), Step 6's saved work and unsaved-edit files changed to fit
    (respace_step6_work), the open editor too (RegistrationEditor.respace), and the stack, the aligner's field and the
    project (`app`, on the Tk thread through `call`). Only for a JPX exported here, with no NeuroInfo .xml beside it."""
    def problem():
        jpx = getattr(stack, "jpx_path", "") or ""
        if not jpx or not os.path.isfile(jpx):
            return "The stack has no JPX yet: set the distance in Step 4 before exporting."
        if Path(jpx).with_suffix(".xml").is_file():
            return (f"{Path(jpx).with_suffix('.xml').name} beside the JPX records the distance too (NeuroInfo's reconstruction "
                    "file): this works only for stacks exported by the Section Assembler.")
        return None

    def info(query=None, data=None):
        ed = getattr(sia, "editor", None)
        if ed is None:
            return {"available": False}
        jpx = getattr(stack, "jpx_path", "") or ""
        theirs = []
        if jpx and os.path.isfile(jpx):
            mine = {os.path.normcase(str(d)) for d in step6_work_of(jpx)[0]}
            try:
                theirs = [d.name for d, _n, _t in v3.find_transform_folders(jpx) if os.path.normcase(str(d)) not in mine]
            except OSError:
                pass
        avg = ed.average_spacing()
        return {"available": True, "now": abs(float(sia.reg.z_spacing_um or 0.0)), "average": avg,
                "jpx": os.path.basename(jpx), "error": problem(), "theirs": theirs}

    def handle(query, data):
        ed = getattr(sia, "editor", None)
        if ed is None:
            return {"error": "Step 6 isn't editing these transforms."}
        why = problem()
        if why:
            return {"error": why}
        try:
            new = round(float((data or {}).get("um")), 4)
        except (TypeError, ValueError):
            return {"error": "Enter the distance in µm."}
        if not 1.0 <= new < 10000.0:
            return {"error": "The distance must be between 1 and 9999 µm."}
        jpx = stack.jpx_path
        with sia._lock:                                 # (no edit from the page meanwhile)
            old = abs(float(sia.reg.z_spacing_um or 0.0))
            if abs(new - old) < 1e-6:
                return {"error": f"The distance is {old:g} µm already."}
            try:
                patch_jpx(jpx, jpx_spacing_patches(jpx, new))
            except (OSError, ValueError) as e:
                return {"error": f"Couldn't change it in {os.path.basename(jpx)}: {e}. Nothing was changed."}
            done = [f"{os.path.basename(jpx)}: {new:g} µm"]
            flush_edits(sia)                            # (this session's unsaved edits on disk first: changed to fit with the rest)
            done += respace_step6_work(jpx, old, new)
            ed.respace(new)
            ed._autosave()                              # (the open editor's own, over what respace_step6_work made of its file)
            stack.z_spacing_um = new

        def tk_side():                                  # (the aligner's field and the project)
            if app is not None and hasattr(app, "var_spacing"):
                app.var_spacing.set(f"{new:g}")
                if getattr(app, "save_project_state", None):
                    app.save_project_state(force=True)
        call(tk_side)
        if app is not None:
            done.append(f"the project: {new:g} µm")
        out = info()
        out["done"] = done
        return out

    sia.view.routes[("GET", "/spacing")] = info
    sia.view.routes[("POST", "/spacing")] = handle


def _same_length_number(value, length, pad=False):
    """`value` written in exactly `length` characters (more or fewer decimals), or None. pad: spaces in front allowed (JSON)."""
    for d in range(9, -1, -1):
        s = f"{value:.{d}f}"
        if len(s) == length:
            return s
        if len(s) < length and pad:
            return " " * (length - len(s)) + s
    return None


def jpx_spacing_patches(jpx_path, new_um):
    """The bytes to change in a JPX exported here for its distance between sections to be new_um, without writing it again:
    [(file offset, old bytes, new bytes)], each the same length (every image's xmp:SizeZ in the XMP, which NeuroInfo reads,
    and "z_spacing_um" in this program's own alignment data). Raises ValueError if the JPX was not made here, or a value
    does not fit in place."""
    import re
    import neuroinfo_stack as ns
    patches, xmp, ours = [], 0, 0
    with open(jpx_path, "rb") as f:
        for b in ns.read_boxes(jpx_path):
            if b.kind != b"uuid" or b.payload_length <= 16:
                continue
            head = ns.read_payload(f, b, 16)
            if head not in (ns.XMP_UUID, ns.ALIGNER_UUID):
                continue
            data = ns.read_payload(f, b)
            if head == ns.XMP_UUID:
                pattern, pad = rb'xmp:SizeZ="([^"]*)"', False
            else:
                pattern, pad = rb'"z_spacing_um":(\s*[0-9.eE+-]+)', True
            for m in re.finditer(pattern, data):
                old = m.group(1)
                s = _same_length_number(float(new_um), len(old), pad)
                if s is None:
                    raise ValueError(f"{new_um:g} µm does not fit where the JPX keeps {old.decode().strip()}")
                patches.append((b.payload_offset + m.start(1), old, s.encode()))
                if head == ns.XMP_UUID:
                    xmp += 1
                else:
                    ours += 1
    if not ours:
        raise ValueError("this JPX was not exported by the Section Assembler (export it again with the new distance instead)")
    if not xmp:
        raise ValueError("this JPX has no distance between sections recorded for NeuroInfo")
    return patches


def patch_jpx(jpx_path, patches):
    """Write `patches` (jpx_spacing_patches) into the JPX in place, after checking each old value is still there; the old
    bytes are kept in the cache first (respace_backup_*.json), to put back by hand if ever needed."""
    import json
    with open(jpx_path, "r+b") as f:
        for off, old, _new in patches:
            f.seek(off)
            if f.read(len(old)) != old:
                raise ValueError("the JPX changed while this was being done: nothing written")
        try:
            v3.CACHE_DIR.mkdir(parents=True, exist_ok=True)
            (v3.CACHE_DIR / f"respace_backup_{Path(jpx_path).stem}_{time.strftime('%Y%m%d-%H%M%S')}.json").write_text(json.dumps(
                {"jpx": str(jpx_path), "patches": [[off, old.decode("latin-1"), new.decode("latin-1")] for off, old, new in patches]}),
                encoding="utf-8")
        except OSError:
            pass
        for off, _old, new in patches:
            f.seek(off)
            f.write(new)
        f.flush()
        os.fsync(f.fileno())


def change_spacing(app, new=None):
    """The aligner's Tools > "Change the distance between sections..." (asks for the distance), or a new value typed in its
    distance field (`new`): for a stack exported here, the distance is changed in its JPX in place (jpx_spacing_patches: the
    pictures are not touched), in the project, and in what Step 6 made for it (respace_step6_work: every section stays where
    it is in the atlas). Before an export, it is just the field's value. True if it was changed."""
    st = app.stack
    if st is None:
        messagebox.showinfo("Distance between sections", "Open a stack first.", parent=app.root)
        return False
    if getattr(app, "atlas", None) is not None or any(v._server is not None for v in v3._open_views):
        messagebox.showinfo("Distance between sections", "Close Step 6 first: it is showing the stack at the present distance.",
                            parent=app.root)
        return False
    old = float(st.z_spacing_um or 0.0)
    jpx = st.jpx_path if st.jpx_path and os.path.isfile(st.jpx_path) else ""
    work_of = jpx or planned_jpx_of(app)
    if new is None:
        new = simpledialog.askfloat(
            "Distance between sections",
            f"Distance between neighbouring sections, in µm (now {old:g}).\n\nFor sections cut at 40 µm with every 8th kept: 320.",
            parent=app.root, initialvalue=old or None, minvalue=1.0, maxvalue=100000.0)
    if not new or new <= 0 or abs(new - old) < 1e-9:
        return False
    patches = []
    if jpx:
        if Path(jpx).with_suffix(".xml").is_file():
            messagebox.showerror("Distance between sections", f"{Path(jpx).with_suffix('.xml').name} beside the JPX records the "
                                 "distance too (NeuroInfo's reconstruction file): this works only for stacks exported here.",
                                 parent=app.root)
            return False
        try:
            patches = jpx_spacing_patches(jpx, new)
        except (OSError, ValueError) as e:
            messagebox.showerror("Distance between sections", f"Can't change it in {os.path.basename(jpx)}: {e}", parent=app.root)
            return False
    folders, saves = step6_work_of(work_of) if work_of and old else ([], [])
    theirs = []
    if jpx:
        mine = {os.path.normcase(str(d)) for d in folders}
        try:
            theirs = [d.name for d, _n, _t in v3.find_transform_folders(jpx) if os.path.normcase(str(d)) not in mine]
        except OSError:
            pass
    what = ([f"{os.path.basename(jpx)}: the distance it records (in place, a few bytes; its pictures are not touched)"] if jpx else []) + \
           ["the project"] + [f"Step 6's {d.name}: changed so that every section stays where it is in the atlas" for d in folders] + \
           (["unsaved Step 6 edits: the same"] if saves else [])
    text = f"Change the distance between sections from {old:g} to {new:g} µm?\n\n"
    if jpx:
        text += (f"{os.path.basename(jpx)} will be MODIFIED IN PLACE: the file itself is changed, not a copy. Only the "
                 f"distance it records changes (a few bytes); its pictures are not touched. To change it back later, enter "
                 f"{old:g} here again.\n\n")
    text += "This changes:\n- " + "\n- ".join(what)
    if theirs:
        text += ("\n\nNeuroInfo's own transforms are not changed, and won't fit the new distance: " + ", ".join(theirs) + ".")
    if jpx:
        text += ("\n\nCells exported before keep the old distance: export them again from Step 6. NeuroInfo files that refer "
                 "to this JPX by the old distance should be made again too.")
    if not messagebox.askyesno("Distance between sections", text, icon=messagebox.WARNING if jpx else messagebox.QUESTION,
                               default=messagebox.NO if jpx else messagebox.YES, parent=app.root):
        return False
    done = []
    if patches:
        try:
            patch_jpx(jpx, patches)
            done.append(f"{os.path.basename(jpx)}: {new:g} µm")
        except (OSError, ValueError) as e:
            messagebox.showerror("Distance between sections", f"Couldn't change {os.path.basename(jpx)}: {e}\n\nNothing else was "
                                 "changed.", parent=app.root)
            return False
    if old:
        done += respace_step6_work(work_of, old, new)
    st.z_spacing_um = new
    app.var_spacing.set(f"{new:g}")
    if getattr(app, "save_project_state", None):
        app.save_project_state(force=True)
    done.append(f"the project: {new:g} µm")
    messagebox.showinfo("Distance between sections", "Done:\n\n- " + "\n- ".join(done), parent=app.root)
    return True


def rename_step6_work(old_jpx, new_jpx):
    """Rename what Step 6 made for `old_jpx` (step6_work_of) to go with `new_jpx`: each folder named '<old stem>...' becomes
    '<new stem>...' beside the new JPX (if it is free), its files '<old stem>s00000001.txt'... '<new stem>s00000001.txt'..., its
    anchors file names the new stack; unsaved edits are filed by the new JPX (and the transforms folder renamed), and the folder
    remembered as used last for the old JPX is remembered for the new one. Returns [what was done or skipped, ...]."""
    import atlas_edit as ae
    import json
    import marker_settings
    import shutil
    old, new = Path(old_jpx), Path(new_jpx)
    folders, saves = step6_work_of(old_jpx)
    done, moved = [], {}
    for d in folders:
        name = new.stem + d.name[len(old.stem):] if d.name.startswith(old.stem) else d.name
        target = new.parent / name
        if os.path.normcase(str(target)) != os.path.normcase(str(d)) and target.exists():
            done.append(f"{d.name}: not renamed ({name} exists already)")
            continue
        try:
            for f in list(d.iterdir()):
                if f.name.startswith(old.stem + "s") and f.suffix == ".txt":
                    f.rename(d / (new.stem + f.name[len(old.stem):]))
            anchors = d / ae.ANCHOR_FILE
            if anchors.is_file():
                doc = json.loads(anchors.read_text(encoding="utf-8"))
                doc["stack"] = new.stem
                anchors.write_text(json.dumps(doc, indent=1), encoding="utf-8")
            if os.path.normcase(str(target)) != os.path.normcase(str(d)):
                shutil.move(str(d), str(target))
                for p, t in ((ae.points_path(d), ae.points_path(target)),                # (the cells saved with them)
                             (marker_settings.beside(ae.points_path(d)), marker_settings.beside(ae.points_path(target)))):
                    if p.is_file() and not t.exists():
                        shutil.move(str(p), str(t))
            moved[os.path.normcase(str(d))] = target
            done.append(f"{d.name} → {target.name}")
        except (OSError, ValueError) as e:
            done.append(f"{d.name}: not renamed ({e})")
    scratch_old = old.parent / (old.stem + SCRATCH_SUFFIX)
    for p in saves:
        try:
            doc = json.loads(p.read_text(encoding="utf-8"))
            base = doc.get("base", "")
            nb = moved.get(os.path.normcase(os.path.abspath(base)))
            if nb is None and os.path.normcase(os.path.abspath(base)) == os.path.normcase(str(scratch_old)):
                nb = new.parent / (new.stem + SCRATCH_SUFFIX)
            new_base = str(nb) if nb is not None else base
            old_key = p.stem.replace("atlas_edits_", "").split("_")[0]
            new_key = ae.autosave_key(str(new), new_base)
            doc["jpx"], doc["base"] = str(new), new_base
            q = p.with_name(p.name.replace(old_key, new_key, 1))
            q.write_text(json.dumps(doc), encoding="utf-8")
            if q != p:
                p.unlink()
            level = p.with_name(f"atlas_edits_{old_key}_level.json")     # (the Level estimate kept with them: atlas_view3d)
            if level.is_file() and old_key != new_key:
                level.replace(level.with_name(f"atlas_edits_{new_key}_level.json"))
            done.append("unsaved Step 6 edits: filed by the new JPX")
        except (OSError, ValueError, TypeError) as e:
            done.append(f"unsaved Step 6 edits: not moved ({e})")
    try:                                     # (the transforms used last for the old name: for the new one now)
        import jpx_aligner as ja
        known = ja.load_settings().get("atlas_transforms", {})
        known = known if isinstance(known, dict) else {}
        k_old = os.path.normcase(os.path.abspath(str(old)))
        if k_old in known:
            was = known.pop(k_old)
            nb = moved.get(os.path.normcase(os.path.abspath(was)))
            if nb is None and os.path.normcase(os.path.abspath(was)) == os.path.normcase(str(scratch_old)):
                nb = new.parent / (new.stem + SCRATCH_SUFFIX)
            known[os.path.normcase(os.path.abspath(str(new)))] = str(nb) if nb is not None else was
            ja.save_settings(atlas_transforms=known)
    except Exception:
        pass
    return done


def open_atlas_view(app):
    if app.stack is None:
        messagebox.showinfo("Step 6", "Open a stack first.", parent=app.root)
        return
    if not app.stack.jpx_path and not ask_planned_jpx(app):      # (not exported yet: the JPX it is to be, asked once)
        app.var_status.set("Step 6: not opened (the stack needs a name first).")
        return
    state = getattr(app, "atlas", None)
    if state is not None and state.get("sia") is not None:
        if state["sia"].stack is app.stack:
            state["sia"].view.start(open_browser=True)      # (already made: show it again)
            _minimize_aligner(app)
            return
        close_atlas_view(app)                               # (made for a stack that was closed since)
    elif state is not None:
        return                                              # (being made)
    app.atlas = {"sia": None, "building": True, "built_previews": 0}
    app.var_status.set("Step 6: looking for NeuroInfo's atlas transforms...")
    stack = app.stack
    remembered = _remembered_folder(stack)

    def find():
        try:
            folders = v3.find_transform_folders(
                v3.stack_jpx(stack), progress=lambda text: app.msgs.put(("status", f"Step 6: atlas transforms: {text}..."))) \
                if v3.stack_jpx(stack) else []
        except OSError:
            folders = []
        app.msgs.put(("call", lambda: _chosen(app, stack, folders, remembered)))
    threading.Thread(target=find, daemon=True, name="atlas-find").start()


def _chosen(app, stack, folders, remembered):
    """(Tk thread) Which transform folder: transform_chooser asks when there are several."""
    import transform_chooser
    if stack is not app.stack:
        app.atlas = None
        return
    folder, restore = _from_chooser(stack, transform_chooser.choose_transform_folder(app.root, v3.stack_jpx(stack) or stack.folder,
                                                                                     folders, remembered))
    if folder is None:
        app.atlas = None
        app.var_status.set("")
        return
    app.atlas["restore"] = restore
    _with_folder(app, stack, folder, len(folders))


def _with_folder(app, stack, folder, n_found, read=None):
    if stack is not app.stack:
        app.atlas = None
        return
    if read is None:           # (read off the Tk thread, then back here)
        read_in_background(
            folder, stack, lambda i, n: app.msgs.put(("status", f"Step 6: reading the atlas transforms, {i} of {n}...")),
            lambda reg, geometry, error: app.msgs.put(("call", lambda: _with_folder(app, stack, folder, n_found,
                                                                                    (reg, geometry, error)))))
        return
    reg, geometry, error = read
    if error is not None:
        app.atlas = None
        messagebox.showerror("Step 6", f"Couldn't read the transforms in\n{folder}\n\n{error}", parent=app.root)
        return
    px, z0, dz, source = geometry
    if not dz:
        dz = simpledialog.askfloat("Step 6", _spacing_question(stack), parent=app.root, minvalue=1, maxvalue=1000)
        if not dz:
            app.atlas = None
            return
        record_spacing(app.root, stack, float(dz), app)   # (the JPX, the aligner's field and the project: asked once)
        dz = -abs(dz)
    if reg is None:                                         # (Start from scratch)
        reg = scratch_registration(stack, px, z0, dz)
    reg.pixel_um, reg.z0_um, reg.z_spacing_um = px, z0, dz
    _remember_folder(stack, folder)
    sia = v3.StackInAtlas(stack, reg, dict(app.previews), set(app.frame_previews), _colorizer(app),
                          on_select=lambda frame: app.msgs.put(("call", lambda: _picked(app, frame))))
    app.atlas.update(sia=sia, folder=folder)
    # (Step 6's own channel levels: this JPX's as last set in its Channels window, else Step 4's as they are now)
    import channel_levels
    channel_levels.ChannelLevels(sia, [(bool(v.get()), float(lo.get()), float(hi.get())) for v, lo, hi in app.chan_vars])
    sia.start_editing(folder, on_saved=lambda saved: _remember_folder(stack, saved), restore=app.atlas.get("restore", False))
    attach_respace(sia, stack, lambda fn: app.msgs.put(("call", fn)), app)
    sia.on_load_transforms = lambda: app.msgs.put(("call", lambda: stack is app.stack and load_other_transforms(
        app.root, lambda fn: app.msgs.put(("call", fn)), lambda text, busy: app.var_status.set(text and f"Step 6: {text}"),
        sia, stack)))
    sia.on_close_request = lambda: app.msgs.put(("call", lambda: _close_from_page(app, sia)))
    problems = sia.mismatch()
    if abs(px - stack.pixel_um) > 1e-6:
        problems.append(f"{source} says {px} um per pixel, the stack {stack.pixel_um}")
    app.var_status.set(f"Step 6: atlas transforms from {folder.name}"
                       + (f" (chosen from {n_found} folders)" if n_found > 1 else "") + "; making the 3D view...")
    boxes = _frames_as_exported(app, stack)
    if boxes is not None:
        # (exported and not changed since: the JPX's own frames are shown, as Step 6 opened by itself shows them, so that
        # cell detection, which searches them, and the sharper 2D view work here too)
        _start_detection(app, sia, stack, boxes)
        _build_frames(app, sia, stack, boxes)
    else:
        _build(app, sia, open_browser=True)
    if problems:
        messagebox.showwarning("Step 6: the transforms may not fit this stack",
                               "NeuroInfo's atlas transforms may not fit this stack:\n\n- " + "\n- ".join(problems),
                               parent=app.root)
    if boxes is None:
        app.timer("atlas3d", REBUILD_CHECK_MS, lambda: _check_rebuild(app))
    _minimize_aligner(app)


def _minimize_aligner(app):
    """Step 6 is open (its page in the browser): Step 4's window is minimized out of the way (user, 2026-12-06: rarely
    goes back). It can't close: Step 6 runs inside it. Its dialogs for Step 6 bring it up while they ask (the Save dialog,
    closing with unsaved work, Load transforms), as the start window's Step 6 does with its own window; closing Step 6
    brings it back."""
    try:
        app.root.iconify()
    except Exception:
        pass


def _restore_aligner(app):
    try:
        if app.root.state() in ("iconic", "withdrawn"):
            app.root.deiconify()
        app.root.lift()
    except Exception:
        pass


def _frames_as_exported(app, stack):
    """The JPX's frame boxes when Step 4's stack is a JPX exported (or opened) and not changed since, so its frames are
    what Step 4 has; else None (not exported yet, or changed: Step 6 draws the sections from their sources instead)."""
    import neuroinfo_stack as ns
    if not stack.jpx_path or stack.read_only or stack.changed or not os.path.isfile(stack.jpx_path):
        return None
    try:
        boxes = [b for b in ns.read_boxes(stack.jpx_path) if b.kind == b"jp2c"]
    except OSError:
        return None
    if any(not s.placeholder and not (0 <= s.frame < len(boxes)) for s in stack.sections):
        return None
    return boxes


def frames_stale(app, stack):
    """(any thread) What Step 4 changed since the export, so the frames are no longer what it has: {"all": reordered,
    deleted or relabelled; "sections": numbers of sections moved, turned, flipped or with pieces changed}."""
    if app.stack is not stack or stack.reordered or stack.pixel_corrected:
        return {"all": True, "sections": []}
    return {"all": False, "sections": [s.index + 1 for s in stack.sections if s.dirty]}


def _start_detection(app, sia, stack, boxes):
    import detect_session
    import frame_tiles
    sia.detector = detect_session.DetectionSession(sia, boxes)
    sia.detector.ask_save = lambda *a: _ask_save_in_aligner(app, *a)
    sia.detector.frames_stale = lambda: frames_stale(app, stack)
    sia.frame_tiles = frame_tiles.FrameTiles(sia, boxes)
    app.atlas["stale_key"] = None


def _ask_save_in_aligner(app, title, folder, name, filetypes, ext):
    """(a server thread) The page's Export buttons, Step 6 opened from Step 4: a Save dialog in Step 4's window (brought
    up over the browser to ask). The path chosen, or None."""
    done, out = threading.Event(), {}

    def ask():
        try:
            from tkinter import filedialog
            root = app.root
            was_minimized = False
            try:
                was_minimized = root.state() == "iconic"
                if was_minimized:
                    root.deiconify()
                root.lift()
                root.attributes("-topmost", True)                 # (over the browser, which has the focus)
                root.after(300, lambda: root.attributes("-topmost", False))
                root.focus_force()
            except Exception:
                pass
            out["path"] = filedialog.asksaveasfilename(parent=root, title=title, initialdir=folder, initialfile=name,
                                                       filetypes=filetypes + [("All files", "*.*")], defaultextension=ext)
            if was_minimized:                               # (out of the way again: Step 6 is still open)
                root.iconify()
        finally:
            done.set()
    app.msgs.put(("call", ask))
    done.wait()
    return out.get("path") or None


def _build_frames(app, sia, stack, boxes):
    """Step 6 from Step 4 on an exported, unchanged JPX: the frames read (small, cached) coarse to fine and each added to
    the page as it comes, as Step 6 opened by itself does. Step 4's edits made since move them (their placement), as for
    any frame."""
    from concurrent.futures import ThreadPoolExecutor
    app.atlas["building"] = True
    state = app.atlas
    sia.previews, sia.frame_previews = {}, set()       # (the colours: sia.channel_levels')

    def work():
        try:
            try:
                v, f = v3.brain_shell()
                sia.view.set_shell(v, f)
            except (OSError, ValueError) as e:
                app.msgs.put(("status", f"Step 6: no brain outline ({e})"))
            secs = [s for s in stack.sections if not s.placeholder and sia.section_number(s) in sia.reg.sections]
            sia.view.set_expected(len(secs), [{"id": s.frame, "order": sia.section_number(s) - 1,
                                               "label": f"{sia.section_number(s)}: {s.name}"} for s in secs])
            url = sia.view.start(open_browser=True)
            order = [secs[i] for i in coarse_to_fine(len(secs))]
            done = 0
            with ThreadPoolExecutor(STANDALONE_WORKERS) as pool:
                for sec, pv in pool.map(lambda s: (s, load_small_frame(stack.jpx_path, boxes[s.frame], s.frame)), order):
                    if getattr(app, "atlas", None) is not state:
                        pool.shutdown(wait=False, cancel_futures=True)
                        return
                    sia.previews[sec.frame] = pv
                    sia.frame_previews.add(sec.frame)
                    sia.add([sec])
                    done += 1
                    app.msgs.put(("status", f"Step 6: {done} of {len(secs)} sections in the atlas (the JPX's own "
                                            f"pictures, for finding cells), shown in your browser ({url})"))
        except Exception as e:      # (shown, not raised: this runs off the Tk thread)
            app.msgs.put(("status", f"Step 6: couldn't make the 3D view: {e}"))
        app.msgs.put(("call", lambda: getattr(app, "atlas", None) is state and _built(app, len(sia.previews))))
    threading.Thread(target=work, daemon=True, name="atlas-frames").start()


def _build(app, sia, open_browser=False):
    """Make every section's picture (worker thread), then show / refresh the page."""
    app.atlas["building"] = True
    sia.previews, sia.frame_previews = dict(app.previews), set(app.frame_previews)
    if getattr(sia, "channel_levels", None) is None:     # (else Step 6's own colours, from its Channels window)
        sia.colorize = _colorizer(app)
    count = len(sia.previews)

    def work():
        try:
            if sia.view._scene.get("shell") is None:
                v, f = v3.brain_shell()
                sia.view.set_shell(v, f)
        except (OSError, ValueError) as e:
            app.msgs.put(("status", f"Step 6: no brain outline ({e})"))
        try:
            sia.build()
            url = sia.view.start(open_browser=open_browser)
            app.msgs.put(("status", f"Step 6: {len(sia.view._scene['sections'])} sections in the atlas, shown in your "
                                    f"browser ({url})"))
        except Exception as e:      # (shown, not raised: this runs off the Tk thread)
            app.msgs.put(("status", f"Step 6: couldn't make the 3D view: {e}"))
        app.msgs.put(("call", lambda: _built(app, count)))
    threading.Thread(target=work, daemon=True, name="atlas-build").start()


def _built(app, count):
    if getattr(app, "atlas", None):
        app.atlas.update(building=False, built_previews=count)
        after_redraw(app, force=True)


def _check_rebuild(app):
    """Pictures that loaded since the view was made are added (the whole set is sent again)."""
    state = getattr(app, "atlas", None)
    if not state or state.get("sia") is None:
        return
    if not state["building"] and len(app.previews) > state["built_previews"] and app.stack is state["sia"].stack:
        _build(app, state["sia"])
    app.timer("atlas3d", REBUILD_CHECK_MS, lambda: _check_rebuild(app))


def _picked(app, frame):
    sec = app.by_frame(frame) if app.stack is not None else None
    if sec is not None:
        app.select(sec.index)


def after_redraw(app, force=False):
    state = getattr(app, "atlas", None)
    if not state or state.get("sia") is None or state["building"] and not force:
        return
    sia = state["sia"]
    if app.stack is not sia.stack:
        return
    sia.refresh()
    det = getattr(sia, "detector", None)
    if det is not None:
        st = frames_stale(app, sia.stack)
        key = (st["all"], tuple(st["sections"]))
        if key != state.get("stale_key"):
            state["stale_key"] = key
            det._tell()
    cur = app.stack.sections[app.cur] if app.stack.sections else None
    key = None if cur is None else cur.frame
    if force or state.get("selected", -2) != key:
        state["selected"] = key
        sia.select(cur)


def flush_edits(sia):
    """Unsaved atlas edits kept now (the autosave), rather than left to its timer, which may not run before the program ends."""
    editor = getattr(sia, "editor", None) if sia is not None else None
    if editor is not None and editor.dirty:
        if editor._autosave_timer is not None:
            editor._autosave_timer.cancel()
        editor._autosave()


def _bring_forward(root):
    """The window up in front to ask something: over the browser, which has the focus."""
    try:
        if root.state() == "iconic":
            root.deiconify()
        root.lift()
        root.attributes("-topmost", True)
        root.after(300, lambda: root.attributes("-topmost", False))
        root.focus_force()
    except Exception:
        pass


def ask_unsaved_on_close(root, editor, what, text, discard="Discard"):
    """(Tk thread) Something in Step 6 is not saved (`what`, in words; `text`: what follows): "save" (Save as..., then go on),
    "discard" (go on; the caller throws it away), or None (stay). (There was a Keep for later too: dropped, one more thing to
    decide later, perhaps by somebody else; user, 2026-12-30.)"""
    import tkinter as tk
    from tkinter import ttk
    dlg = tk.Toplevel(root)
    dlg.withdraw()
    dlg.title("Step 6: not saved")
    dlg.transient(root)
    dlg.resizable(False, False)
    f = ttk.Frame(dlg, padding=16)
    f.pack(fill=tk.BOTH)
    ttk.Label(f, wraplength=440, justify="left", font=("Segoe UI", 10, "bold"), text=what).pack(anchor="w")
    ttk.Label(f, wraplength=440, justify="left", text=text).pack(anchor="w", pady=(6, 0))
    answer = {"choice": None}

    def done(choice):
        answer["choice"] = choice
        dlg.destroy()
    row = ttk.Frame(f)
    row.pack(fill=tk.X, pady=(14, 0))
    ttk.Button(row, text="Cancel", command=lambda: done(None)).pack(side=tk.RIGHT)
    ttk.Button(row, text=discard, command=lambda: done("discard")).pack(side=tk.RIGHT, padx=(0, 6))
    save = ttk.Button(row, text="Save as...", command=lambda: done("save"), default="active")
    save.pack(side=tk.RIGHT, padx=(0, 6))
    dlg.bind("<Return>", lambda e: done("save"))
    dlg.bind("<Escape>", lambda e: done(None))
    dlg.protocol("WM_DELETE_WINDOW", lambda: done(None))
    try:
        from open_file_dialog import place_on_parent_monitor
        place_on_parent_monitor(dlg, root)
    except Exception:
        pass
    dlg.deiconify()
    dlg.lift()
    dlg.focus_force()
    save.focus_set()
    hold_input(dlg)
    dlg.wait_window()
    return answer["choice"]


def _check_save_name(answers, n, editor, name):
    """(a thread: the folder may be on a network drive) editor.save_check(name), put in the queue `answers` as (n, check)."""
    try:
        check = editor.save_check(name)
    except Exception as e:
        check = {"folder": "", "exists": False, "ours": False, "error": f"Couldn't look for the folder: {e}"}
    answers.put((n, check))


SAVE_CHECK_MS = 200             # (the name is checked this long after the last key, as on the page)


def save_as_from_window(root, editor):
    """(Tk thread) Save as..., asked in this window (the page may be closed already): the page's own dialog (#saveDlg,
    edit.js checkSaveName), as close as Tk gets, so that both ask the same way: the name is checked as it is typed, and the
    button says Replace for a folder saved before (user, 2026-12-30). True once saved; False if cancelled."""
    import queue
    import tkinter as tk
    from tkinter import ttk
    dlg = tk.Toplevel(root)
    dlg.withdraw()
    dlg.title("Step 6: save as")
    dlg.transient(root)
    dlg.resizable(False, False)
    f = ttk.Frame(dlg, padding=16)
    f.pack(fill=tk.BOTH)
    ttk.Label(f, text="Save transforms and cells as", font=("Segoe UI", 10, "bold")).pack(anchor="w")
    ttk.Label(f, text="Name").pack(anchor="w", pady=(8, 2))
    line = ttk.Frame(f)
    line.pack(fill=tk.X)
    var = tk.StringVar(master=dlg, value=editor.default_save_name())
    entry = ttk.Entry(line, textvariable=var, width=52)
    entry.pack(side=tk.LEFT, fill=tk.X, expand=True)
    where = ttk.Label(f, text=f"In {Path(editor.jpx_path).parent}", foreground="gray40", wraplength=440, justify="left")
    where.pack(anchor="w", pady=(4, 0))
    msg = ttk.Label(f, text="", wraplength=440, justify="left")
    msg.pack(anchor="w", pady=(8, 0))
    row = ttk.Frame(f)
    row.pack(fill=tk.X, pady=(12, 0))
    answers = queue.Queue()
    st = {"n": 0, "timer": None, "poll": None, "check": None, "enter": False, "folder": None}

    def say(text, color="#b00020"):
        msg.config(text=text, foreground=color)

    def ask():
        st["timer"] = None
        threading.Thread(target=_check_save_name, args=(answers, st["n"], editor, var.get()), daemon=True).start()

    def typed(*_):
        st["n"] += 1
        st["check"], st["enter"] = None, False
        ok.config(state="disabled")
        if st["timer"] is not None:
            dlg.after_cancel(st["timer"])
        st["timer"] = dlg.after(SAVE_CHECK_MS, ask)

    def poll():
        try:
            while True:
                n, check = answers.get_nowait()
                if n == st["n"]:                          # (not of a name typed over since)
                    show(check)
        except queue.Empty:
            pass
        if st["folder"] is None:
            st["poll"] = dlg.after(50, poll)

    def show(check):
        st["check"] = check
        there = check["exists"] and not check["error"]
        where.config(text=f"In {Path(editor.jpx_path).parent}" + (f":\n{check['writes']}" if check.get("writes") else ""))
        say(check["error"] or check.get("note", ""),
            "#b00020" if check["error"] else "#8a5a00")
        ok.config(text="Replace" if there else "Save", state="disabled" if check["error"] else "normal")
        if st["enter"]:                                   # (Enter pressed before the check was in: goes on, but never replaces unasked)
            st["enter"] = False
            if not there and not check["error"]:
                save()

    def save(*_):
        check = st["check"]
        if check is None:
            st["enter"] = True
            return
        if check["error"]:
            return
        say("Saving...", "gray30")
        ok.config(state="disabled")
        try:
            dlg.config(cursor="watch")
            dlg.update_idletasks()
            st["folder"] = editor.save(var.get(), overwrite=check["exists"])
        except (OSError, ValueError) as e:
            say(f"Couldn't save: {e}")
            ok.config(state="normal")
            return
        finally:
            dlg.config(cursor="")
        close()

    def close(*_):
        for key in ("timer", "poll"):
            if st[key] is not None:
                dlg.after_cancel(st[key])
        dlg.destroy()

    ttk.Button(row, text="Cancel", command=close).pack(side=tk.RIGHT)
    ok = ttk.Button(row, text="Save", width=10, command=save, default="active")
    ok.pack(side=tk.RIGHT, padx=(0, 6))
    dlg.bind("<Return>", save)
    dlg.bind("<Escape>", close)
    dlg.protocol("WM_DELETE_WINDOW", close)
    var.trace_add("write", typed)
    typed()
    try:
        from open_file_dialog import place_on_parent_monitor
        place_on_parent_monitor(dlg, root)
    except Exception:
        pass
    dlg.deiconify()
    dlg.lift()
    dlg.focus_force()
    entry.focus_set()
    entry.select_range(0, tk.END)
    entry.icursor(tk.END)
    hold_input(dlg)
    poll()
    dlg.wait_window()
    if st["folder"] is None:
        return False
    messagebox.showinfo("Step 6: saved", f"Saved as {Path(st['folder']).name.removesuffix('_transforms')}, in\n{Path(st['folder']).parent}", parent=root)
    return True


def unsaved_work(sia):
    """What of Step 6 is not saved: {"transforms": whether, "cells": how many kept cells (found or changed since), "changed":
    whether the cells changed at all (all deleted since counts, with 0)}."""
    editor, det = getattr(sia, "editor", None), getattr(sia, "detector", None)
    n, changed = 0, False
    if det is not None and not getattr(det, "closed", False):
        n, changed = det.cells_at_risk()
    return {"transforms": bool(editor is not None and editor.dirty), "cells": n, "changed": changed}


def asks_to_leave(sia):
    """Whether ok_to_leave_edits would ask anything (the window is brought up for it)."""
    work = unsaved_work(sia)
    return work["transforms"] or work["changed"] or bool(outdated_export(sia))


def ok_to_leave_edits(root, sia, discard=None, transforms=True, cells=True):
    """(Tk thread) Step 6 is to be closed: with transforms or cells not saved, asks first, once for both (Save as..., Discard or
    Cancel); else, if sections moved since the cells were exported, whether to go on with that file as it is. True: go on; the
    work is saved or thrown away. The last question before the close: Discard can't be taken back.
    discard: what Discard does, in words (else: closes). cells False: only the transforms are at stake (loading others: the
    cells stay, placed by those). transforms False: only the cells (an export from Step 4, which keeps the edits itself)."""
    editor = getattr(sia, "editor", None) if sia is not None else None
    if editor is None:
        return True
    asked = False
    while True:
        work = unsaved_work(sia)
        tf, n, changed = work["transforms"] and transforms, work["cells"], work["changed"] and cells
        outdated = outdated_export(sia) if cells else ""
        if not tf and not changed:
            break
        cell_words = f"{n:,} cell{'s' * (n != 1)}"
        what = ("Your transforms are not saved." if not changed else
                (f"Your transforms and {cell_words} are not saved." if tf else
                 f"{cell_words} {'is' if n == 1 else 'are'} not saved.") if n else
                f"{'Your transforms, and deleting all the cells, are' if tf else 'Deleting all the cells is'} not saved.")
        text = ("Save as... writes the transforms and the cells under one name beside the JPX, as the page's button does.\n\n"
                f"Discard {discard or 'closes and throws them away for good.'}")
        if outdated:
            text += f"\n\n(Sections moved since the export {outdated}, too: export again to update it.)"
        asked = True
        choice = ask_unsaved_on_close(root, editor, what, text)
        if choice == "save" and save_as_from_window(root, editor):
            continue                                        # (something changed on the page since the save: asked about too)
        if choice != "discard":
            return False
        if tf:
            editor.discard_edits()
        return True
    if asked or not outdated:
        return True
    _bring_forward(root)
    return messagebox.askyesno(
        "Sections moved since the cells were exported",
        f"Sections were moved in Step 6 after their cells were exported to {outdated}. The cells are still right, but their "
        "atlas positions and regions in that file are the old ones. Export the cells again to update it.\n\nClose anyway?",
        icon="warning", default=messagebox.NO, parent=root)


def close_parts(sia):
    """Step 6 closes: cell detection (a run stops, its memory goes) and the sharp tiles' reader end."""
    for part in ("detector", "frame_tiles"):
        obj = getattr(sia, part, None)
        if obj is not None:
            obj.close()


def close_atlas_view(app):
    state = getattr(app, "atlas", None)
    if state and state.get("sia") is not None:
        flush_edits(state["sia"])
        close_parts(state["sia"])
        state["sia"].view.stop()
    app.atlas = None


def detection_running(sia):
    """(done, total) of a cell detection run under way in this view, or None."""
    det = getattr(sia, "detector", None) if sia is not None else None
    if det is None or getattr(det, "closed", False):
        return None
    run = getattr(det, "run", None) or {}
    return (int(run.get("done", 0)), int(run.get("total", 0))) if run.get("running") else None


def cells_outdated_by_export(app, out):
    """(Tk thread) A question for the export of `out` over a JPX whose sections Step 4 changed: their pictures are drawn again, so
    cells found on the old ones no longer lie on them. "" when there are no such sections, or no cells found: neither in Step 6
    (open) nor in a _points.csv beside the JPX (only the names are looked at)."""
    st = app.stack
    if not st.jpx_path or os.path.normcase(os.path.abspath(out)) != os.path.normcase(os.path.abspath(st.jpx_path)):
        return ""
    numbers = [s.index + 1 for s in st.sections if s.dirty]
    if not numbers and not st.reordered:
        return ""
    found = []
    sia = (getattr(app, "atlas", None) or {}).get("sia")
    det = getattr(sia, "detector", None)
    if det is not None:
        with det.lock:
            there = {det.sections[sid][1] for res in det.results.values() for sid, r in res.items() if len(r["u"])}
        there = sorted(there if st.reordered else there & set(numbers))
        if there:
            found.append(f"Step 6 has cells in section{'s' * (len(there) > 1)} {_some(there)}")
    try:
        files = sorted(e.name for e in os.scandir(os.path.dirname(os.path.abspath(out))) if e.name.lower().endswith("_points.csv"))
    except OSError:
        files = []
    found += files[:6] + ([f"... and {len(files) - 6} more"] if len(files) > 6 else [])
    if not found:
        return ""
    what = ("Sections were reordered or deleted" if st.reordered else
            f"Section{'s' * (len(numbers) > 1)} {_some(numbers)} {'were' if len(numbers) > 1 else 'was'} turned, moved or changed")
    which = "all sections" if st.reordered else "those sections" if len(numbers) > 1 else "that section"
    return (f"{what} here in Step 4, so {'the images are' if len(numbers) != 1 else 'its image is'} written differently this time. "
            f"Cells detected before will not line up with the new images in {which}.\n\nCells found before this export:\n- " +
            "\n- ".join(found) + f"\n\nAfter exporting, detect the cells of {which} again in Step 6. (Turning a section in Step 6 instead "
            "keeps its cells: they move with it.)\n\nExport anyway?")


def _some(numbers, most=12):
    return ", ".join(map(str, numbers[:most])) + (" and more" if len(numbers) > most else "")


def outdated_export(sia):
    """The name of the file this session's cells were exported to, if Step 6 moved their sections since; else ""."""
    det = getattr(sia, "detector", None) if sia is not None else None
    if det is None or getattr(det, "closed", False):
        return ""
    with det.lock:
        return os.path.basename(det.saved_to) if det.moved_since_saved() else ""


def tuned_text(tuned):
    """The closing question's words about detection settings changed but not used. tuned: DetectionSession.tuned_unused()."""
    names = [name for name, _ in tuned]
    whose = names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]
    n = tuned[0][1] if len(tuned) == 1 else 0
    return (f"You changed the detection settings of {whose}, but haven't found cells with them since."
            + (f" The {n:,} cell{'s' * (n != 1)} it has {'is' if n == 1 else 'are'} from before." if n else "")
            + "\n\nTo find them, choose No, then click \"Find cells in all sections\" in C. The settings are remembered either way."
            "\n\nClose Step 6 without finding them?")


def ok_to_stop_detection(root, sia, cells=False):
    """Closing Step 6 while it is finding cells: asked first (the window brought up over the browser), as closing stops the run
    and the cells are only in memory. Or with detection settings changed and not used since: the run is easily forgotten (user,
    2027-01-01). True: close. Cells not saved are asked about by ok_to_leave_edits, with the transforms;
    here too with `cells` (Step 4's export, which closes Step 6 once written but keeps the transforms' edits)."""
    run = detection_running(sia)
    if run is not None:
        _bring_forward(root)
        done, total = run
        if not messagebox.askyesno(
                "Cells are being found",
                f"Step 6 is finding cells ({done} of {total} sections done). Closing it stops that, and the cells found in this run "
                "are lost.\n\nClose Step 6 anyway?", icon="warning", default=messagebox.NO, parent=root):
            return False
    det = getattr(sia, "detector", None) if sia is not None else None
    tuned = det.tuned_unused() if run is None and det is not None and not getattr(det, "closed", False) else []
    if tuned:
        _bring_forward(root)
        if not messagebox.askyesno("Cells not found with the new settings", tuned_text(tuned), icon="warning", default=messagebox.NO, parent=root):
            return False
    if cells and sia is not None and (unsaved_work(sia)["changed"] or outdated_export(sia)):
        _bring_forward(root)
        return ok_to_leave_edits(root, sia, "goes on without saving them: they are lost when the export closes Step 6.", transforms=False)
    return True


def _close_from_page(app, sia):
    """(Tk thread) The page's Close button, the 3D view opened from the aligner: with atlas edits not saved, the aligner's
    window comes up in front to ask first (as Step 6's own window does); then the view is closed and the aligner stays."""
    state = getattr(app, "atlas", None)
    if not state or state.get("sia") is not sia:
        return                                              # (closed already, or another view since)
    if not ok_to_stop_detection(app.root, sia):
        return
    if asks_to_leave(sia):
        root = app.root
        _bring_forward(root)
        if not ok_to_leave_edits(root, sia):
            return
    close_atlas_view(app)
    app.var_status.set("Step 6: the 3D view is closed.")
    _restore_aligner(app)                                   # (Step 4's window was minimized while Step 6 was open)


# ---- step 6 on its own, from the start window: a JPX as it is ------------------------------------------------------
STANDALONE_WORKERS = 4          # frames decoded at once (reading a network drive is mostly waiting)
STANDALONE_FRAME_PX = 600       # frames are decoded at about this size (the 3D pictures are at most TEXTURE_MAX_PX)


def coarse_to_fine(n):
    """0..n-1 in an order that spreads out first: every 16th, then the ones between, and so on."""
    seen, order = set(), []
    for step in (16, 8, 4, 2, 1):
        for i in range(0, n, step):
            if i not in seen:
                seen.add(i)
                order.append(i)
    return order


def project_jpx(project_path):
    """The JPX a section project exports to (its planned_jpx, relative to the project's folder), or "" if it names none."""
    import json
    try:
        planned = json.loads(Path(project_path).read_text(encoding="utf-8")).get("planned_jpx") or ""
    except (OSError, ValueError, AttributeError):
        return ""
    if planned and not os.path.isabs(planned):
        planned = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(project_path)), planned))
    return planned


def load_small_frame(jpx_path, frame_box, index):
    """A JPX frame at about STANDALONE_FRAME_PX, as (img HxWxC, kx, ky) like the aligner's previews; cached on disk."""
    import hashlib
    import jpx_aligner as ja
    st = os.stat(jpx_path)
    key = f"atlas3d2|{os.path.abspath(jpx_path).lower()}|{st.st_size}|{st.st_mtime_ns}|{index}|{STANDALONE_FRAME_PX}"
    path = Path(ja.CACHE_DIR) / (hashlib.sha1(key.encode()).hexdigest() + "_small.npz")
    if path.is_file():
        try:
            with np.load(path) as d:
                return d["img"], float(d["kx"]), float(d["ky"])
        except Exception:
            pass
    img, w, h = ja.decode_frame_reduced(jpx_path, frame_box, STANDALONE_FRAME_PX)
    if img.ndim == 2:
        img = img[..., None]
    kx, ky = w / img.shape[1], h / img.shape[0]
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.stem + ".partial.npz")
    np.savez(tmp, img=img, kx=kx, ky=ky)
    os.replace(tmp, path)
    return img, kx, ky


def remembered_levels(jpx_path, channels):
    """The brightness and channels shown that the aligner last had for this JPX (jpx_aligner.save_display), or None."""
    import jpx_aligner as ja
    known = ja.load_settings().get("display_levels", {})
    levels = known.get(os.path.normcase(os.path.abspath(jpx_path))) if isinstance(known, dict) else None
    try:
        if levels and len(levels) == channels:
            return [(bool(v), float(lo), float(hi)) for v, lo, hi in levels]
    except (TypeError, ValueError):
        pass
    return None


def auto_levels(img, max_level):
    """[(True, low, high)] per channel, as the aligner's first automatic brightness (1st and 1.5 x 99.7th percentile)."""
    out = []
    for c in range(img.shape[2]):
        v = img[..., c][img[..., c] > 0]
        lo, hi = (float(np.percentile(v, 1)), min(float(np.percentile(v, 99.7)) * 1.5, max_level)) if v.size else (0, max_level)
        out.append((True, lo, max(hi, lo + 1)))
    return out


class StandaloneAtlasView:
    """The start window's step 6: a small window that opens a JPX (only its own frames: no source images, nothing is
    aligned, located or exported), finds NeuroInfo's atlas transforms, and shows the sections in the browser as they load."""

    def __init__(self, path=None):
        import queue
        import tkinter as tk
        from tkinter import ttk
        # Tk objects must be freed on the thread that made them, or Tcl ends the whole process ("Tcl_AsyncDelete: async handler
        # deleted by the wrong thread", no Python error: every window just vanishes). The start window's closed root is still in
        # reference cycles; left to Python's garbage collector, it was freed in one of the picture-loading threads, which allocate
        # the most. So: collect here, on the Tk thread, now and every two seconds (as the aligner does), and keep closed windows
        # (_RETIRED) so that a thread still finishing cannot be the one that frees them.
        import jpx_aligner as ja
        ja.install_crash_log()
        import tk_windows
        tk_windows.start()
        self.root = tk.Tk()
        tk_windows.keep(self.root)
        self.root.title("Step 6: sections in the atlas")
        self.root.resizable(False, False)
        self.msgs = queue.Queue()
        self.sia = None
        self.closed = False
        self.path = path
        f = ttk.Frame(self.root, padding=18)
        f.pack(fill=tk.BOTH)
        ttk.Label(f, text="Sections in the atlas (3D)", font=("Segoe UI", 14, "bold")).pack(anchor="w")
        self.var_file = tk.StringVar(value="")
        ttk.Label(f, textvariable=self.var_file, foreground="gray30", wraplength=460, justify="left").pack(anchor="w", pady=(4, 0))
        self.var_status = tk.StringVar(value="Choose a JPX...")
        ttk.Label(f, textvariable=self.var_status, wraplength=460, justify="left").pack(anchor="w", pady=(10, 4))
        self.progress = ttk.Progressbar(f, length=460, mode="determinate")
        self.progress.pack(fill=tk.X)
        self.var_search = tk.StringVar(value="")      # (the search for the transforms runs alongside the opening)
        ttk.Label(f, textvariable=self.var_search, foreground="gray30", wraplength=460, justify="left").pack(anchor="w", pady=(6, 0))
        self.phase = None           # (text, start time, moving bar?) of what is going on: its seconds are counted on screen
        self.opened = self.found = None
        self.boxes = None
        ttk.Label(f, wraplength=460, justify="left", foreground="#8a5a00",
                  text="Keep this window open while you work in the browser: it runs the page. Closing it ends the session "
                       "(the page stops responding). Atlas edits you haven't saved are kept, and offered back the next time "
                       "you open this stack.").pack(anchor="w", pady=(12, 0))
        row = ttk.Frame(f)
        row.pack(fill=tk.X, pady=(14, 0))
        ttk.Button(row, text="Close (ends the session)", command=self.ask_close).pack(side=tk.RIGHT)
        self.show_button = ttk.Button(row, text="Open in new browser tab", command=self.show, state="disabled")
        self.show_button.pack(side=tk.RIGHT, padx=(0, 6))
        ttk.Button(row, text="Settings…", command=self.open_settings).pack(side=tk.LEFT)   # (the atlas: the open page follows a change)
        self.root.protocol("WM_DELETE_WINDOW", self.ask_close)
        try:
            import screen_area
            screen_area.center_on_home(self.root)
        except Exception:
            pass
        self.poll_id = self.root.after(100, self.poll)
        self.gc_ticks = 0
        self.root.after(150, self.start)

    def run(self):
        self.root.mainloop()

    def poll(self):
        if self.closed:
            return
        self.gc_ticks += 1
        if self.gc_ticks % 20 == 0:          # (every two seconds: see __init__)
            gc.collect()
        try:
            while True:
                kind, payload = self.msgs.get_nowait()
                if kind == "call":
                    try:
                        payload()
                    except Exception as e:     # (said, and logged: swallowed, it left the window waiting for good, saying nothing)
                        import traceback
                        traceback.print_exc()
                        self.phase = None
                        self.progress.stop()
                        self.var_status.set(f"Something went wrong: {type(e).__name__}: {e}. Close this window and try again.")
                elif kind == "status":
                    self.phase = None
                    self.var_status.set(payload)
                elif kind == "phase":
                    self.set_phase(*payload)
                elif kind == "search":
                    self.var_search.set(payload)
                elif kind == "progress":
                    done, total = payload
                    if str(self.progress.cget("mode")) != "determinate":
                        self.progress.stop()
                        self.progress.config(mode="determinate")
                    self.progress.config(maximum=max(total, 1), value=done)
        except Exception:      # (queue.Empty, or the window went meanwhile)
            pass
        if self.phase is not None and not self.closed:
            text, t0, _moving = self.phase
            self.var_status.set(f"{text} ({time.time() - t0:.0f} s)")
        if not self.closed:
            self.poll_id = self.root.after(100, self.poll)

    def put(self, kind, payload):
        self.msgs.put((kind, payload))

    def set_phase(self, text, moving):
        """A step that takes a while: its text with the seconds counting, and a moving bar when how far it got is not known."""
        self.phase = (text, time.time(), moving)
        if moving:
            # (a moving bar steps one unit per tick out of `maximum`: what a determinate step left there, e.g. the JPX's size in bytes
            # after its box list, would keep it still)
            self.progress.stop()
            self.progress.config(mode="indeterminate", maximum=100, value=0)
            self.progress.start(15)
        else:
            self.progress.stop()
            self.progress.config(mode="determinate", value=0)
        self.var_status.set(text)

    def start(self):
        import jpx_aligner as ja
        if not self.path:
            self.path = self.ask_jpx()
            if not self.path:
                self.close()
                return
        if self.path.lower().endswith(".json"):        # (a section project, from the shared recent list: the JPX it exports)
            jpx = project_jpx(self.path)
            if not jpx or not os.path.isfile(jpx):
                self.fail(f"{Path(self.path).name} is a section project, not a JPX.\n\n" +
                          (f"Its JPX ({Path(jpx).name}) has not been exported yet: open the project in the Section Assembler "
                           "and use Step 6 from the aligner, or export it first." if jpx else
                           "It names no JPX yet: open the project in the Section Assembler and use Step 6 from the aligner."))
                return
            self.path = jpx
        ja.add_recent(self.path)        # (the aligner's list of recent stacks: shared by both)
        self.var_file.set(self.path)
        path = self.path

        def open_jpx():
            import neuroinfo_stack as ns
            try:
                # (the list of the file's boxes first, with a real progress bar: one network request per box, seconds for a big
                # stack; open_stack then reads them again from Windows' cache, quickly)
                self.put("phase", ("Reading the list of pictures in the JPX...", False))
                self.boxes = ns.read_boxes(path, progress=lambda pos, end: self.put("progress", (pos, end)))
                self.put("phase", ("Reading the sections' outlines and alignment (NeuroInfo's files beside the JPX)...", True))
                try:
                    stack = ns.open_stack(path, locate=lambda *a, **k: None)
                except Exception:      # (no alignment data that can be read here: its frames are all that is needed)
                    stack = ns.open_stack(path, read_only=True)
            except Exception as e:
                text = f"Couldn't open the JPX:\n{e}"         # (now: `e` is gone once the except block ends, before the call runs)
                self.put("call", lambda: self.fail(text))
                return
            self.put("call", lambda: self.joined(opened=stack))

        def search():
            self.put("search", "Atlas transforms: looking beside the JPX...")
            try:
                folders = v3.find_transform_folders(path, progress=lambda text: self.put("search", f"Atlas transforms: {text}..."))
            except OSError:
                folders = []
            self.put("search", f"Atlas transforms: {len(folders)} folder{'' if len(folders) == 1 else 's'} found"
                               + (f", using {folders[0][0].name}" if len(folders) == 1 else ""))
            self.put("call", lambda: self.joined(found=(folders,)))
        threading.Thread(target=open_jpx, daemon=True, name="atlas-open").start()
        threading.Thread(target=search, daemon=True, name="atlas-search").start()

    def ask_jpx(self):
        """The two-panel open dialog of the other steps (open_file_dialog): the recently used stacks (the aligner's list), or one browsed
        for, typed or dragged in. Returns the path, or None."""
        import jpx_aligner as ja
        from open_file_dialog import ask_open_file
        drop = False
        try:                            # (dragging a file in from Explorer needs tkinterdnd2, as in the aligner)
            try:
                from tkinterdnd2 import TkinterDnD
            except ImportError:
                import neuroinfo_stack as ns
                ns.ensure_packages({"tkinterdnd2": "tkinterdnd2"}, exit_on_failure=False)
                from tkinterdnd2 import TkinterDnD
            TkinterDnD._require(self.root)
            drop = True
        except Exception:
            pass
        known = ja.load_settings().get("atlas_transforms", {})
        known = known if isinstance(known, dict) else {}

        def details(path):
            folder = known.get(os.path.normcase(os.path.abspath(path)))
            return {"transforms": Path(folder).name if folder else "",
                    "when": time.strftime("%Y-%m-%d %H:%M", time.localtime(os.path.getmtime(path)))}

        norm = lambda p: os.path.normcase(os.path.abspath(p))

        def stacks():
            """The recent list (shared with the aligner, which keeps section projects in it too) as JPX stacks: a project shown
            as the JPX it exports to (left out until it has one), each stack once, where it first comes (newest first).
            Returns the paths and, for each, the recent entries it stands for (itself and/or its projects)."""
            shown, stands_for = [], {}
            import section_project as sp
            for p in ja.load_recent():
                jpx = p
                if p.lower().endswith(".json"):
                    p = sp.resolve_recent_project(p)        # (renamed in its folder: found again, the list changed to it)
                    jpx = project_jpx(p)
                    if not jpx or not os.path.isfile(jpx):
                        continue
                k = norm(jpx)
                if k not in stands_for:
                    stands_for[k] = []
                    shown.append(jpx)
                stands_for[k].append(norm(p))
            return shown, stands_for

        def forget(path):
            gone = set(stands_for.get(norm(path), [norm(path)]))      # (the stack, and the projects shown as it)
            ja.save_settings(recent=[p for p in ja.load_recent() if norm(p) not in gone])

        while True:
            shown, stands_for = stacks()
            result = ask_open_file(
                self.root, shown, title="Step 6: a JPX to show in the atlas", noun="stack",
                filetypes=[("JPX stacks", "*.jpx"), ("All files", "*.*")],
                columns=[("name", "Stack", 240, "w", True), ("folder", "Folder", 380, "w", True),
                         ("transforms", "Atlas transforms (used last time)", 260, "w", True), ("when", "Modified", 150, "w", False)],
                details=details, on_remove=forget, drop=drop)
            if not result:
                return None
            path, from_list = result
            if os.path.isfile(path):
                return path
            messagebox.showerror("Can't open", f"This stack {'no longer exists' if from_list else 'was not found'}:\n{path}",
                                 parent=self.root)
            if from_list:
                forget(path)

    def joined(self, opened=None, found=None):
        """Called when the JPX is open and when the search is done: goes on once both are."""
        self.opened = opened or self.opened
        self.found = found or self.found
        if self.opened is None:
            return
        if self.found is None:
            self.set_phase("Waiting for the search for the atlas transforms...", True)
            return
        import transform_chooser
        folders = self.found[0]
        self.set_phase("Choosing the atlas transforms...", False)
        folder, self.restore_edits = _from_chooser(self.opened, transform_chooser.choose_transform_folder(
            self.root, self.path, folders, _remembered_folder_of(self.path)))
        if folder is None:
            self.close()
            return
        self.var_search.set("Atlas transforms: none (started from scratch)" if is_scratch(folder) else f"Atlas transforms: {folder.name}")
        self.with_folder(self.opened, folder, len(folders))

    def transforms_status(self, text, busy):
        """How the page's Load transforms is going, in this window's status line."""
        if busy:
            self.set_phase(text, True)
        else:
            self.phase = None
            self.progress.stop()
            self.var_status.set(text)

    def fail(self, text):
        if not self.closed:
            messagebox.showerror("Step 6", text, parent=self.root)
        self.close()

    def with_folder(self, stack, folder, n_found, read=None):
        if self.closed:
            return
        if read is None:           # (read off the Tk thread, then back here)
            self.set_phase("Starting from scratch..." if is_scratch(folder) else f"Reading the atlas transforms in {folder.name}...", False)
            read_in_background(folder, stack, lambda i, n: self.put("progress", (i, n)),
                               lambda reg, geometry, error: self.put("call", lambda: self.with_folder(
                                   stack, folder, n_found, (reg, geometry, error))))
            return
        reg, geometry, error = read
        if error is not None:
            self.fail(f"Couldn't read the transforms in\n{folder}\n\n{error}")
            return
        px, z0, dz, source = geometry
        if not dz:
            dz = simpledialog.askfloat("Step 6", _spacing_question(stack), parent=self.root, minvalue=1, maxvalue=1000)
            if not dz:
                self.close()
                return
            record_spacing(self.root, stack, float(dz))
            dz = -abs(dz)
        if reg is None:                                     # (Start from scratch)
            reg = scratch_registration(stack, px, z0, dz)
        reg.pixel_um, reg.z0_um, reg.z_spacing_um = px, z0, dz
        _remember_folder(stack, folder)
        self.sia = v3.StackInAtlas(stack, reg, {}, set(), None)
        self.sia.start_editing(folder, on_saved=lambda saved: _remember_folder(stack, saved),
                               restore=getattr(self, "restore_edits", False))
        attach_respace(self.sia, stack, lambda fn: self.put("call", fn))
        self.sia.on_load_transforms = lambda: self.put("call", lambda: not self.closed and load_other_transforms(
            self.root, lambda fn: self.put("call", fn), self.transforms_status, self.sia, stack))
        self.sia.on_close_request = lambda: self.put("call", self.close_from_page)
        if self.boxes:                  # (cell detection searches the JPX's own frames: only here, where they are what is shown)
            import detect_session
            # (on sia, as in _start_detection: Save as, the closing questions and close_parts look for them there)
            self.sia.detector = detect_session.DetectionSession(self.sia, [b for b in self.boxes if b.kind == b"jp2c"])
            self.sia.detector.ask_save = self.ask_save_from_page
            import frame_tiles          # (the 2D view sharpening as it zooms in: the frames read on demand)
            self.sia.frame_tiles = frame_tiles.FrameTiles(self.sia, [b for b in self.boxes if b.kind == b"jp2c"])
        problems = self.sia.mismatch()
        if abs(px - stack.pixel_um) > 1e-6:
            problems.append(f"{source} says {px} um per pixel, the JPX {stack.pixel_um}")
        self.set_phase(f"Atlas transforms from {folder.name}" + (f" (chosen from {n_found} folders)" if n_found > 1 else "")
                       + ". Reading the pictures...", True)
        if problems:
            messagebox.showwarning("Step 6: the transforms may not fit this stack",
                                   "NeuroInfo's atlas transforms may not fit this JPX:\n\n- " + "\n- ".join(problems),
                                   parent=self.root)
        threading.Thread(target=self.load, args=(stack, folder.name), daemon=True, name="atlas-load").start()

    def load(self, stack, folder_name):
        """(worker) The brain, then the frames coarse to fine, each added to the page as it is read."""
        from concurrent.futures import ThreadPoolExecutor
        import neuroinfo_stack as ns
        sia = self.sia
        try:
            v, f = v3.brain_shell()
            sia.view.set_shell(v, f)
        except (OSError, ValueError) as e:
            self.put("status", f"No brain outline ({e}); the sections are shown without it.")
        secs = [s for s in stack.sections if not s.placeholder and sia.section_number(s) in sia.reg.sections]
        sia.view.set_expected(len(secs), [{"id": s.frame, "order": sia.section_number(s) - 1,
                                           "label": f"{sia.section_number(s)}: {s.name}"} for s in secs])
        url = sia.view.start(open_browser=True)
        # (out of the way once the page is open: the window only has to stay open, which its note says)
        self.put("call", lambda: (self.show_button.state(["!disabled"]), self.root.iconify()))
        try:
            boxes = [b for b in (self.boxes or ns.read_boxes(stack.jpx_path)) if b.kind == b"jp2c"]
        except OSError as e:
            text = f"Couldn't read the JPX:\n{e}"
            self.put("call", lambda: self.fail(text))
            return
        order = [secs[i] for i in coarse_to_fine(len(secs))]
        done = 0
        with ThreadPoolExecutor(STANDALONE_WORKERS) as pool:
            frames = pool.map(lambda s: (s, load_small_frame(stack.jpx_path, boxes[s.frame], s.frame)), order)
            try:
                for sec, pv in frames:
                    if self.closed:
                        pool.shutdown(wait=False, cancel_futures=True)
                        return
                    if sia.colorize is None:
                        # (Step 6's own levels, as its Channels window last had them for this JPX; else as the aligner
                        # last showed it, if it did; else automatic, from this first frame)
                        import channel_levels
                        channel_levels.ChannelLevels(sia, remembered_levels(stack.jpx_path, pv[0].shape[2])
                                                     or auto_levels(pv[0], 2 ** stack.bit_depth - 1),
                                                     tiles_of=lambda: getattr(sia, "frame_tiles", None))
                    sia.previews[sec.frame] = pv
                    sia.frame_previews.add(sec.frame)
                    sia.add([sec])
                    done += 1
                    self.put("progress", (done, len(secs)))
                    self.put("status", f"{done} of {len(secs)} sections in the atlas (transforms from {folder_name}), "
                                       f"shown in your browser: {url}")
            except Exception as e:
                self.put("status", f"Stopped reading the pictures: {e}")
                return
        self.put("status", f"All {done} sections are in the atlas (transforms from {folder_name}), shown in your browser: {url}")

    def show(self):
        if self.sia is not None:
            self.sia.view.start(open_browser=True)

    def open_settings(self):
        """The Settings button: the assembler's Settings (the start window's too): a new atlas is shown by the open page at once."""
        import assembler_settings
        assembler_settings.settings_dialog(self.root, assembler_settings.updater())

    def ask_close(self):
        """The Close button and the window's X: with cells being found, or transforms or cells not saved yet, asks first."""
        if not ok_to_stop_detection(self.root, self.sia):
            return
        if self.sia is not None and asks_to_leave(self.sia):
            self.root.deiconify()               # (the window is minimized once the page is open: the question comes up with it)
            if not ok_to_leave_edits(self.root, self.sia):
                return
        self.close()

    def ask_save_from_page(self, title, folder, name, filetypes, ext):
        """(a server thread) The page's Export buttons: a Save dialog in this window, the name offered filled in. The window
        comes up over the browser to ask (it is minimized while the page is open) and goes back down after. The path
        chosen, or None (canceled, or the window closed)."""
        done, out = threading.Event(), {}

        def ask():
            try:
                if self.closed:
                    return
                from tkinter import filedialog
                try:
                    was_down = self.root.state() == "iconic"
                    self.root.deiconify()
                    self.root.lift()
                    self.root.attributes("-topmost", True)            # (over the browser, which has the focus)
                    self.root.after(300, lambda: not self.closed and self.root.attributes("-topmost", False))
                    self.root.focus_force()
                except Exception:
                    was_down = False
                out["path"] = filedialog.asksaveasfilename(parent=self.root, title=title, initialdir=folder,
                                                           initialfile=name, filetypes=filetypes + [("All files", "*.*")],
                                                           defaultextension=ext)
                if was_down and not self.closed:
                    self.root.iconify()
            finally:
                done.set()

        self.put("call", ask)
        while not done.wait(1.0):
            if self.closed:
                return None
        return out.get("path") or None

    def close_from_page(self):
        """The page's Close button: as the window's X. If it asks about unsaved work, the window comes up in front to ask
        (it is minimized while the page is open) and goes back down if the answer is Cancel."""
        if self.closed:
            return
        try:
            was_down = self.root.state() == "iconic"
        except Exception:
            was_down = False
        if self.sia is not None and asks_to_leave(self.sia):
            self.root.deiconify()
            self.root.lift()
            self.root.attributes("-topmost", True)            # (over the browser, which has the focus)
            self.root.after(300, lambda: not self.closed and self.root.attributes("-topmost", False))
            self.root.focus_force()
        self.ask_close()
        if not self.closed and was_down:
            self.root.iconify()

    def close(self):
        if self.closed:
            return
        flush_edits(self.sia)                      # (the latest edits kept now, not left to the autosave timer)
        self.closed = True
        _RETIRED.append(self)                # (never freed: see __init__)
        try:
            self.root.after_cancel(self.poll_id)
        except Exception:
            pass
        if self.sia is not None:
            close_parts(self.sia)
            self.sia.view.stop()
        try:
            self.root.destroy()
        except Exception:
            pass


_RETIRED = []      # closed StandaloneAtlasView windows, kept so that no worker thread frees their Tk objects


def run_standalone(path=None):
    """The start window's step 6, until its window is closed."""
    StandaloneAtlasView(path).run()
    gc.collect()                             # (what is left of it goes now, on this thread)

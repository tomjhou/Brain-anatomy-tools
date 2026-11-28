"""Step 6 of the section assembler (after step 5, exporting the JPX): the aligner's stack placed in the atlas (atlas_view3d), with NeuroInfo's atlas
registration (atlas_alignment). The aligner calls:

    open_atlas_view(app)     menu "Step 6: sections in the atlas (3D)" and the button "Step 6: View in the atlas (3D)"
    after_redraw(app)        at the end of every redraw: sends moved sections and the current one (cheap)
    close_atlas_view(app)    when the aligner closes

Which NeuroInfo section is which: section n of the transforms is the stack's n-th section (placeholders count), as the
JPX was when NeuroInfo registered it. Edits made in the aligner since then move the sections in 3D with them (the
transforms are on top of the stack's placement), but a reordered stack no longer matches: that is warned about.
"""
import os
import threading
from pathlib import Path

import numpy as np
from tkinter import filedialog, messagebox, simpledialog

import atlas_alignment as aa
import atlas_view3d as v3

REBUILD_CHECK_MS = 3000     # how often to look for section pictures that arrived since the 3D view was made


def _settings_key(stack):
    return os.path.normcase(os.path.abspath(stack.jpx_path)) if stack.jpx_path else ""


def _remembered_folder(app):
    import jpx_aligner as ja
    folder = ja.load_settings().get("atlas_transforms", {}).get(_settings_key(app.stack))
    return Path(folder) if folder and Path(folder).is_dir() else None


def _remember_folder(app, folder):
    import jpx_aligner as ja
    known = ja.load_settings().get("atlas_transforms", {})
    known = known if isinstance(known, dict) else {}
    known[_settings_key(app.stack)] = str(folder)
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


def _colorizer(app):
    """A colorize(img) that works off the Tk thread: the channel settings as they are now."""
    levels = [(bool(vis.get()), float(lo.get()), float(hi.get())) for vis, lo, hi in app.chan_vars]
    colors = [np.array(c.color, np.float32) / 255 for c in app.stack.channel_info]

    def colorize(img):
        rgb = np.zeros(img.shape[:2] + (3,), np.float32)
        for c, (vis, lo, hi) in enumerate(levels):
            if c < img.shape[2] and vis and c < len(colors):
                rgb += np.clip((img[..., c] - lo) / max(hi - lo, 1), 0, 1)[..., None] * colors[c]
        return np.clip(rgb, 0, 1)
    return colorize


def open_atlas_view(app):
    if app.stack is None:
        messagebox.showinfo("Step 6", "Open a stack first.", parent=app.root)
        return
    state = getattr(app, "atlas", None)
    if state is not None and state.get("sia") is not None:
        if state["sia"].stack is app.stack:
            state["sia"].view.start(open_browser=True)      # (already made: show it again)
            return
        close_atlas_view(app)                               # (made for a stack that was closed since)
    elif state is not None:
        return                                              # (being made)
    app.atlas = {"sia": None, "building": True, "built_previews": 0}
    app.var_status.set("Step 6: looking for NeuroInfo's atlas transforms...")
    stack = app.stack
    remembered = _remembered_folder(app)

    def find():
        try:
            folders = [(remembered, None)] if remembered else v3.find_transform_folders(stack.jpx_path) if stack.jpx_path else []
        except OSError:
            folders = []
        app.msgs.put(("call", lambda: _with_folder(app, stack, folders[0][0] if folders else None, len(folders))))
    threading.Thread(target=find, daemon=True, name="atlas-find").start()


def _with_folder(app, stack, folder, n_found):
    if stack is not app.stack:
        app.atlas = None
        return
    if folder is None:
        folder = filedialog.askdirectory(
            parent=app.root, initialdir=stack.folder, mustexist=True,
            title="NeuroInfo's atlas transforms of this stack (a folder of <stack>s00000001.txt ... files)")
        if not folder:
            app.atlas = None
            app.var_status.set("")
            return
        folder = Path(folder)
    try:
        reg = aa.read_transforms(folder)
    except (OSError, ValueError) as e:
        app.atlas = None
        messagebox.showerror("Step 6", f"Couldn't read the transforms in\n{folder}\n\n{e}", parent=app.root)
        return
    px, z0, dz, source = stack_geometry(stack)
    if not dz:
        dz = simpledialog.askfloat("Step 6", "Distance between sections (um)?", parent=app.root, minvalue=1, maxvalue=1000)
        if not dz:
            app.atlas = None
            return
        dz = -abs(dz)
    reg.pixel_um, reg.z0_um, reg.z_spacing_um = px, z0, dz
    _remember_folder(app, folder)
    sia = v3.StackInAtlas(stack, reg, dict(app.previews), set(app.frame_previews), _colorizer(app),
                          on_select=lambda frame: app.msgs.put(("call", lambda: _picked(app, frame))))
    app.atlas.update(sia=sia, folder=folder)
    problems = sia.mismatch()
    if abs(px - stack.pixel_um) > 1e-6:
        problems.append(f"{source} says {px} um per pixel, the stack {stack.pixel_um}")
    app.var_status.set(f"Step 6: atlas transforms from {folder.name}"
                       + (f" (the newest of {n_found} folders)" if n_found > 1 else "") + "; making the 3D view...")
    _build(app, sia, open_browser=True)
    if problems:
        messagebox.showwarning("Step 6: the transforms may not fit this stack",
                               "NeuroInfo's atlas transforms may not fit this stack:\n\n- " + "\n- ".join(problems),
                               parent=app.root)
    app.timer("atlas3d", REBUILD_CHECK_MS, lambda: _check_rebuild(app))


def _build(app, sia, open_browser=False):
    """Make every section's picture (worker thread), then show / refresh the page."""
    app.atlas["building"] = True
    sia.previews, sia.frame_previews, sia.colorize = dict(app.previews), set(app.frame_previews), _colorizer(app)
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
    cur = app.stack.sections[app.cur] if app.stack.sections else None
    key = None if cur is None else cur.frame
    if force or state.get("selected", -2) != key:
        state["selected"] = key
        sia.select(cur)


def close_atlas_view(app):
    state = getattr(app, "atlas", None)
    if state and state.get("sia") is not None:
        state["sia"].view.stop()
    app.atlas = None

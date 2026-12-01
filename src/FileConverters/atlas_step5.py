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

REBUILD_CHECK_MS = 3000     # how often to look for section pictures that arrived since the 3D view was made


def _settings_key(stack):
    return os.path.normcase(os.path.abspath(stack.jpx_path)) if stack.jpx_path else ""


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
    p = Path(stack.jpx_path) if stack.jpx_path else Path(stack.folder) / "stack"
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
    name = Path(stack.jpx_path).stem if stack.jpx_path else "stack"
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
    keeping their pictures. call(fn) runs fn on the Tk thread; status(text, busy) shows how it goes."""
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
            folders = v3.find_transform_folders(stack.jpx_path) if stack.jpx_path else []
        except OSError:
            folders = []
        call(lambda: choose(folders))

    def choose(folders):
        import transform_chooser
        status("Choose the atlas transforms (in the Section Assembler's window)...", False)
        folder, restore = _from_chooser(stack, transform_chooser.choose_transform_folder(
            root, stack.jpx_path or stack.folder, folders, sia.transforms_folder, always_ask=True))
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
    remembered = _remembered_folder(stack)

    def find():
        try:
            folders = v3.find_transform_folders(
                stack.jpx_path, progress=lambda text: app.msgs.put(("status", f"Step 6: atlas transforms: {text}..."))) \
                if stack.jpx_path else []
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
    folder, restore = _from_chooser(stack, transform_chooser.choose_transform_folder(app.root, stack.jpx_path or stack.folder,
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
        dz = simpledialog.askfloat("Step 6", "Distance between sections (um)?", parent=app.root, minvalue=1, maxvalue=1000)
        if not dz:
            app.atlas = None
            return
        dz = -abs(dz)
    if reg is None:                                         # (Start from scratch)
        reg = scratch_registration(stack, px, z0, dz)
    reg.pixel_um, reg.z0_um, reg.z_spacing_um = px, z0, dz
    _remember_folder(stack, folder)
    sia = v3.StackInAtlas(stack, reg, dict(app.previews), set(app.frame_previews), _colorizer(app),
                          on_select=lambda frame: app.msgs.put(("call", lambda: _picked(app, frame))))
    app.atlas.update(sia=sia, folder=folder)
    sia.start_editing(folder, on_saved=lambda saved: _remember_folder(stack, saved), restore=app.atlas.get("restore", False))
    sia.on_load_transforms = lambda: app.msgs.put(("call", lambda: stack is app.stack and load_other_transforms(
        app.root, lambda fn: app.msgs.put(("call", fn)), lambda text, busy: app.var_status.set(text and f"Step 6: {text}"),
        sia, stack)))
    problems = sia.mismatch()
    if abs(px - stack.pixel_um) > 1e-6:
        problems.append(f"{source} says {px} um per pixel, the stack {stack.pixel_um}")
    app.var_status.set(f"Step 6: atlas transforms from {folder.name}"
                       + (f" (chosen from {n_found} folders)" if n_found > 1 else "") + "; making the 3D view...")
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


def flush_edits(sia):
    """Unsaved atlas edits kept now (the autosave), rather than left to its timer, which may not run before the program ends."""
    editor = getattr(sia, "editor", None) if sia is not None else None
    if editor is not None and editor.dirty:
        if editor._autosave_timer is not None:
            editor._autosave_timer.cancel()
        editor._autosave()


def ask_unsaved_on_close(root, editor):
    """(Tk thread) Closing with atlas edits not saved: "save" (Save transforms as..., then close), "close" (without saving:
    they are kept on this computer and offered back), or None (stay)."""
    import tkinter as tk
    from tkinter import ttk
    dlg = tk.Toplevel(root)
    dlg.withdraw()
    dlg.title("Step 6: atlas edits not saved")
    dlg.transient(root)
    dlg.resizable(False, False)
    f = ttk.Frame(dlg, padding=16)
    f.pack(fill=tk.BOTH)
    base = Path(editor.base_folder).name
    ttk.Label(f, wraplength=440, justify="left", font=("Segoe UI", 10, "bold"),
              text="Your atlas edits are not saved.").pack(anchor="w")
    ttk.Label(f, wraplength=440, justify="left",
              text="No transform files have been written for them yet. Save transforms as... writes them into a new folder "
                   "beside the JPX (for NeuroInfo), as the page's button does.\n\nClosing without saving keeps them on this "
                   f"computer: they are offered back the next time you open this stack with {base} (or load those "
                   "transforms on the page).").pack(anchor="w", pady=(6, 0))
    answer = {"choice": None}

    def done(choice):
        answer["choice"] = choice
        dlg.destroy()
    row = ttk.Frame(f)
    row.pack(fill=tk.X, pady=(14, 0))
    ttk.Button(row, text="Cancel", command=lambda: done(None)).pack(side=tk.RIGHT)
    ttk.Button(row, text="Close without saving", command=lambda: done("close")).pack(side=tk.RIGHT, padx=(0, 6))
    save = ttk.Button(row, text="Save transforms as...", command=lambda: done("save"), default="active")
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
    dlg.grab_set()
    dlg.wait_window()
    return answer["choice"]


def save_as_from_window(root, editor):
    """(Tk thread) Save transforms as..., asked in this window (the page may be closed already): the folder's name beside the
    JPX, checked as the page checks it. True once saved; False if cancelled."""
    import atlas_edit
    name = editor.default_save_name()
    where = Path(editor.jpx_path).parent
    while True:
        name = simpledialog.askstring(
            "Step 6: save transforms as",
            f"Folder name (beside the JPX, in {where}; \"{atlas_edit.SUFFIX}\" is added to it):",
            initialvalue=name, parent=root)
        if name is None:
            return False
        check = editor.save_check(name)
        if check["error"]:
            messagebox.showerror("Step 6: save transforms as", check["error"], parent=root)
            continue
        overwrite = False
        if check["exists"]:
            if not messagebox.askyesno("Step 6: save transforms as",
                                       f"{Path(check['folder']).name} holds transforms saved from Step 6 before.\n\n"
                                       "Write over them?", icon="warning", default="no", parent=root):
                continue
            overwrite = True
        try:
            root.config(cursor="watch")
            root.update_idletasks()
            folder = editor.save(name, overwrite=overwrite)
        except (OSError, ValueError) as e:
            messagebox.showerror("Step 6: save transforms as", f"Couldn't save the transforms:\n\n{e}", parent=root)
            continue
        finally:
            try:
                root.config(cursor="")
            except Exception:
                pass
        messagebox.showinfo("Step 6: saved", f"The transforms are saved in\n{folder}", parent=root)
        return True


def close_atlas_view(app):
    state = getattr(app, "atlas", None)
    if state and state.get("sia") is not None:
        flush_edits(state["sia"])
        state["sia"].view.stop()
    app.atlas = None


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


def load_small_frame(jpx_path, frame_box, index):
    """A JPX frame at about STANDALONE_FRAME_PX, as (img HxWxC, kx, ky) like the aligner's previews; cached on disk."""
    import hashlib
    import jpx_aligner as ja
    st = os.stat(jpx_path)
    key = f"atlas3d|{os.path.abspath(jpx_path).lower()}|{st.st_size}|{st.st_mtime_ns}|{index}|{STANDALONE_FRAME_PX}"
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
        gc.collect()
        self.root = tk.Tk()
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
        self.show_button = ttk.Button(row, text="Show in the browser again", command=self.show, state="disabled")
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
                    payload()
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
                self.put("call", lambda: self.fail(f"Couldn't open the JPX:\n{e}"))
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

        def forget(path):
            key = os.path.normcase(os.path.abspath(path))
            ja.save_settings(recent=[p for p in ja.load_recent() if os.path.normcase(os.path.abspath(p)) != key])

        while True:
            result = ask_open_file(
                self.root, ja.load_recent(), title="Step 6: a JPX to show in the atlas", noun="stack",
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
            dz = simpledialog.askfloat("Step 6", "Distance between sections (um)?", parent=self.root, minvalue=1, maxvalue=1000)
            if not dz:
                self.close()
                return
            dz = -abs(dz)
        if reg is None:                                     # (Start from scratch)
            reg = scratch_registration(stack, px, z0, dz)
        reg.pixel_um, reg.z0_um, reg.z_spacing_um = px, z0, dz
        _remember_folder(stack, folder)
        self.sia = v3.StackInAtlas(stack, reg, {}, set(), None)
        self.sia.start_editing(folder, on_saved=lambda saved: _remember_folder(stack, saved),
                               restore=getattr(self, "restore_edits", False))
        self.sia.on_load_transforms = lambda: self.put("call", lambda: not self.closed and load_other_transforms(
            self.root, lambda fn: self.put("call", fn), self.transforms_status, self.sia, stack))
        self.sia.on_close_request = lambda: self.put("call", self.close_from_page)
        if self.boxes:                  # (cell detection searches the JPX's own frames: only here, where they are what is shown)
            import detect_session
            self.detector = detect_session.DetectionSession(self.sia, [b for b in self.boxes if b.kind == b"jp2c"])
            import frame_tiles          # (the 2D view sharpening as it zooms in: the frames read on demand)
            self.frame_tiles = frame_tiles.FrameTiles(self.sia, [b for b in self.boxes if b.kind == b"jp2c"])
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
            self.put("call", lambda: self.fail(f"Couldn't read the JPX:\n{e}"))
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
                        sia.colorize = colorizer(auto_levels(pv[0], 2 ** stack.bit_depth - 1), stack.channel_info)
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
        """The Close button and the window's X: with atlas edits not saved yet, asks first (they are kept either way)."""
        editor = getattr(self.sia, "editor", None) if self.sia is not None else None
        if editor is not None and editor.dirty:
            self.root.deiconify()               # (the window is minimized once the page is open: the question comes up with it)
            choice = ask_unsaved_on_close(self.root, editor)
            if choice is None or (choice == "save" and not save_as_from_window(self.root, editor)):
                return
        self.close()

    def close_from_page(self):
        """The page's Close button: as the window's X. If it asks about unsaved edits, the window comes up in front to ask
        (it is minimized while the page is open) and goes back down if the answer is Cancel."""
        if self.closed:
            return
        try:
            was_down = self.root.state() == "iconic"
        except Exception:
            was_down = False
        editor = getattr(self.sia, "editor", None) if self.sia is not None else None
        if editor is not None and editor.dirty:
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

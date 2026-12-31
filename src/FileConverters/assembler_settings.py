"""The section assembler's Settings dialog: the atlas Step 6 draws, automatic updates (running from the source folder only), and
the logs. One dialog for every window: the start window's Settings button, the loader's (Steps 1-3) Settings button, the
alignment tool's File > Settings..., and the Step 6 window's Settings button. Everything is saved as soon as it changes; a new
atlas is shown at once by a Step 6 page that is open (atlas_view3d.set_atlas_choice tells it)."""
import os
import subprocess
import sys
import tkinter as tk
from tkinter import messagebox, ttk
from modal import hold_input

AUTO_UPDATE_NOTE = ("Applies to all the Brain-anatomy-tools apps on this computer. The assembler updates only while this start window is\n"
                    "showing, never while a tool is open. Off: the Check for updates button only says that updates are available.")


def updater():
    """app_update, or None: the packaged .exe is not a folder from GitHub (nothing to update), and app_update is in src, above this folder."""
    if getattr(sys, "frozen", False):
        return None
    try:
        import app_update
        return app_update
    except ImportError:
        return None


def visible_path_of(path):
    """`path` as Explorer sees it (app_identity.visible_path: a Microsoft Store Python keeps what it writes under AppData elsewhere)."""
    try:
        from app_identity import visible_path
        return visible_path(path)
    except ImportError:
        return path


def this_runs_log():
    """The file what this run prints goes to (started with no console: see use_windowless_log), as Explorer sees it; else None."""
    name = getattr(sys.stdout, "name", None)
    if not isinstance(name, str) or not name.lower().endswith(".log") or not os.path.isfile(name):
        return None
    return visible_path_of(name)


def open_log_folder():
    """Explorer (Finder) on the log folder: this run's log selected; with a console there is none, so the folder where it would be
    (or, if that is not there yet, the one with the export log, jpx_aligner_export.log)."""
    log = this_runs_log()
    try:
        if log:
            from app_identity import open_log_folder as show
            show(log)
            return
        local = os.environ.get("LOCALAPPDATA", os.path.expanduser("~"))
        folder = os.path.join(local, "JhouLab", "logs")
        if sys.platform == "darwin":
            folder = os.path.join(os.path.expanduser("~"), "Library", "Logs", "JhouLab")
        elif not os.path.isdir(visible_path_of(folder)):
            folder = os.path.join(local, "JhouLab")
        folder = visible_path_of(folder)
        os.makedirs(folder, exist_ok=True)
        if sys.platform == "win32":
            os.startfile(folder)
        else:
            subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", folder])
    except Exception as e:
        messagebox.showerror("Open log folder", f"Could not open the log folder:\n{e}")


def atlas_settings(parent):
    """The Settings' Atlas box: which annotation volume Step 6 draws (atlas_view3d.atlas_choice), saved at once. Standard: Allen's CCF 2020,
    Step 6's own copy (ccf_download); NeuroInfo: one of the atlases installed into NeuroInfo; Custom: any 25 um annotation file."""
    import atlas_view3d as v3
    box = ttk.LabelFrame(parent, text="Atlas (Step 6)", padding=(10, 6))
    choice = v3.atlas_choice()
    source = tk.StringVar(box, choice["source"])
    listed = v3.neuroinfo_atlases()
    installed = [a for a in listed if a["voxel_um"] is None or abs(a["voxel_um"] - v3.CCF_VOXEL_UM) < 0.01]
    others = [a for a in listed if a not in installed]
    import ccf_download
    standard = v3.standard_ccf_annotation(download=False)
    custom = {"path": choice["path"] if choice["source"] == "custom" else None}
    note = dict(foreground="gray30", justify=tk.LEFT)

    ttk.Radiobutton(box, text="Standard: Allen CCF 2020", value="standard", variable=source,
                    command=lambda: changed()).grid(row=0, column=0, columnspan=3, sticky="w")
    ttk.Label(box, text=str(standard) if standard else
              f"Not downloaded yet: it is downloaded (about 3.7 MB) into {ccf_download.ROOT} when Step 6 first needs it." +
              (f"\nThe last try failed: {ccf_download.last_error()}" if ccf_download.last_error() else ""),
              **note).grid(row=1, column=0, columnspan=3, sticky="w", padx=(22, 0))

    ttk.Radiobutton(box, text="Installed in NeuroInfo:", value="neuroinfo", variable=source,
                    command=lambda: changed(), state=tk.NORMAL if installed else tk.DISABLED).grid(row=2, column=0, sticky="w", pady=(6, 0))
    names = [a["name"] for a in installed]
    picked = tk.StringVar(box, choice["name"] if choice["source"] == "neuroinfo" and choice["name"] in names else (names[0] if names else ""))
    combo = ttk.Combobox(box, textvariable=picked, values=names, state="readonly" if installed else tk.DISABLED, width=48)
    combo.grid(row=2, column=1, columnspan=2, sticky="we", pady=(6, 0))
    combo.bind("<<ComboboxSelected>>", lambda e: (source.set("neuroinfo"), changed()))
    where = (f"In {v3.NEUROINFO_ATLASES}" if installed else f"None found in {v3.NEUROINFO_ATLASES}")
    if others:
        where += "\n(not listed, not 25 µm: " + ", ".join(a["name"] for a in others) + ")"
    ttk.Label(box, text=where, **note).grid(row=3, column=0, columnspan=3, sticky="w", padx=(22, 0))

    ttk.Radiobutton(box, text="Custom file:", value="custom", variable=source,
                    command=lambda: changed()).grid(row=4, column=0, sticky="w", pady=(6, 0))
    custom_label = ttk.Label(box, text="", width=48, anchor="w")
    custom_label.grid(row=4, column=1, sticky="we", pady=(6, 0))
    ttk.Button(box, text="Choose…", command=lambda: choose_custom()).grid(row=4, column=2, sticky="e", padx=(6, 0), pady=(6, 0))
    ttk.Label(box, text="A 25 µm annotation volume (.nii, .nii.gz or .nrrd) in the CCF's frame. Region names come from an Allen-style\n"
                        "ontology*.csv beside it, if there is one.", **note).grid(row=5, column=0, columnspan=3, sticky="w", padx=(22, 0))
    ttk.Label(box, text="A change applies at once, also to a Step 6 page that is open (its outlines, names and brain are redrawn).",
              **note).grid(row=6, column=0, columnspan=3, sticky="w", pady=(8, 0))
    status = ttk.Label(box, text="", foreground="#a33", justify=tk.LEFT)
    status.grid(row=7, column=0, columnspan=3, sticky="w", pady=(4, 0))
    box.columnconfigure(1, weight=1)
    last = {"source": choice["source"], "saved": (choice["source"], choice["path"])}

    def show_custom():
        p = custom["path"]
        custom_label.config(text=(p if len(p) < 60 else "…" + p[-58:]) if p else "(none chosen)")

    def choose_custom():
        from tkinter import filedialog
        start = os.path.dirname(custom["path"]) if custom["path"] else (str(v3.NEUROINFO_ATLASES) if v3.NEUROINFO_ATLASES.is_dir() else None)
        path = filedialog.askopenfilename(parent=box.winfo_toplevel(), title="Choose an atlas annotation volume", initialdir=start,
                                          filetypes=(("Annotation volumes", "*.nrrd *.nii *.nii.gz *.gz"), ("All files", "*.*")))
        if not path:
            return False
        if path.lower().endswith(".nrrd"):
            voxel = v3.nrrd_voxel_um(path)
            if voxel is not None and abs(voxel - v3.CCF_VOXEL_UM) > 0.01:
                status.config(text=f"{os.path.basename(path)} has {voxel:g} µm voxels; a 25 µm annotation is needed.")
                return False
        custom["path"] = os.path.normpath(path)
        show_custom()
        source.set("custom")
        changed()
        return True

    def changed():
        s = source.get()
        status.config(text="")
        if s == "custom" and not custom["path"] and not choose_custom():
            source.set(last["source"])           # (no file chosen: as it was)
            return
        try:
            if s == "neuroinfo":
                a = next(a for a in installed if a["name"] == picked.get())
                key = (s, a["annotation"])
            else:
                key = (s, custom["path"] if s == "custom" else None)
            if key == last["saved"]:
                return                           # (the same atlas again: nothing to redraw)
            if s == "neuroinfo":
                v3.set_atlas_choice("neuroinfo", a["annotation"], a["ontology"], a["name"])
            elif s == "custom":
                v3.set_atlas_choice("custom", custom["path"])
            else:
                v3.set_atlas_choice("standard")
                if standard is None:
                    status.config(text="Not downloaded yet: Step 6 downloads it when it first needs it.")
            last["source"], last["saved"] = s, key
        except (OSError, StopIteration, ValueError) as e:
            status.config(text=f"Couldn't save the choice: {e}")

    show_custom()
    return box


def export_settings(parent):
    """The Settings' Export box: how many sections an export renders at once (jpx_aligner.export_parallel), saved at once."""
    import jpx_aligner as ja
    box = ttk.LabelFrame(parent, text="Export (Step 4)", padding=(10, 6))
    row = ttk.Frame(box)
    row.pack(anchor=tk.W)
    ttk.Label(row, text="Sections encoded at once:").pack(side=tk.LEFT)
    var = tk.StringVar(box, str(ja.export_parallel()))
    combo = ttk.Combobox(row, textvariable=var, values=[str(n) for n in ja.EXPORT_PARALLEL_CHOICES], state="readonly", width=4)
    combo.pack(side=tk.LEFT, padx=(6, 0))
    combo.bind("<<ComboboxSelected>>", lambda e: ja.save_settings(**{ja.EXPORT_PARALLEL_KEY: int(var.get())}))
    ttk.Label(box, text=f"More at once uses more of the processors, and roughly 10-20 GB more memory each for a large stack (fewer are\n"
                        f"used if memory is short). The default is {ja.ns.EXPORT_PARALLEL}. Applies from the next export; the export log\n"
                        "says how many were used.",
              foreground="gray30", justify=tk.LEFT).pack(anchor=tk.W, pady=(2, 0))
    return box


def settings_dialog(root, app_update=None):
    """The Settings dialog over `root` (any of the assembler's windows): the atlas Step 6 uses, whether updates are downloaded
    automatically (saved at once, for all the apps; only with app_update, i.e. running from the source folder), and the logs.
    One at a time per window: asked again, the open one comes to the front."""
    old = getattr(root, "_settings_dialog", None)
    try:
        if old is not None and old.winfo_exists():
            old.lift()
            old.focus_set()
            return old
    except tk.TclError:
        pass
    dlg = tk.Toplevel(root)
    root._settings_dialog = dlg
    dlg.title("Settings")
    dlg.resizable(False, False)
    dlg.transient(root)
    body = ttk.Frame(dlg, padding=16)
    body.pack(fill=tk.BOTH, expand=True)
    try:
        atlas_settings(body).pack(fill=tk.X, pady=(0, 10))
    except Exception as e:                  # (the rest of Settings still works)
        ttk.Label(body, text=f"The atlas settings couldn't be shown: {e}", foreground="#a33").pack(anchor=tk.W, pady=(0, 10))
    if app_update is not None:
        box = ttk.LabelFrame(body, text="Updates", padding=(10, 6))
        box.pack(fill=tk.X, pady=(0, 10))
        auto = tk.BooleanVar(dlg, app_update.auto_update_enabled())
        ttk.Checkbutton(box, text="Download updates automatically at start-up, then restart", variable=auto,
                        command=lambda: app_update.set_auto_update(auto.get())).pack(anchor=tk.W)
        ttk.Label(box, text=AUTO_UPDATE_NOTE, foreground="gray30", justify=tk.LEFT).pack(anchor=tk.W, pady=(2, 0))
    try:
        export_settings(body).pack(fill=tk.X, pady=(0, 10))
    except Exception as e:
        ttk.Label(body, text=f"The export settings couldn't be shown: {e}", foreground="#a33").pack(anchor=tk.W, pady=(0, 10))
    logs = ttk.LabelFrame(body, text="Logs", padding=(10, 6))
    logs.pack(fill=tk.X)
    ttk.Button(logs, text="Open log folder", command=open_log_folder).pack(anchor=tk.W)
    ttk.Label(logs, text="What the assembler printed this run, shown selected (the export log is in the folder above it).",
              foreground="gray30", justify=tk.LEFT).pack(anchor=tk.W, pady=(2, 0))
    ttk.Button(body, text="Close", command=dlg.destroy).pack(anchor=tk.E, pady=(12, 0))
    dlg.bind("<Escape>", lambda e: dlg.destroy())
    dlg.geometry(f"+{root.winfo_rootx() + 40}+{root.winfo_rooty() + 40}")      # (on the window's own monitor: no clamping at 0)
    hold_input(dlg)
    return dlg

"""The start window: three cards.

  Steps 1-3  Load / detect / order - choose Zeiss .czi slide scans, find the sections on them, put them in order (section_loader).
  Steps 4-5  Align, export         - the alignment tool (jpx_aligner); after steps 1-3 it opens with those sections, in memory.
  Step 6     View in the atlas     - a JPX as it is, in 3D, placed by NeuroInfo's atlas registration (atlas_step5.run_standalone);
                                     the alignment tool has the same view of what it has open (its "Step 6" button).

Run with a file name (a .jpx, or a project saved by step 1) to go straight to the alignment tool."""
import os
import queue
import subprocess
import sys
import threading
import tkinter as tk
from tkinter import messagebox, ttk

if __name__ == "__main__" and not getattr(sys, "frozen", False):
    # Started with no console (pythonw.exe from run-assembler.bat; the macOS app): what it prints goes to a log file, errors to a message
    # box naming it (app_identity.py is in src, above this folder; added after this folder, whose modules come first)
    sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    try:
        from app_identity import use_windowless_log
        use_windowless_log("section_assembler", "The section assembler")
    except ImportError:
        pass

import neuroinfo_stack as ns

ns.ensure_packages({"PIL": "pillow"})

# --- updates: as in the other apps (app_update.py, in src: the setting is one for all the apps on this computer)

from assembler_settings import settings_dialog, updater as _updater      # (Settings: shared with the tools' windows)
from modal import input_holder
import tk_windows

UPDATES = {"started": False, "done": False, "changes": None, "auto_tried": False, "error": None}    # (the check at launch: once per run, not per start window)


def _watch_for_updates(app_update):
    """At the first start window: looks on GitHub for newer commits in a background thread (its answer is kept in UPDATES, for whichever
    start window is showing when it comes). Silent on any failure (offline, ...): the button reports those when it is used."""
    if UPDATES["started"]:
        return
    UPDATES["started"] = True

    def work():
        try:
            UPDATES["changes"] = app_update.check(app_update.repo_root())
        except Exception:
            UPDATES["changes"] = None
        UPDATES["done"] = True
    threading.Thread(target=work, daemon=True).start()


def restart():
    """Starts the assembler again (the same Python: in the same console window when it has one, else again with none) and ends this run."""
    args = [sys.executable, os.path.abspath(sys.argv[0])] + sys.argv[1:]
    sys.stdout.flush()
    sys.stderr.flush()
    if os.name == "nt":
        subprocess.Popen(args, close_fds=True)
        os._exit(0)                     # (not sys.exit: background threads would hold it open)
    os.execv(sys.executable, args)


def _starts(root, enabled):
    """The Start buttons on or off: off while an update replaces the program files (a tool started then could load half of the old
    version and half of the new)."""
    for b in getattr(root, "start_buttons", []):
        b.config(state=tk.NORMAL if enabled else tk.DISABLED)


def _idle_text(changes):
    return f"Update available ({len(changes)} change{'s' if len(changes) != 1 else ''})" if changes else "Check for updates"


def check_for_update(root, button, app_update):
    """The start window's Check for updates button: looks on GitHub for newer commits, says what is new, and on a yes brings the apps' folder up to
    date and offers to restart the assembler (app_update.UpdateCheck does it, for all the apps: what is the assembler's own is the hooks below).
    Changes the check at launch found are asked about at once, without looking again. After a failed automatic update, it first says
    why (see _update_buttons)."""
    error = UPDATES.get("error")
    if error:
        UPDATES["error"] = None
        again = messagebox.askyesno("Update failed", error + "\n\nTry the update again now?", icon="warning", parent=root)
        button.config(text=_idle_text(UPDATES["changes"]))
        if not again:
            return

    def busy(label, updating):
        if label is None:
            button.config(text=_idle_text(UPDATES["changes"]), state=tk.NORMAL)
            _starts(root, True)
            return
        button.config(state=tk.DISABLED)
        if label:
            button.config(text=label.replace("...", "\u2026"))
        _starts(root, not updating)

    def found(changes):
        UPDATES["changes"] = changes or None

    def restart_assembler(parent):
        root.destroy()
        restart()

    app_update.UpdateCheck(root, "assembler", {"busy": busy, "found": found, "restart": restart_assembler}).start(UPDATES["changes"] or None)


def _update_buttons(root, header, app_update):
    """Settings and Check for updates, at the top right of the start window; the check at launch shown on the button as it comes in, and
    with "Download updates automatically" on, its updates downloaded (see app_update.AutoUpdate) and the assembler restarted."""
    ttk.Button(header, text="Settings…", command=lambda: settings_dialog(root, app_update)).pack(side=tk.RIGHT, anchor="n")
    button = ttk.Button(header, text=_idle_text(UPDATES["changes"]))
    button.configure(command=lambda: check_for_update(root, button, app_update))
    button.pack(side=tk.RIGHT, anchor="n", padx=(0, 6))
    _watch_for_updates(app_update)

    def blocked():
        try:
            top = input_holder(root)
            return top is not None and top is not root and top.winfo_exists()
        except (tk.TclError, KeyError):
            return False

    def status(text):
        button.config(text=text or _idle_text(UPDATES["changes"]), state=tk.DISABLED if text == "Updating..." else tk.NORMAL)
        _starts(root, text != "Updating...")

    def restart_now():
        root.destroy()
        restart()

    def failed(text):
        """The update could not be applied: the button says so (in later start windows of this run too), and clicking it tells why."""
        UPDATES["error"] = text
        button.config(text=app_update.AUTO_FAILED_LABEL, state=tk.NORMAL)
        _starts(root, True)

    def wait():
        if not root.winfo_exists():
            return
        if not UPDATES["done"]:
            root.after(500, wait)
            return
        if str(button.cget("state")) != "disabled":
            button.config(text=app_update.AUTO_FAILED_LABEL if UPDATES.get("error") else _idle_text(UPDATES["changes"]))
        if UPDATES["changes"] and app_update.auto_update_enabled() and not UPDATES["auto_tried"]:
            UPDATES["auto_tried"] = True
            app_update.AutoUpdate(root, {"busy": lambda: str(button.cget("state")) == "disabled", "blocked": blocked, "status": status,
                                         "keep_open": lambda: None, "restart": restart_now, "failed": failed, "app": "assembler"}).start()
    root.after(500, wait)


MONITOR_NAME = "assembler"     # (screen_area's memory of the monitor: the start window, the loader and the aligner share it)


def choose():
    """The start window. Returns "detect", "align", "atlas" or None (closed)."""
    root = tk.Tk()
    root.title("Section alignment")
    root.resizable(False, False)
    choice = []
    outer = ttk.Frame(root, padding=28)
    outer.pack()
    header = ttk.Frame(outer)
    header.pack(fill=tk.X)
    ttk.Label(header, text="Brain section assembler", font=("Segoe UI", 18, "bold")).pack(side=tk.LEFT, anchor="w")
    app_update = _updater()
    if app_update is not None:
        _update_buttons(root, header, app_update)
    else:                                     # (the packaged .exe: no updates, but the atlas and the logs)
        ttk.Button(header, text="Settings…", command=lambda: settings_dialog(root, None)).pack(side=tk.RIGHT, anchor="n")
    ttk.Label(outer, text="Steps 1-3 load and order the sections. Steps 4-5 align and export them. Step 6 shows a JPX in the atlas.",
              foreground="gray30").pack(anchor="w", pady=(2, 18))

    def card(number, title, text, key, primary):
        f = tk.Frame(outer, bd=1, relief="solid", padx=16, pady=12, bg="white")
        f.pack(fill=tk.X, pady=6)
        tk.Label(f, text=number, font=("Segoe UI", 14, "bold"), fg="#1f5fa8", bg="white", width=9).pack(side=tk.LEFT)
        mid = tk.Frame(f, bg="white")
        mid.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(8, 16))
        tk.Label(mid, text=title, font=("Segoe UI", 13, "bold"), bg="white", anchor="w").pack(fill=tk.X)
        tk.Label(mid, text=text, bg="white", fg="gray30", anchor="w", justify="left", wraplength=360).pack(fill=tk.X)
        b = ttk.Button(f, text="Start", width=10, command=lambda: (choice.append(key), root.destroy()))
        b.pack(side=tk.RIGHT)
        root.start_buttons = getattr(root, "start_buttons", []) + [b]
        if primary:
            b.focus_set()

    card("Steps 1-3", "Load / detect / order images",
         "Choose slide scans (.czi) or section images (.jp2, .tif, ...), find the sections on them, and put the sections in order. Or open a .jpx stack to reorder its sections.", "detect", True)
    card("Steps 4-5", "Align images, export JPX",
         "Line up the sections (step 4) and export the stack (step 5). Opens the sections from steps 1-3, or a JPX you already have.",
         "align", False)
    card("Step 6", "View in the atlas (3D)",
         "Show a JPX's sections in a see-through brain, placed by NeuroInfo's atlas registration. Opens the JPX as it is: "
         "nothing is aligned, located or exported.", "atlas", False)
    ttk.Separator(outer).pack(fill=tk.X, pady=(14, 8))
    ttk.Style(root).configure("Exit.TButton", font=("Segoe UI", 13))
    ttk.Button(outer, text="Exit", width=24, style="Exit.TButton", command=root.destroy).pack(side=tk.BOTTOM, ipady=6, pady=(0, 4))   # (centered)
    try:        # (on the monitor the assembler's windows were last on: see main; and which one that is, when it is moved)
        import screen_area
        screen_area.center_on_home(root, vertical=1 / 3)
        screen_area.track(root)
        screen_area.remember_monitor(root, MONITOR_NAME)
    except Exception:
        pass
    tk_windows.keep(root)         # (closed, it is not freed by a thread of the next window's)
    root.mainloop()
    return choice[0] if choice else None


def run_aligner(stack=None, path=None, open_dialog=False, back_to_start=False):
    """The alignment tool, until its window is closed. With back_to_start, closing it returns here (to show the start window again)."""
    import jpx_aligner as J
    app = J.Aligner(path if stack is None else None)
    app.return_to_launcher = back_to_start
    if stack is not None:
        app.show_stack(stack, path)
    elif open_dialog and path is None:
        app.root.after(200, app.open_dialog)
    app.run()
    return app.back_to_ordering


def detect_and_align(add=None):
    """Steps 1-3 (the loader), then step 4 (the alignment tool). The alignment tool's "Back to step 3" hides its window and shows the loader
    at the ordering tab with the same project; the loader's Next then brings the same alignment window back, as it was (zoom, brightness,
    the pictures loaded, loading carrying on meanwhile), with the sections in the new order. Only if the project changed in a way that
    needs it (outlines redrawn, another JPX) is a new alignment window made, from the project (its saved alignment is kept).
    `add`: files to add to the first loader's new project, as if chosen in its Add images (e.g. a Leica .xlef from Explorer's Open with)."""
    import jpx_aligner
    import section_loader
    import section_project as sp
    jpx_aligner.install_crash_log()      # (steps 1-3 too: a crash there left no trace)
    aligner, resume = None, None
    while True:
        loader = section_loader.SectionLoader()
        if aligner is not None:                  # (quitting here closes Step 6 too: cells being found, or work not saved, asked about)
            loader.ok_to_quit = (lambda a=aligner, lo=loader: __import__("atlas_step5").ok_to_stop_detection(
                lo.root, (getattr(a, "atlas", None) or {}).get("sia")))
            loader.ok_to_leave_edits = (lambda a=aligner, lo=loader: __import__("atlas_step5").ok_to_leave_edits(
                lo.root, (getattr(a, "atlas", None) or {}).get("sia")))
        if resume:
            loader.resume(resume, 2)
        elif add:
            loader.root.after(300, lambda lo=loader, p=os.path.normpath(add): lo.add_slides([p]))
            add = None
        stack = loader.run()
        if stack is None:                        # (the loader was closed: the hidden alignment window goes too)
            if aligner is not None:
                aligner.shutdown()
            return
        project = loader.project
        ordered = None
        if aligner is not None and aligner.reuse_info is not None:
            ordered = sp.reuse_order(aligner.reuse_info, project, aligner.stack, stack)
        if ordered is not None:
            aligner.show_again(ordered, project.z_spacing_um)
        else:
            if aligner is not None:
                aligner.shutdown()
            aligner = jpx_aligner.Aligner(None)
            aligner.return_to_launcher = True
            aligner.show_stack(stack, project.path)
            aligner.set_start_brightness(loader.aligner_brightness())   # (the ordering tab's Auto / Full scale)
            aligner.reuse_info = sp.reuse_info(project, stack)
        aligner.run()
        if not aligner.back_to_ordering:         # (the alignment window was closed: back to the start window)
            return
        resume = project.path


def warn_if_h5py_missing():
    """Up front, before any work: say so when h5py (which reads NeuroInfo case files) could not be installed. Returns
    False if the user chose to stop."""
    if not ns.H5PY_PROBLEM:
        return True
    from tkinter import messagebox
    root = tk.Tk()
    tk_windows.keep(root)
    root.withdraw()
    try:
        return messagebox.askyesno(
            "h5py is missing",
            f"{ns.H5PY_PROBLEM}" + chr(10) * 2 + "Without it, NeuroInfo case files (.h5) cannot be read, so the alignment of a "
            "NeuroInfo stack cannot be recovered. Everything else works." + chr(10) * 2 + "Continue anyway?",
            icon="warning", parent=root)
    finally:
        root.destroy()


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    tk_windows.start()            # (before any thread: a closed window must be freed on this one)
    try:        # (the monitor its windows were last on, if it is still there as it was: they open there)
        import screen_area
        screen_area.restore_monitor(MONITOR_NAME)
    except Exception:
        pass
    if not warn_if_h5py_missing():
        return
    if argv and argv[0].lower().endswith(".xlef"):   # a Leica project (Explorer's Open with): steps 1-3, its images chosen as in Add images
        detect_and_align(add=argv[0])
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(0)
    if argv:                                  # another file named: straight to the alignment tool
        run_aligner(path=argv[0])
        return
    while True:                               # (the start window comes back whenever a tool is closed)
        what = choose()
        if what == "align":
            run_aligner(open_dialog=True, back_to_start=True)
        elif what == "detect":
            detect_and_align()
        elif what == "atlas":
            import atlas_step5
            atlas_step5.run_standalone()
        else:
            break
    sys.stdout.flush()                        # (leave at once: background threads may be mid-task)
    sys.stderr.flush()
    os._exit(0)


if __name__ == "__main__":
    try:      # (its own icon and taskbar button: app_identity.py is in src, above this folder; not in the packaged .exe)
        src = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        if src not in sys.path:
            sys.path.append(src)                # (after this folder: its modules come first)
        from app_identity import use_app_identity
        use_app_identity("section_assembler")
        import previous_install             # (installed from a new folder: offer to bring over the earlier copy's settings and files)
        previous_install.offer("section_assembler")
    except ImportError:
        pass
    main()

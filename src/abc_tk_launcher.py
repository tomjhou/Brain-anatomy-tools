"""A Tk version of the atlas browser's launch screen: the output folder, then one of "Choose ROI(s) for project", "Load
saved ROI project" or "Open 3D Viewer". Which cells to analyze (Neurons, Non-neurons or All cells) is asked later, by
choose_run_options(), once the sections and ROIs are confirmed. It is a function of the same shape as the matplotlib one (prompt_startup_panel in
ABC_atlas_browser.py): the browser passes in the few of its own functions it needs (recent folders, the check of a run folder, the 3D
viewer launcher, the settings window), so this file has no start-up side effects of its own.

    outcome = prompt_startup_panel_tk(out_folder, abc_cache, helpers)

`outcome` is (action, cell_type_selection, load_folder, out_folder) with action 'new_run', 'load_existing', 'own_dataset', 'sequencing' (load_folder is then its key in
abc_tk_sequencing.DATASETS) or 'all_neurons' (make
the "All neurons" project: every neuron, every section, with no UMAP, or with cell type 'All' the "All cells" project, every cell; an existing one
comes back with its folder as load_folder), or None if the window was closed or Exit was clicked. The cell type is None for a new run (not chosen
yet), 'Neurons' or 'All' for 'all_neurons', and unused for an existing one (the run says which it is).
"""
import contextlib
import gc
import os
import screen_area
import queue
import sys
import subprocess
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from modal_window import hold_input, input_holder

CELL_TYPES = (("Neurons", "Neurons"), ("NonNeurons", "Non-neurons"), ("All", "All cells"))      # (value, the words on the screen)
ACCENT = "#1f5fa8"
RECOVERABLE = {"ROI coordinates", "Processed AnnData"}      # (cached files of a run that can be made again: not required to load it)


SUBSAMPLE_CAPS = (("200,000 cells (recommended)", 200_000), ("No limit: every cell", None))
ALL_NEURONS_LABEL = "All neurons"         # "Browse All Neurons": every neuron of every section, without a UMAP (a project of seconds), saved as ALL_NEURONS_FOLDER
ALL_NEURONS_FOLDER = "browse_neurons_allsections_All-neurons"        # (the name a project of Neurons / all sections / this label, without a UMAP, gets)
ALL_CELLS_LABEL = "All cells"             # "Browse All Cells": the same, every cell (neurons and non-neurons), saved as ALL_CELLS_FOLDER
ALL_CELLS_FOLDER = "browse_all-cells_allsections_All-cells"
BROWSE_ALL = {"Neurons": (ALL_NEURONS_LABEL, ALL_NEURONS_FOLDER), "All": (ALL_CELLS_LABEL, ALL_CELLS_FOLDER)}   # (cell type: its label and folder)
LARGE_PROJECT_CELLS = 200_000          # a selection of more cells than this is a "large project": the dialog asks how to handle it


def bring_to_front(root):
    """Puts a window that is just opening in front of the others, with the keyboard focus. Windows won't let a program take the foreground
    unless the user's last click or key was in it, and the browser takes a while to start (time enough to click somewhere else), so
    without this its first window can open behind the others, with only its taskbar button flashing. Being "always on top" is allowed
    anyway: on for a moment brings the window in front, then off again (else it would stay above everything, even its own file dialogs)."""
    def front():
        root.attributes("-topmost", True)
        root.lift()
        root.focus_force()
        root.after(400, lambda: root.winfo_exists() and root.attributes("-topmost", False))
    root.after(50, front)                  # (once the window is on screen)


def choose_run_options(current="Neurons", counts=None, folder_for=None, whole_brain=False, count_state=None):
    """The one window between confirming the sections and ROIs and the long analysis that follows, so that the analysis then runs without
    asking anything more: which cells to analyze, whether to make a UMAP at all (not making one, the default for a large project, takes seconds,
    whatever the cells), how to handle a large project that is to have one (a selection of more than LARGE_PROJECT_CELLS cells: use a random subset, or
    all), the project name that is added to the folder name, and whether to make the optional subclass / supertype plots.
    `counts`: {"Neurons": n, "NonNeurons": n, "All": n}, the cells in the selection, if known (they are shown, and the large-project question
    is asked only when the chosen kind has more than LARGE_PROJECT_CELLS; if not known it is always asked).
    Returns a dict {"cell_type": "Neurons" | "NonNeurons" | "All", "make_umap": bool, "cap": the most cells to use in the UMAP, or None for no limit
    (always None without a UMAP), "label": the project name (may be empty), "optional_plots": bool}, or None if cancelled.
    `count_state`: {"done": bool, "counts": {...} or None, "error": exception or None}, filled in by a thread that is counting the cells now: the
    window opens at once, shows "counting..." for the numbers, keeps Continue off, and fills the numbers in (and settles the large-project question)
    when the counting is done. The caller's `folder_for` may read the same dict.
    `whole_brain`: no sections or ROIs were picked, so every section is used: the window says so (it is the question that used to be asked at the console).
    `folder_for(cell_type, project_name, cap, make_umap)`, if given, returns the path of the project's folder for those choices (`cap`: the most
    cells to use, None for no limit): it is shown, read-only, under the project name, and follows the choices as they are made."""
    root = tk.Tk()
    root.title("Analysis options")
    root.resizable(False, False)
    cell_type = tk.StringVar(root, current)
    cap_choice = tk.StringVar(root, SUBSAMPLE_CAPS[0][0])
    custom_cap = tk.StringVar(root, "")
    label = tk.StringVar(root, "")
    optional = tk.BooleanVar(root, False)
    skip_umap = tk.BooleanVar(root, False)                        # (set from the number of cells when it is known: see sync_skip)
    skip_touched = {"yes": False}                                 # (the box was ticked or unticked by hand: it is no longer set from the number of cells)
    answer = {"value": None}
    f = ttk.Frame(root, padding=22)
    f.pack()

    ttk.Label(f, text="Which cells do you want to analyze?", font=("Segoe UI", 12, "bold")).pack(anchor="w")
    ttk.Label(f, text="The cells of this kind in the sections and ROIs you chose are shown in the section maps, and made into a UMAP unless you skip it.",
              foreground="gray30", wraplength=400, justify=tk.LEFT).pack(anchor="w", pady=(2, 4))
    if whole_brain:                                               # (nothing was picked: this stands in for a question, which Cancel answers with no)
        ttk.Label(f, text="Whole brain: no sections or ROIs were picked, so every section is used. Cancel returns to the start screen.",
                  foreground="#a05000", font=("Segoe UI", 10, "bold"), wraplength=400, justify=tk.LEFT).pack(anchor="w", pady=(2, 6))
    known = {"counts": counts, "pending": count_state is not None and not count_state["done"]}          # (what is known about the selection's cells now)
    kind_buttons = {}

    def kind_text(value, text):
        if known["pending"]:
            return f"{text}  (counting...)"
        c = known["counts"]
        return text if not c or c.get(value) is None else f"{text}  ({c[value]:,} cells)"

    for value, text in CELL_TYPES:
        kind_buttons[value] = ttk.Radiobutton(f, text=kind_text(value, text), value=value, variable=cell_type)
        kind_buttons[value].pack(anchor="w", pady=(3, 0))

    ttk.Label(f, text="UMAP", font=("Segoe UI", 12, "bold")).pack(anchor="w", pady=(16, 0))
    skip_box = ttk.Checkbutton(f, text="Skip the UMAP (the default for a large project)", variable=skip_umap,
                               command=lambda: (skip_touched.update(yes=True), show_large(), show_folder()))
    skip_box.pack(anchor="w", pady=(3, 0))
    ttk.Label(f, text="Without a UMAP the project opens in seconds, however many cells it has, and shows every cell of the selection in the section "
                      "maps. Gene expression is read from the atlas as it is wanted. There is then no UMAP to show, and no Leiden clusters; a UMAP "
                      "cannot be added to the project later.", foreground="gray30", wraplength=400, justify=tk.LEFT).pack(anchor="w", pady=(2, 0))

    slot = ttk.Frame(f)                                           # (where the large-project question goes: always there, greyed until it applies: see show_large)
    slot.pack(anchor="w")
    large = ttk.Frame(slot)
    large.pack(anchor="w")
    large_widgets = []
    ttk.Label(large, text="How to handle large projects (with a UMAP)", font=("Segoe UI", 12, "bold")).pack(anchor="w", pady=(16, 0))
    large_text = tk.StringVar(large, "")
    ttk.Label(large, textvariable=large_text, foreground="gray30", wraplength=400, justify=tk.LEFT).pack(anchor="w", pady=(2, 4))
    first_text, last_text = SUBSAMPLE_CAPS[0][0], SUBSAMPLE_CAPS[-1][0]            # (the recommended number, then a number of your own, then no limit)
    b = ttk.Radiobutton(large, text=first_text, value=first_text, variable=cap_choice)
    b.pack(anchor="w", pady=(3, 0))
    large_widgets.append(b)
    custom_row = ttk.Frame(large)
    custom_row.pack(anchor="w", pady=(3, 0))
    b = ttk.Radiobutton(custom_row, text="At most", value="custom", variable=cap_choice)
    b.pack(side=tk.LEFT)
    large_widgets.append(b)
    custom_entry = ttk.Entry(custom_row, textvariable=custom_cap, width=10)
    custom_entry.pack(side=tk.LEFT, padx=(6, 6))
    large_widgets.append(custom_entry)
    ttk.Label(custom_row, text="cells (randomly chosen)").pack(side=tk.LEFT)
    custom_cap.trace_add("write", lambda *args: cap_choice.set("custom") if custom_cap.get() else None)         # (typing a number picks "At most")
    b = ttk.Radiobutton(large, text=last_text, value=last_text, variable=cap_choice)
    b.pack(anchor="w", pady=(3, 0))
    large_widgets.append(b)

    ttk.Label(f, text="Project name (optional)", font=("Segoe UI", 12, "bold")).pack(anchor="w", pady=(16, 0))
    ttk.Label(f, text="Added to the end of the project's folder name, to remember what it is, e.g. RMTg-VTA.", foreground="gray30",
              wraplength=400, justify=tk.LEFT).pack(anchor="w", pady=(2, 4))
    ttk.Entry(f, textvariable=label, width=44).pack(anchor="w")
    if folder_for is not None:
        ttk.Label(f, text="The project will be saved in this folder:", foreground="gray30").pack(anchor="w", pady=(10, 2))
        folder_text = tk.StringVar(f, "")
        ttk.Entry(f, textvariable=folder_text, width=70, state="readonly").pack(anchor="w", fill=tk.X)

    optional_box = ttk.Checkbutton(f, text="Also make optional subclass / supertype UMAP plots and spatial maps (may be very time consuming)",
                                   variable=optional)
    optional_box.pack(anchor="w", pady=(16, 0))

    row = ttk.Frame(f)
    row.pack(fill=tk.X, pady=(18, 0))

    def count_of_kind():
        c = known["counts"]
        return c.get(cell_type.get()) if c else None

    def is_large():
        """Whether the large-project question applies: when the number of cells is not known (the count failed), it is asked regardless. While the
        count is still going, it does not apply yet (Continue is off until it is done)."""
        if known["pending"]:
            return False
        n = count_of_kind()
        return n is None or n > LARGE_PROJECT_CELLS

    def sync_skip(*args):
        """Until the box has been ticked or unticked by hand, it follows the selection: ticked for a large one (the default), not for one a UMAP is
        quick for."""
        if not skip_touched["yes"] and not known["pending"]:
            skip_umap.set(is_large())

    def show_large(*args):
        """The large-project block is always there (so that nothing moves when the count arrives): greyed while counting, when the selection is
        small, and while the UMAP is skipped; active when it is large and a UMAP is made."""
        sync_skip()
        optional_box.state(["disabled"] if skip_umap.get() else ["!disabled"])
        if skip_umap.get():
            large_text.set("No limit is needed without a UMAP: every cell of the selection is shown.")
            for w in large_widgets:
                w.state(["disabled"])
            return
        if known["pending"]:
            large_text.set("Counting the cells in your selection...")
        elif is_large():
            n = count_of_kind()
            large_text.set((f"This selection has {n:,} cells. " if n is not None else "") +
                           "A UMAP of that many cells takes a very long time. Use a pseudorandom subset of this size (the same cells each time), or all of them:")
        else:
            large_text.set(f"This selection has {count_of_kind():,} cells, so there is no need to limit it (that is asked for more than "
                           f"{LARGE_PROJECT_CELLS:,}).")
        for w in large_widgets:
            w.state(["!disabled"] if is_large() else ["disabled"])

    def chosen_cap(complain=False):
        """The most cells the choices allow (None: no limit); LARGE_PROJECT_CELLS for a selection that is not large (it is not limited by it).
        With a custom number that is not a number: None if not complaining, else the complaint and 0. Without a UMAP there is no limit: None."""
        if skip_umap.get():
            return None
        if not is_large():
            return LARGE_PROJECT_CELLS
        cap = dict(SUBSAMPLE_CAPS).get(cap_choice.get(), "custom")
        if cap == "custom":
            try:
                cap = int(custom_cap.get().replace(",", "").strip())
                if cap < 1:
                    raise ValueError
            except ValueError:
                if complain:
                    messagebox.showerror("How to handle large projects", "Enter a whole number of cells, or pick one of the other choices.", parent=root)
                    return 0
                return "unknown"
        return cap

    def show_folder(*args):
        if folder_for is None:
            return
        cap = chosen_cap()
        folder_text.set(str(folder_for(cell_type.get(), label.get().strip(), LARGE_PROJECT_CELLS if cap == "unknown" else cap, not skip_umap.get())))

    def done(ok):
        if not ok:
            answer["value"] = None
            root.destroy()
            return
        if known["pending"]:                                          # (the count is not done: Continue is off, and so is Enter)
            return
        cap = chosen_cap(complain=True)
        if cap == 0:
            return
        answer["value"] = {"cell_type": cell_type.get(), "make_umap": not skip_umap.get(), "cap": cap, "label": label.get().strip(),
                           "optional_plots": bool(optional.get()) and not skip_umap.get()}
        root.destroy()

    ok_button = ttk.Button(row, text="Continue", command=lambda: done(True))
    ok_button.pack(side=tk.RIGHT)
    if known["pending"]:
        ok_button.state(["disabled"])

    def counted():
        """The counting is done (or failed): the numbers, the large-project block and the folder follow, and Continue is on."""
        known["pending"] = False
        known["counts"] = None if count_state["error"] is not None else count_state["counts"]
        for value, text in CELL_TYPES:
            kind_buttons[value].config(text=kind_text(value, text))
        show_large()
        show_folder()
        ok_button.state(["!disabled"])

    def watch_count():
        if not count_state["done"]:
            root.after(100, watch_count)
            return
        try:
            counted()
        except tk.TclError:                                           # (the window was closed meanwhile)
            pass

    ttk.Button(row, text="Cancel", command=lambda: done(False)).pack(side=tk.RIGHT, padx=(0, 8))
    root.bind("<Return>", lambda e: done(True))
    root.bind("<Escape>", lambda e: done(False))
    root.protocol("WM_DELETE_WINDOW", lambda: done(False))
    cell_type.trace_add("write", show_large)
    for var in (cell_type, label, cap_choice, custom_cap, skip_umap):
        var.trace_add("write", show_folder)
    show_folder()
    root.update_idletasks()
    show_large()
    root.update_idletasks()
    if known["pending"]:
        watch_count()
    screen_area.center_on_home(root, vertical=0.25)
    root.attributes("-topmost", True)
    ok_button.focus_force()
    root.mainloop()
    return answer["value"]


SUBSET_PREFIX = "subset_"          # the subfolders Analyze subset makes in a run (abc_tk_subset.py), each a run of its own
SCAN_THREADS = 8                   # how many folders are looked into at once
MAX_SUBSET_DEPTH = 8               # how many levels of subsets inside subsets the list follows
ROI_FILE = "roi_coords.csv"          # the ROIs a run was made from: a folder with this but no RUN_FILE is a run that stopped before its UMAP was made
RUN_FILE = "umap_coords.csv"        # the one file a run needs (see required_cached_run_files in ABC_atlas_browser.py): a folder with it is a run


# While a folder is scanned for projects (on threads: see scan_runs), Python's automatic collector is kept off. Left on, a collection can start on a
# scan thread, which allocates a great deal, and free Tk objects of the windows there: Tcl then ends the program (Windows fatal exception 0x80000003;
# it happened with a big output folder of many other folders, 2026-12-27). It is switched off and back on only on the main thread, after the
# collector has run there; the scans count themselves out (scan_finished) as they end, whichever thread they are on.
_SCANS = {"running": 0, "paused": False}
_SCAN_LOCK = threading.Lock()


def pause_collector():
    """Main thread, before a scan's thread starts."""
    with _SCAN_LOCK:
        if _SCANS["running"] == 0 and gc.isenabled():
            gc.collect()
            gc.disable()
            _SCANS["paused"] = True
        _SCANS["running"] += 1


def scan_finished():
    """The scan's thread, as it ends."""
    with _SCAN_LOCK:
        _SCANS["running"] -= 1


def resume_collector():
    """Main thread: the collector back on once no scan is running. True if it is on (or was never paused)."""
    with _SCAN_LOCK:
        if _SCANS["paused"] and _SCANS["running"] <= 0:
            gc.enable()
            _SCANS["paused"] = False
        return not _SCANS["paused"]


def resume_collector_later(widget):
    """Main thread: resume_collector now, or every 200 ms (on `widget`'s Tk) until the scans still running have ended."""
    if resume_collector():
        return
    try:
        widget.after(200, lambda: resume_collector_later(widget))
    except tk.TclError:
        pass


def scan_runs(folder, found=None, stopped=lambda: False):
    """The saved runs in `folder`: [(name, path, opened: when it was last opened, or else saved, depth, parent, complete, brain: the atlas brain it
    was made from, a key of abc_core.DATASETS, or None if that can't be told)], the most recent first. A
    run counts as opened when it was made (the time umap_coords.csv was written) and each time it is opened after that (see abc_core.record_run_opened).
    A subfolder without umap_coords.csv is not a run (the folder of old outputs, say) and is left out. Slow on a network drive: call it from a thread.
    `found(runs, done, total)`, if given, is called (on this thread) with each folder's runs as they are known, in the order of the folders' names, the
    first time with none, once `folder` itself has been read. `stopped()`: whether to give up. Raises OSError if `folder` can't be read."""
    import abc_core
    from concurrent.futures import ThreadPoolExecutor
    opened = abc_core.run_opened_times()
    with os.scandir(folder) as entries:
        folders = sorted((e for e in entries if e.is_dir()), key=lambda e: e.name.casefold())
    if found is not None:
        found([], 0, len(folders))
    runs = []

    def look(e):
        return [] if stopped() else _runs_of(e.name, e.path, opened, abc_core)
    with ThreadPoolExecutor(SCAN_THREADS) as pool:              # (nearly all of the time is waiting for the drive)
        for done, some in enumerate(pool.map(look, folders), 1):
            if stopped():
                break
            runs.extend(some)
            if found is not None:
                found(some, done, len(folders))
    runs.sort(key=lambda r: r[2], reverse=True)
    return runs


def _brain_of(path):
    """The atlas brain a project was made from (see abc_project.dataset_of), or None if it can't be read."""
    import abc_project
    try:
        return abc_project.dataset_of(path)
    except Exception:
        return None


def _runs_of(name, path, opened, abc_core, depth=0, parent=None, brain=None):
    """The run in the folder `path`, followed by its subsets (Analyze subset in the viewer), kept in subfolders of it, and theirs in turn, as scan_runs
    lists them; [] if it is not a run. The folder is listed once and everything read from that: each further question is a round trip to a network drive."""
    import abc_project
    try:
        with os.scandir(path) as entries:
            inside = {os.path.normcase(e.name): e for e in entries}
    except OSError:
        return []

    def saved(file):
        """When the file of that name was written, or None if there is none."""
        e = inside.get(os.path.normcase(file))
        try:
            return e.stat().st_mtime if e is not None else None
        except OSError:
            return None
    when = lambda t: max(t, opened.get(abc_core._run_key(path), 0.0))
    made = saved(RUN_FILE)
    if made is not None:
        if depth == 0:
            brain = _brain_of(path)                     # (a subset is of its project's brain)
        runs = [(name, Path(path), when(made), depth, parent, True, brain)]
        if depth < MAX_SUBSET_DEPTH:
            for e in inside.values():
                if e.name.startswith(SUBSET_PREFIX) and e.is_dir():
                    runs += _runs_of(e.name, e.path, opened, abc_core, depth + 1, Path(path), brain)
        return runs
    if depth:
        return []
    # A project made without a UMAP: its project file says so, and it is a finished project.
    project = saved(abc_project.PROJECT_FILE)
    if project is not None and not abc_project.has_umap(path):
        return [(name, Path(path), when(project), 0, None, True, _brain_of(path))]
    # No UMAP: a run that stopped before it was made. If it saved its ROIs it is listed, as unfinished, to be finished from them.
    rois = saved(ROI_FILE) if name.startswith("umap_") else None
    return [(name, Path(path), rois, 0, None, False, _brain_of(path))] if rois is not None else []


def recent_folders(helpers, current):
    """The folders for a dropdown: the ones used before, the latest first, with `current` in front if it is not among them."""
    norm = lambda p: os.path.normcase(os.path.abspath(os.path.expanduser(p)))
    items = [str(p) for p in helpers.get("load_recent_output_folders", list)()]
    if current and norm(current) not in {norm(p) for p in items}:
        items = [current] + items
    return items


FILE_MANAGER = "Finder" if sys.platform == "darwin" else ("File Explorer" if sys.platform.startswith("win") else "the file manager")


def open_in_file_manager(folder, parent=None):
    """`folder` in Windows File Explorer (Finder on a Mac, the file manager on Linux). Says so if it isn't there."""
    path = Path(os.path.expanduser(str(folder).strip().strip('"')))
    if not path.is_dir():
        messagebox.showinfo("Open folder", f"This folder doesn't exist (yet):\n\n{path}", parent=parent)
        return
    try:
        if sys.platform.startswith("win"):
            os.startfile(str(path))
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(path)])
        else:
            subprocess.Popen(["xdg-open", str(path)])
    except OSError as e:
        messagebox.showerror("Open folder", f"Could not open {path}:\n\n{e}", parent=parent)


def add_open_folder_menu(box):
    """A right-click menu on a combobox of folders, in its box and on each line of its dropdown list: "Open in File Explorer" (Finder on a Mac) for the
    folder clicked. On a line of the list, the list stays open under the menu, with that line marked (it closes once the folder is opened)."""
    menu = tk.Menu(box, tearoff=False)
    target = [None, False]                                   # (the folder, and whether it was clicked in the dropdown list)

    def open_it():
        folder, from_list = target
        if from_list:
            try:
                box.tk.call("ttk::combobox::Unpost", str(box))
            except tk.TclError:
                pass
        if folder:
            open_in_file_manager(folder, box.winfo_toplevel())

    menu.add_command(label=f"Open in {FILE_MANAGER}", command=open_it)
    buttons = ("<Button-2>", "<Control-Button-1>") if sys.platform == "darwin" else ("<Button-3>",)

    def show(folder, x, y):
        target[0], target[1] = folder, False
        menu.tk_popup(x, y)

    for b in buttons:
        box.bind(b, lambda e: show(box.get(), e.x_root, e.y_root))
    # (the dropdown list: Tk's own listbox inside the combobox's popdown window. Tk closes the list when it loses the focus, as it does to the menu, so
    # that is held off while the menu is up, and the focus and the list's hold on the mouse are given back when the menu goes.)
    try:
        popdown = box.tk.call("ttk::combobox::PopdownWindow", str(box))
    except tk.TclError:
        return
    listbox = f"{popdown}.f.l"
    flag = f"::abc_folder_menu_{abs(hash(str(box)))}"
    box.tk.call("set", flag, 0)
    box.tk.call("bind", listbox, "<FocusOut>", f"if {{[set {flag}]}} break")

    def menu_gone(*_args):
        if not int(box.tk.call("set", flag)):
            return
        box.tk.call("set", flag, 0)
        try:
            if int(box.tk.call("winfo", "ismapped", popdown)):
                box.tk.call("focus", listbox)
                box.tk.call("grab", "set", popdown)
        except tk.TclError:
            pass

    native = box.tk.call("tk", "windowingsystem") == "win32"      # (Windows: tk_popup waits until the menu is closed; elsewhere it returns at once)
    if not native:
        menu.bind("<Unmap>", lambda e: box.after_idle(menu_gone))

    def on_list(y, x_root, y_root):
        try:
            index = int(box.tk.call(listbox, "nearest", int(y)))
            folder = box.tk.call(listbox, "get", index)
            box.tk.call(listbox, "selection", "clear", 0, "end")
            box.tk.call(listbox, "selection", "set", index)
            box.tk.call(listbox, "activate", index)
        except (tk.TclError, ValueError):
            return
        if not folder:
            return
        target[0], target[1] = str(folder), True
        box.tk.call("set", flag, 1)
        try:
            menu.tk_popup(int(x_root), int(y_root))
        finally:
            if native:
                box.after_idle(menu_gone)
    command = box.register(on_list)
    for b in buttons:
        box.tk.call("bind", listbox, b, f"{command} %y %X %Y; break")

MAIN_BUTTON_OUTLINE = "#2e9e46"           # the launch screen's Browse All Neurons: green round it, the button most want first
MORE_DATASETS = "More datasets (not usable yet)…"          # the last line of the launch screen's Brain dropdown


def show_more_datasets(root):
    """The Brain dropdown's last line: the atlas's datasets that the browser cannot open yet, so that it is known what else there is. A double-click (or the
    button) opens the Allen's page about the chosen one in the web browser."""
    import tkinter.font as tkfont
    import webbrowser
    import abc_core
    old = getattr(root, "more_datasets", None)
    if old is not None and old.winfo_exists():
        old.destroy()
    top = root.more_datasets = tk.Toplevel(root)
    top.withdraw()                                                  # (until it is in its place)
    top.title("More datasets in the ABC atlas")
    top.transient(root)
    body = ttk.Frame(top, padding=14)
    body.pack(fill=tk.BOTH, expand=True)
    ttk.Label(body, text="These are also in the Allen Brain Cell atlas, but this browser can't open them yet.", font=("Segoe UI", 11)).pack(anchor="w", pady=(0, 8))
    foot = ttk.Frame(body)                                          # (packed before the list, so that a small screen shortens the list and not these)
    foot.pack(side=tk.BOTTOM, fill=tk.X, pady=(10, 0))
    frame = ttk.Frame(body)
    frame.pack(fill=tk.BOTH, expand=True)
    font, bold = tkfont.nametofont("TkDefaultFont", root=root), tkfont.Font(root=root, font=("Segoe UI", 9, "bold"))
    line = font.metrics("linespace") + 8
    ttk.Style(top).configure("More.Treeview", rowheight=line)
    heads = ("Dataset", "Species", "What it covers", "Cells", "Genes", "Donors", "Sections", "Download")
    rows, pages = [], {}
    for group, meaning, items in abc_core.OTHER_DATASETS:
        rows.append((group, ("", meaning, "", "", "", "", ""), None))
        for name, species, part, cells, genes, donors, gb, page in items:
            donors, _slash, sections = (p.strip() for p in donors.partition("/"))
            rows.append((name, (species, part, f"{cells:,}" if cells else "", f"{genes:,}" if genes else "", donors, sections, f"{gb:.1f} GB"), page))
    tree = top.tree = ttk.Treeview(frame, columns=heads[1:], show="tree headings", selectmode="browse", style="More.Treeview", height=len(rows))
    room = font.measure("0") * 3
    for i, head in enumerate(heads):
        texts = [(r[0] if i == 0 else r[1][i - 1], font if r[2] else bold) for r in rows]
        width = max([f.measure(t) for t, f in texts] + [bold.measure(head)]) + room + (2 * line if i == 0 else 0)          # (the first: indented under its group)
        right = i >= 3
        tree.heading(f"#{i}", text=head, anchor="e" if right else "w")
        tree.column(f"#{i}", width=width, minwidth=40, stretch=i == 2, anchor="e" if right else "w")
    tree.tag_configure("group", font=bold, background="#ececec")
    parent = ""
    for name, values, page in rows:
        if page is None:
            parent = tree.insert("", "end", text=name, values=values, open=True, tags=("group",))
        else:
            pages[tree.insert(parent, "end", text=name, values=values)] = page
    scroll = ttk.Scrollbar(frame, orient=tk.VERTICAL, command=tree.yview)
    tree.configure(yscrollcommand=scroll.set)
    scroll.pack(side=tk.RIGHT, fill=tk.Y)
    tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

    def open_page(event=None):
        chosen = tree.selection()
        if chosen and chosen[0] in pages:
            webbrowser.open(abc_core.ATLAS_PAGES + pages[chosen[0]] + ".html")

    about = top.about = ttk.Button(foot, text="About this dataset (web page)", command=open_page, state="disabled")
    about.pack(side=tk.LEFT)
    ttk.Button(foot, text="Close", command=top.destroy).pack(side=tk.RIGHT)
    tree.bind("<<TreeviewSelect>>", lambda e: about.configure(state="normal" if tree.selection() and tree.selection()[0] in pages else "disabled"))
    tree.bind("<Double-Button-1>", lambda e: open_page() if tree.identify_row(e.y) in pages else None)
    top.bind("<Escape>", lambda e: top.destroy())
    top.update_idletasks()
    left, up, right, down = screen_area.work_area_at(root, root.winfo_rootx() + root.winfo_width() // 2, root.winfo_rooty() + root.winfo_height() // 2)
    w, h = min(top.winfo_reqwidth(), right - left - 40), min(top.winfo_reqheight(), down - up - 80)
    x = max(left, min(root.winfo_rootx() + (root.winfo_width() - w) // 2, right - w - 16))
    y = max(up, min(root.winfo_rooty() + (root.winfo_height() - h) // 2, down - h - 50))          # (50: the title bar)
    top.geometry(f"{w}x{h}+{x}+{y}")
    top.minsize(min(w, 600), min(h, 300))
    top.deiconify()
    tree.focus_set()


def dataset_on_disk(abc_cache, ds):
    """Whether the brain's cell table and raw counts are on this computer: "Yes", "No", or None if that can't be told (no atlas cache yet)."""
    import abc_core
    if abc_cache is None:
        return None
    try:
        files = ((ds.directory, "cell_metadata_with_cluster_annotation", "metadata"), (ds.directory, ds.raw_file, "data"))
        return "No" if abc_core.ccf_files_missing(abc_cache, files) else "Yes"
    except Exception:
        return None


def show_dataset_info(root, chosen, abc_cache):
    """The launch screen's Dataset info: a table that compares the atlas brains side by side, the `chosen` one's column shaded. One window at a time (a
    second click makes it again, for the brain chosen by then)."""
    import abc_core
    old = getattr(root, "dataset_info", None)
    if old is not None and old.winfo_exists():
        old.destroy()
    top = root.dataset_info = tk.Toplevel(root)
    top.withdraw()                                                  # (until it is in its place)
    top.title("Dataset info")
    top.transient(root)
    top.resizable(False, False)
    body = ttk.Frame(top, padding=14)
    body.pack(fill=tk.BOTH, expand=True)
    table = tk.Frame(body, bg="#c8c8c8")                            # (what shows between the cells: the table's lines)
    table.pack()
    brains = list(abc_core.DATASETS.values())
    import abc_tk_sequencing
    extra = list(abc_tk_sequencing.DATASETS.values())               # (after the brains, a column each: they are not brains with sections, but in the dropdown too)
    rows = [("", tuple(d.title.split(" (")[0] for d in brains) + tuple(d.short for d in extra))]
    rows += [(what, tuple(values) + tuple(d.facts.get(what, "—") for d in extra)) for what, values in abc_core.DATASET_FACTS]
    here = tuple(dataset_on_disk(abc_cache, d) for d in brains) + tuple("Yes" if abc_tk_sequencing.prepared_raw(d) else "No" for d in extra)
    keys = [d.directory for d in brains] + [d.key for d in extra]
    if all(here):
        rows.append(("On this computer", here))
    for r, (what, values) in enumerate(rows):
        for c, text in enumerate((what,) + tuple(values)):
            if c and "\n" in text:                   # (several options in one cell: each begins with a bullet, so it stands apart from a wrapped line)
                text = "\n".join("• " + line for line in text.split("\n"))
            bold = r == 0 or c == 0
            bg = "#dce9f7" if c and keys[c - 1] == chosen else "#ececec" if bold else "white"
            tk.Label(table, text=text, bg=bg, fg="black", anchor="w", justify=tk.LEFT, padx=10, pady=4, wraplength=0 if c == 0 else 260,
                     font=("Segoe UI", 10, "bold" if bold else "normal")).grid(row=r, column=c, sticky="nsew", padx=(0 if c == 0 else 1, 0), pady=(0 if r == 0 else 1, 0))
    ttk.Label(body, text="In the Zhuang brains, cells without a cell type have no position either, so they are not shown.\nThe per-cell medians are of a sample of the cells with a type.\n"
                         "The Macosko midbrain has the atlas's newer cell types, with other numbers: the midbrain dopamine subclass is 247 there, not 215.",
              foreground="gray30").pack(anchor="w", pady=(10, 0))
    close = ttk.Button(body, text="Close", command=top.destroy)
    close.pack(anchor="e", pady=(10, 0))
    top.bind("<Escape>", lambda e: top.destroy())
    top.bind("<Return>", lambda e: top.destroy())
    screen_area.center_over(top, root)
    top.deiconify()
    close.focus_set()


class SimpleTip:
    """A hint that shows when the pointer rests on `widget` and goes when it leaves."""

    def __init__(self, widget, text, delay_ms=400, wrap=360):
        self.widget, self.text, self.delay, self.wrap = widget, text, delay_ms, wrap
        self.tip, self.job = None, None
        widget.bind("<Enter>", self.enter, add="+")
        widget.bind("<Leave>", self.leave, add="+")
        widget.bind("<ButtonPress>", self.leave, add="+")

    def enter(self, _e=None):
        self.cancel()
        self.job = self.widget.after(self.delay, self.show)

    def cancel(self):
        if self.job is not None:
            self.widget.after_cancel(self.job)
            self.job = None

    def show(self):
        self.job = None
        if self.tip is not None or not self.widget.winfo_exists():
            return
        self.tip = tk.Toplevel(self.widget)
        self.tip.wm_overrideredirect(True)
        tk.Label(self.tip, text=self.text, background="#ffffe0", relief="solid", borderwidth=1, wraplength=self.wrap, justify=tk.LEFT,
                 padx=6, pady=4).pack()
        x = self.widget.winfo_rootx()
        y = self.widget.winfo_rooty() + self.widget.winfo_height() + 4
        self.tip.wm_geometry(f"+{x}+{y}")

    def leave(self, _e=None):
        self.cancel()
        if self.tip is not None:
            self.tip.destroy()
            self.tip = None


class RunPicker:
    """A list of the saved runs in a folder, by name to start with (a click on the Run or the Saved heading sorts by that, and again the other way
    round): click one to highlight it (the one opened most recently starts highlighted), then OK (or Enter, or a double-click) to take it; Cancel (or Escape)
    to go back. Browse... picks a run folder from anywhere else with the system's dialog. A box above the list
    narrows it to the names that hold what is typed. The dropdown at the top lists the folders used before (Other folder... adds one), and
    choosing one lists the runs in it instead, and is remembered at once, whether or not a run is then opened. `result` is the chosen run's folder
    (a Path), or None; `opened_folder` is the last folder that could be listed (one on a drive that is not connected doesn't count).
    `brain`: the atlas brain chosen on the launch screen (a key of abc_core.DATASETS): only its projects are listed, unless "Show all projects" is ticked
    (None: every project)."""

    def __init__(self, parent, folder, helpers=None, brain=None):
        self.result = None
        self.brain = brain
        self.folder = self.opened_folder = Path(folder)
        self.helpers = helpers or {}
        self.scanned = False                  # the folders have been looked into
        self.runs = []
        self.shown = []                       # the runs in the list now (the ones that match the filter)
        self.top = top = tk.Toplevel(parent)
        top.title("Load an existing run")
        top.geometry(f"{min(1300, top.winfo_screenwidth() - 80)}x{min(760, top.winfo_screenheight() - 120)}")
        top.minsize(640, 300)
        self.sort = ("name", False)           # (the heading sorted by, and whether it runs downward)
        body = ttk.Frame(top, padding=12)
        body.pack(fill=tk.BOTH, expand=True)
        row = ttk.Frame(body)
        row.pack(fill=tk.X)
        ttk.Label(row, text="Saved runs in:", font=("Segoe UI", 11)).pack(side=tk.LEFT)
        ttk.Button(row, text="Other folder…", command=self.other_folder).pack(side=tk.RIGHT, padx=(8, 0))
        self.var_folder = tk.StringVar(top, str(self.folder))
        self.folder_box = ttk.Combobox(row, textvariable=self.var_folder, state="readonly", values=recent_folders(self.helpers, str(self.folder)))
        self.folder_box.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(6, 0))
        self.folder_box.bind("<<ComboboxSelected>>", self.folder_picked)
        for wheel in ("<MouseWheel>", "<Button-4>", "<Button-5>"):         # (the wheel over the box would switch folders by accident)
            self.folder_box.bind(wheel, lambda e: "break")
        row = ttk.Frame(body)
        row.pack(fill=tk.X, pady=(8, 6))
        ttk.Label(row, text="Filter:").pack(side=tk.LEFT)
        self.var_filter = tk.StringVar(top, "")
        entry = ttk.Entry(row, textvariable=self.var_filter)
        entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(6, 0))
        self.var_filter.trace_add("write", lambda *a: self.fill())
        self.var_all = tk.BooleanVar(top, brain is None)
        import abc_core
        brain_name = abc_core.DATASETS[brain].title.split(" (")[0] if brain in abc_core.DATASETS else "the chosen brain"
        self.brain_name = brain_name
        box = ttk.Checkbutton(row, text="Show all projects", variable=self.var_all, command=self.fill)
        box.pack(side=tk.LEFT, padx=(12, 0))
        if brain is None:
            box.state(["disabled"])
        SimpleTip(box, f"Unticked, only the projects made from {brain_name} (the brain chosen on the launch screen) are listed.\n\n"
                       "Ticked, the projects of every brain are listed, each from another brain marked with its name. Opening one of those is not "
                       "likely to work: choose its brain on the launch screen first.")
        frame = ttk.Frame(body)
        frame.pack(fill=tk.BOTH, expand=True)
        import tkinter.font as tkfont
        style = ttk.Style(top)
        style.configure("Runs.Treeview", rowheight=tkfont.nametofont("TkDefaultFont").metrics("linespace") + 12)      # (room around the text, at any screen scaling)
        self.tree = ttk.Treeview(frame, columns=("name", "saved"), show="headings", selectmode="browse", style="Runs.Treeview")
        self.tree.heading("name", command=lambda: self.sort_by("name"))
        self.tree.heading("saved", command=lambda: self.sort_by("saved"))
        self.mark_sort()
        self.tree.column("name", width=720, stretch=True)
        self.tree.column("saved", width=170, stretch=False)
        scroll = ttk.Scrollbar(frame, orient=tk.VERTICAL, command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        scroll.pack(side=tk.RIGHT, fill=tk.Y)
        self.tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        # what the list is doing, or why it is empty: in the middle of the list, where it is seen (see say)
        self.notice = tk.Label(frame, font=("Segoe UI", 15), background="white", foreground="#1f3f66", justify=tk.CENTER)
        self.tree.bind("<Configure>", lambda e: self.notice.config(wraplength=max(e.width - 80, 200)), add="+")
        self.tree.tag_configure("incomplete", foreground="#a05000")
        self.progress = tk.Label(frame, font=("Segoe UI", 12), background="#dce9f7", foreground="#1f3f66", pady=6)       # (over the foot of the list, while more are looked for)
        self.clicked = 0.0                    # (when the list was last clicked: see poll)
        self.tree.bind("<Button-1>", lambda e: setattr(self, "clicked", time.monotonic()), add="+")
        self.tree.bind("<Double-Button-1>", self.double_clicked)
        self.menu = tk.Menu(top, tearoff=False)
        self.menu.add_command(label="Delete project folder and files…", command=self.delete_project)
        for press in (("<Button-3>", "<Button-2>", "<Control-Button-1>") if top.tk.call("tk", "windowingsystem") == "aqua" else ("<Button-3>",)):
            self.tree.bind(press, self.right_clicked)
        self.var_status = tk.StringVar(top, "")
        ttk.Label(body, textvariable=self.var_status, foreground="gray30").pack(anchor="w", pady=(6, 0))
        buttons = ttk.Frame(body)
        buttons.pack(fill=tk.X, pady=(10, 0))
        ttk.Button(buttons, text="Browse…", command=self.browse).pack(side=tk.LEFT)
        ttk.Button(buttons, text="Cancel", command=self.cancel).pack(side=tk.RIGHT)
        self.btn_ok = ttk.Button(buttons, text="OK", command=self.ok, state="disabled")
        self.btn_ok.pack(side=tk.RIGHT, padx=(0, 8))
        top.bind("<Return>", lambda e: self.ok())
        top.bind("<Escape>", lambda e: self.cancel())
        top.protocol("WM_DELETE_WINDOW", self.cancel)
        self.tree.bind("<<TreeviewSelect>>", lambda e: self.btn_ok.config(state="normal" if self.tree.selection() else "disabled"))
        top.transient(parent)
        entry.focus_set()
        self.poll_id = None                   # (the next look at the queue: cancelled when the window closes, see close)
        self.found = None                     # (the running scan's queue: none yet)
        self.closed = False
        self.start_id = None
        self.counted = None
        self.scanned = False
        self.problem = None
        self.say(f"Looking for projects in\n{self.folder}\n…")       # (the scan starts once the window is on the screen: see show)

    def scan(self):
        """Look for the runs in `folder`, on a thread (a network drive can take a while); the list grows as they are found. Each scan has a
        queue of its own, so one still running for a folder that was switched away from can't fill the list (and it stops)."""
        self.stop_polling()
        self.counted = None                   # (how many of the folders have been looked into, and how many there are)
        self.scanned = False
        self.problem = None                   # (why the folder could not be read, if it couldn't)
        self.runs, self.shown = [], []
        self.progress.place_forget()
        self.tree.delete(*self.tree.get_children())
        self.btn_ok.config(state="disabled")
        self.var_status.set("")
        self.say(f"Looking for projects in\n{self.folder}\n…")
        folder, found = self.folder, queue.Queue()
        self.found = found

        def look():
            problem = None
            try:
                scan_runs(folder, lambda *some: found.put(some), lambda: self.found is not found)
            except OSError as e:
                problem = e.strerror or str(e)
            finally:
                scan_finished()
            found.put(problem)                # (not a tuple: the end)
        pause_collector()                     # (no garbage collection on the scan's threads: see _SCANS)
        threading.Thread(target=look, daemon=True).start()
        self.poll()

    def looked(self):
        done, total = self.counted
        return f"{done} of {total} folder{'s' if total != 1 else ''}"

    def say(self, text):
        """Show `text` in the middle of the (empty) list; "" takes it away."""
        self.notice.config(text=text)
        if text:
            self.notice.place(in_=self.tree, relx=0.5, rely=0.4, anchor="center")
            self.notice.lift()
        else:
            self.notice.place_forget()

    def folder_picked(self, event=None):
        """A folder chosen in the dropdown: its runs are listed."""
        self.folder_box.selection_clear()
        chosen = Path(self.var_folder.get())
        if chosen != self.folder:
            self.folder = chosen
            self.scan()

    def other_folder(self):
        """Other folder...: a folder that is not in the dropdown yet, added to it and listed."""
        chosen = filedialog.askdirectory(parent=self.top, title="Choose a folder of saved runs", initialdir=str(self.folder))
        if not chosen:
            return
        chosen = os.path.normpath(chosen)
        if chosen not in self.folder_box["values"]:
            self.folder_box.config(values=(chosen, *self.folder_box["values"]))
        self.var_folder.set(chosen)
        self.folder_picked()

    def poll(self):
        """Take what the scan has found since the last look and show it."""
        self.poll_id = None
        news = False
        if time.monotonic() - self.clicked > 0.7:           # (not between the two clicks of a double-click: the rows could move under it)
            while not self.scanned:
                try:
                    item = self.found.get_nowait()
                except queue.Empty:
                    break
                news = True
                if isinstance(item, tuple):
                    some, *self.counted = item
                    self.runs.extend(some)
                    if self.folder != self.opened_folder:           # (it can be read: remembered, see the class)
                        self.opened_folder = self.folder
                        self.helpers.get("remember_recent_output_folder", lambda f: None)(self.folder)
                else:
                    self.scanned, self.problem = True, item
        if news:
            self.fill()
        if self.scanned:
            resume_collector_later(self.top.master)           # (this scan has ended; an earlier one given up may still be running)
        else:
            try:
                self.poll_id = self.top.after(100, self.poll)
            except tk.TclError:
                pass

    def mark_sort(self):
        """The headings: an arrow on the one the list is sorted by."""
        column, descending = self.sort
        for key, text in (("name", "Run"), ("saved", "Last opened")):
            self.tree.heading(key, text=text + (("  ▼" if descending else "  ▲") if key == column else ""))

    def sort_by(self, column):
        """A click on a heading: sort by it (and the other way round if it already is)."""
        self.sort = (column, not self.sort[1]) if column == self.sort[0] else (column, column == "saved")      # (dates start with the newest)
        self.mark_sort()
        self.fill()

    def fill(self):
        """The runs that match the filter, in the sorted order; the run highlighted before stays so, else the most recent one is (once all are found:
        until then none is, unless it was clicked)."""
        if self.counted is None and not self.scanned:
            return
        top_row = self.tree.yview()[0] * len(self.shown)     # (while the list grows it stays where it was scrolled to)
        keep = None
        if self.tree.selection() and self.shown:
            keep = self.shown[int(self.tree.selection()[0])][1]
        text = self.var_filter.get().strip().casefold()
        column, descending = self.sort
        # (the projects in the sorted order, each followed by its subsets, sorted the same way: a project that matches the filter brings its subsets,
        # and a subset that matches brings the projects it is under)
        children, parent_of = {}, {}
        self.runs_by_path = {r[1]: r for r in self.runs}
        for r in self.runs:
            children.setdefault(r[4], []).append(r)
            parent_of[r[1]] = r[4]
        show = set()
        every = self.var_all.get() or self.brain is None
        other = 0                                         # (the projects of other brains left out)
        for r in self.runs:
            if not every and r[6] is not None and r[6] != self.brain:
                other += r[3] == 0
                continue
            if text in r[0].casefold():
                stack = [r]
                while stack:
                    item = stack.pop()
                    show.add(item[1])
                    stack.extend(children.get(item[1], []))
                up = parent_of.get(r[1])
                while up is not None and (every or self.runs_by_path.get(up, (None,) * 7)[6] in (None, self.brain)):
                    show.add(up)
                    up = parent_of.get(up)
        key = (lambda r: r[0].casefold()) if column == "name" else (lambda r: r[2])
        self.shown = []

        def emit(parent):
            for r in sorted(children.get(parent, []), key=key, reverse=descending):
                if r[1] in show:
                    self.shown.append(r)
                    emit(r[1])
        emit(None)
        self.tree.delete(*self.tree.get_children())
        import abc_core
        for i, (name, _path, saved, depth, _parent, complete, brain) in enumerate(self.shown):
            shown_name = "      " * depth + "\u21b3 " + name if depth else name           # (a subset: under its project, indented)
            if depth == 0 and self.brain is not None and brain is not None and brain != self.brain:
                shown_name += f"     [{abc_core.DATASETS[brain].title.split(' (')[0] if brain in abc_core.DATASETS else brain}]"
            if not complete:
                shown_name += "     (incomplete: no UMAP yet; OK finishes it from its saved ROIs)"
            self.tree.insert("", tk.END, iid=str(i), values=(shown_name, time.strftime("%Y-%m-%d %H:%M", time.localtime(saved))),
                             tags=() if complete else ("incomplete",))
        paths = [r[1] for r in self.shown]
        at = paths.index(keep) if keep in paths else max(range(len(paths)), key=lambda i: self.shown[i][2]) if paths and self.scanned else None
        if paths and (not self.scanned or keep in paths):
            self.tree.yview_moveto(top_row / len(paths))
        if at is not None:
            self.tree.selection_set(str(at))
            self.tree.focus(str(at))
            if self.scanned and keep not in paths:
                self.tree.see(str(at))
        self.btn_ok.config(state="normal" if at is not None else "disabled")
        if self.problem:
            self.say(f"Can't open this folder\n{self.folder}\n\n{self.problem}\nIf it is on a network drive, check that the drive is connected.")
        elif not self.scanned and not self.shown:
            self.say(f"Looking for projects in\n{self.folder}\n{self.looked()}")
        elif not self.runs:
            self.say("No saved projects in this folder.\n\nChoose another folder above, or use Browse… to pick a project folder from somewhere else.")
        elif not self.shown and other and not text:
            self.say(f"No projects of {self.brain_name} in this folder.\n\n{other} project{'s' if other != 1 else ''} of other brains "
                     f"{'are' if other != 1 else 'is'} hidden: tick Show all projects to see {'them' if other != 1 else 'it'}.")
        elif not self.shown:
            self.say("No project's name matches the filter.")
        else:
            self.say("")
        if not self.scanned and self.shown:
            self.progress.config(text=f"Looking for more projects: {self.looked()}")
            self.progress.place(in_=self.tree, relx=0, rely=1.0, relwidth=1.0, anchor="sw")
            self.progress.lift()
        else:
            self.progress.place_forget()
        if not self.runs or not self.scanned:
            self.var_status.set("")
        else:
            hidden = f" ({other} of other brains hidden: see Show all projects)" if other else ""
            self.var_status.set(f"{len(self.shown)} of {len(self.runs)} projects{hidden}" if text or other else f"{len(self.runs)} projects, subsets under the project they were made from.")

    def double_clicked(self, event):
        if not self.tree.identify_row(event.y):
            return None
        self.ok()
        return "break"                  # (the window is gone: the tree's own double-click handler, which runs after this one, would fail on it)

    def right_clicked(self, event):
        """A right click on a project: it is highlighted, and the menu with Delete is offered."""
        row = self.tree.identify_row(event.y)
        if not row:
            return None
        self.tree.selection_set(row)
        self.tree.focus(row)
        try:
            self.menu.tk_popup(event.x_root, event.y_root)
        finally:
            self.menu.grab_release()
        return "break"

    def delete_project(self):
        """Delete the highlighted project's folder (with the subsets kept inside it) and the processed data file saved for it in the cache, after a
        second question that says exactly what goes."""
        picked = self.tree.selection()
        if not picked or not self.shown:
            return
        name, path = self.shown[int(picked[0])][:2]
        path = Path(path)
        inside = [r for r in self.runs if r[1] != path and path in Path(r[1]).parents]
        files = []                                              # (the processed data saved in the cache for the project and for each subset)
        find = self.helpers.get("required_cached_run_files")
        if find is not None:
            for r in [self.shown[int(picked[0])]] + inside:
                try:
                    f = find(r[1]).get("Processed AnnData")
                except Exception:
                    f = None
                if f is not None and Path(f).exists():
                    files.append(Path(f))
        text = f"Permanently delete the project \"{name}\"?\n\nThe folder, with everything in it:\n    {path}\n"
        if inside:
            text += f"\nincluding its {len(inside)} subset{'s' if len(inside) != 1 else ''}:\n" + "\n".join("    " + r[0] for r in inside[:8]) + (
                f"\n    … and {len(inside) - 8} more" if len(inside) > 8 else "") + "\n"
        if files:
            text += "\nand the saved processed data in the cache:\n" + "\n".join("    " + f.name for f in files[:8]) + (
                f"\n    … and {len(files) - 8} more" if len(files) > 8 else "") + "\n"
        text += "\nThis cannot be undone."
        with question():
            yes = messagebox.askyesno("Delete project folder and files", text, icon="warning", default="no", parent=self.top)
        if not yes:
            return
        import shutil
        self.top.config(cursor="watch")
        self.var_status.set(f"Deleting {name}...")
        self.top.update_idletasks()
        problems = []
        try:
            shutil.rmtree(path)
        except OSError as e:
            problems.append(f"{path}: {e}")
        for f in files:
            try:
                f.unlink()
            except OSError as e:
                problems.append(f"{f}: {e}")
        self.top.config(cursor="")
        if problems:
            messagebox.showerror("Could not delete everything", "These could not be deleted:\n\n" + "\n".join(problems), parent=self.top)
        gone = {r[1] for r in self.runs if (r[1] == path or path in Path(r[1]).parents) and not Path(r[1]).exists()}
        self.runs = [r for r in self.runs if r[1] not in gone]
        self.fill()

    def ok(self):
        picked = self.tree.selection()
        if picked and self.shown:
            self.result = self.shown[int(picked[0])][1]
            self.close()

    def cancel(self):
        self.result = None
        self.close()

    def browse(self):
        chosen = filedialog.askdirectory(parent=self.top, title="Select an existing run folder to load", initialdir=str(self.folder))
        if chosen:
            self.result = Path(chosen)
            self.close()

    def first_scan(self):
        self.start_id = None
        if not self.closed and self.found is None and not self.scanned:           # (not if a folder was chosen in the dropdown first: its scan is going)
            self.scan()

    def close(self):
        """Close the window, and the look at the folder scan's queue that is due (closed before the scan is done, its timer would still
        go off, for a command Tk already deleted with the window: "invalid command name ...poll")."""
        self.closed = True
        self.stop_polling()
        if self.start_id is not None:        # (closed before the first scan started)
            try:
                self.top.after_cancel(self.start_id)
            except tk.TclError:
                pass
            self.start_id = None
        self.found = None                     # (a scan still running stops)
        resume_collector_later(self.top.master)               # (the collector back on once it has)
        self.top.destroy()

    def stop_polling(self):
        if self.poll_id is not None:
            try:
                self.top.after_cancel(self.poll_id)
            except tk.TclError:
                pass
            self.poll_id = None

    def show(self):
        """Open it over its parent and wait for it to be closed; returns the chosen folder or None."""
        self.top.update_idletasks()
        parent = self.top.master
        x = parent.winfo_rootx() + max((parent.winfo_width() - self.top.winfo_width()) // 2, 0)
        y = parent.winfo_rooty() + 40
        self.top.geometry(f"+{x}+{y}")
        hold_input(self.top)
        # the window is drawn first, with its "Looking for projects" note, and only then is anything asked of the drive (or memory tidied, see
        # pause_collector): a network drive waking up, or a big folder, used to hold the window back with nothing on the screen
        self.top.update()
        try:
            if not self.closed:
                self.start_id = self.top.after(30, self.first_scan)
                self.top.wait_window()
        except tk.TclError:                                    # (closed while it was being drawn)
            pass
        return self.result


QUESTIONS = {"open": 0}          # the launcher's own questions on the screen now: the update question waits for them (two at once would pile up)


@contextlib.contextmanager
def question():
    """Around a messagebox question: while it is up, the automatic update waits for it (see start_auto_update)."""
    QUESTIONS["open"] += 1
    try:
        yield
    finally:
        QUESTIONS["open"] -= 1


def start_auto_update(root, button, helpers):
    """With "Download updates automatically" on (the Settings window's Common tab), the updates the check at launch found are downloaded without a
    question, and the browser restarts (see app_update.AutoUpdate, which the other apps use too). It waits while a dialog has the input or a question
    is up, does nothing while the button is busy (the user's own check), and does not restart while the atlas is downloading: that would stop the
    download. The button then says "Updated: restart to use it"."""
    import app_update

    def blocked():
        if QUESTIONS["open"]:
            return True
        try:
            top = input_holder(root)
            return top is not None and top is not root and top.winfo_exists()
        except (tk.TclError, KeyError):
            return False

    def status(text):
        button.config(text=text or getattr(button, "idle_text", "Check for updates"), state=tk.DISABLED if text == "Updating..." else tk.NORMAL)
        if text and text != "Updating...":
            button.idle_text = text

    def restart_now():
        root.destroy()
        restart()

    def failed(text):
        """The update could not be applied: the button says so, and clicking it tells why (see check_for_update)."""
        button.update_error = text
        button.config(text=app_update.AUTO_FAILED_LABEL, state=tk.NORMAL)

    app_update.AutoUpdate(root, {
        "busy": lambda: str(button.cget("state")) == "disabled",
        "blocked": blocked,
        "status": status,
        "keep_open": lambda: ("the atlas is still downloading (" + helpers["atlas_download_running"]() + "), and restarting would stop it")
                      if (helpers or {}).get("atlas_download_running", lambda: None)() else None,
        "restart": restart_now,
        "app": "browser",
        "failed": failed,
    }).start()


def check_for_update(root, button, changes=None, helpers=None):
    """The launch screen's Update... button: looks on GitHub for newer commits, says what is new, and on a yes brings the apps' folder up to date
    and offers to restart the browser (app_update.UpdateCheck does it, for all the apps: what is the launch screen's own is the hooks below).
    `changes`: those the check at launch already found: the question is asked at once, without looking again. `helpers`: as for
    prompt_startup_panel_tk (the restart question says if the atlas download is running)."""
    import app_update
    error = getattr(button, "update_error", None)
    if error:                                       # (the automatic update failed: why, first; Yes goes on to check and update again)
        button.update_error = None
        with question():
            again = messagebox.askyesno("Update failed", error + "\n\nTry the update again now?", icon="warning", parent=root)
        button.config(text=getattr(button, "idle_text", "Check for updates"))
        if not again:
            return

    def dialog_parent():
        """The window a question goes over: the dialog that has the input (e.g. the project list), else the launch screen; a question over
        the launch screen would be hidden behind that dialog, and its answer blocked."""
        try:
            top = input_holder(root)
            if top is not None and top.winfo_exists():
                return top
        except (tk.TclError, KeyError):
            pass
        return root

    def busy(label, updating):
        if label is None:
            button.config(text=getattr(button, "idle_text", "Check for updates"), state=tk.NORMAL)
        elif label == "":
            button.config(state=tk.DISABLED)
        else:
            button.config(text=label.replace("...", "\u2026"), state=tk.DISABLED)

    def found(new_changes):
        if not new_changes:
            button.idle_text = "Check for updates"

    def keep_open():
        # (restarting would pause the download of the atlas until the next start: so no restart is offered while it is going)
        downloading = (helpers or {}).get("atlas_download_running", lambda: None)()
        return (f"The atlas is still downloading ({downloading}), so the browser is not restarted now: that would stop the download. "
                "Close the browser after the download has finished.") if downloading else None

    def restart_browser(parent):
        if parent is not root:
            parent.destroy()                        # (a dialog waiting for its window to close: it ends first)

        def go():
            root.destroy()
            restart()
        root.after(100, go)

    app_update.UpdateCheck(root, "browser", {"busy": busy, "found": found, "parent": dialog_parent, "question": question,
                                             "keep_open": keep_open, "restart": restart_browser}).start(changes)


def restart():
    """Starts the browser again in the same console window (app_update.relaunch() would start it with none, hiding its progress output),
    and ends this one."""
    args = [sys.executable, os.path.abspath(sys.argv[0])] + sys.argv[1:]
    os.environ["ABC_RESTARTED"] = "1"               # (the new copy waits a while for this one to end, and so for its hold on instance_lock to be let go)
    sys.stdout.flush()
    sys.stderr.flush()
    if os.name == "nt":
        subprocess.Popen(args, close_fds=True)
        os._exit(0)                                  # (not sys.exit: background loading threads would hold it open)
    os.execv(sys.executable, args)                  # (macOS / Linux: the same process, so the same Terminal window)


def prompt_startup_panel_tk(out_folder, abc_cache, helpers):
    """`helpers`: load_recent_output_folders(), remember_recent_output_folder(folder), required_cached_run_files(folder) ->
    {label: Path}, open_3d_viewer(abc_cache), settings_dialog(abc_cache), (optional) imputed_preload: {"needed": () -> whether the imputed gene
    dataset is to be opened in the background, "start": () -> the thread opening it, or None}, and (optional) atlas_download_running() -> how far the atlas
    download has got, as text, while it runs (else None)."""
    root = tk.Tk()
    root.title("AllenABC UMAP Explorer")
    root.resizable(False, False)
    result = {"outcome": None}

    outer = ttk.Frame(root, padding=(28, 20, 28, 22))
    outer.pack()
    top = ttk.Frame(outer)
    top.pack(fill=tk.X)
    ttk.Label(top, text="AllenABC UMAP Explorer", font=("Segoe UI", 20, "bold")).pack(side=tk.LEFT)
    ttk.Button(top, text="Settings…", command=lambda: helpers["settings_dialog"](abc_cache)).pack(side=tk.RIGHT, anchor="n")
    if not getattr(sys, "frozen", False):                   # (the packaged .exe is not a folder from GitHub: nothing to update)
        update_button = ttk.Button(top, text="Check for updates", command=lambda: check_for_update(root, update_button, helpers=helpers))
        update_button.pack(side=tk.RIGHT, anchor="n", padx=(0, 6))

        def update_found(changes):
            """The check at launch found newer commits: the Check for updates button becomes the Update available one (its dialog lists them and asks).
            With "Download updates automatically" on they are downloaded at once instead, without a question, and the browser offers to restart; with it off
            nothing else is shown."""
            update_button.idle_text = f"Update available ({len(changes)} change{'s' if len(changes) != 1 else ''})"
            if str(update_button.cget("state")) != "disabled":
                update_button.config(text=update_button.idle_text)
            if app_update.auto_update_enabled():
                start_auto_update(root, update_button, helpers)
        import app_update
        app_update.watch_for_update(root, update_found)

    ttk.Label(outer, text="Output folder (where runs are saved and loaded from):", font=("Segoe UI", 11)).pack(anchor="w", pady=(18, 4))
    row = ttk.Frame(outer)
    row.pack(fill=tk.X)
    folder_var = tk.StringVar(root, str(out_folder))

    def recent_items():
        return recent_folders(helpers, folder_var.get().strip().strip('"'))

    folder_box = ttk.Combobox(row, textvariable=folder_var, width=70, postcommand=lambda: folder_box.config(values=recent_items()))
    folder_box.pack(side=tk.LEFT, fill=tk.X, expand=True)
    folder_box.config(values=recent_items())
    add_open_folder_menu(folder_box)                                # (right-click: open the folder in File Explorer / Finder)

    def browse():
        raw = folder_var.get().strip().strip('"')
        initial = raw if raw and Path(os.path.expanduser(raw)).is_dir() else str(out_folder)
        chosen = filedialog.askdirectory(parent=root, title="Choose the output folder", initialdir=initial)
        if chosen:
            folder_var.set(os.path.normpath(chosen))

    ttk.Button(row, text="Choose new…", command=browse).pack(side=tk.LEFT, padx=(8, 0))    # (not "Browse…": it picks a folder, it doesn't open one)

    def committed_folder():
        """The folder in the box, made if it doesn't exist; None (after saying why) if it can't be."""
        raw = folder_var.get().strip().strip('"')
        if not raw:
            messagebox.showerror("Output folder", "Enter an output folder, or click Choose new… to pick one.", parent=root)
            return None
        path = Path(os.path.expanduser(raw))
        try:
            path.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            messagebox.showerror("Output folder", f"Can't create or access that folder:\n\n{path}\n\n{e}", parent=root)
            return None
        return path

    def new_run():
        folder = committed_folder()
        if folder is None:
            return
        helpers["remember_recent_output_folder"](folder)
        result["outcome"] = ("new_run", None, None, folder)
        root.destroy()

    def load_existing():
        raw = folder_var.get().strip().strip('"')
        if not raw:
            messagebox.showerror("Output folder", "Enter an output folder, or click Choose new… to pick one.", parent=root)
            return
        folder = Path(os.path.expanduser(raw))         # (not made, as for a new run, nor even checked here: that is a trip to the drive, done by the list's
                                                       # scan once its window shows, and it says if the folder can't be read)
        picker = RunPicker(root, folder, helpers, brain=brains.get(brain_var.get()))
        chosen_path = picker.show()
        if picker.opened_folder != folder:                  # (switched in that window, even if then cancelled: this one follows, so it opens there again)
            folder = picker.opened_folder
            folder_var.set(str(folder))
        if chosen_path is None:
            return
        chosen_path = Path(chosen_path)
        import abc_project
        if not (chosen_path / RUN_FILE).exists() and (chosen_path / ROI_FILE).exists() and abc_project.has_umap(chosen_path):
            # a run that stopped before its UMAP was made: finished from the ROIs it saved (the cells, the project name and the size limit are in its name)
            with question():
                finish_it = messagebox.askyesno(
                    "Finish this project?",
                    f"{chosen_path.name}\n\nThis project was never finished: its ROIs were saved, but the UMAP was not made.\n\n"
                    "Make it now, from the saved ROIs? It takes as long as a new project (the cells, the project name and the size limit "
                    "are taken from the folder's name).", parent=root)
            if not finish_it:
                return
            helpers["remember_recent_output_folder"](folder)
            result["outcome"] = ("resume", None, chosen_path, folder)
            root.destroy()
            return
        required = helpers["required_cached_run_files"](chosen_path)
        missing = [f"{label}: {path}" for label, path in required.items() if label not in RECOVERABLE and not path.exists()]
        if missing:
            messagebox.showerror("Missing cached files", "This folder is missing required cached file(s):\n\n" + "\n".join(missing), parent=root)
            return                                          # (stay here, so another folder can be picked)
        helpers["remember_recent_output_folder"](folder)
        result["outcome"] = ("load_existing", "All", chosen_path, folder)
        root.destroy()

    def own_dataset():
        folder = committed_folder()
        if folder is None:
            return
        chosen = filedialog.askopenfilename(parent=root, title="Open a dataset of your own (.h5ad)", filetypes=[("AnnData files", "*.h5ad"), ("All files", "*.*")])
        if not chosen:
            return
        result["outcome"] = ("own_dataset", None, Path(chosen), folder)
        root.destroy()

    def viewer3d():
        helpers["open_3d_viewer"](abc_cache)                # (returns when that window is closed; this one is still here)

    def existing_all_neurons(folder, cell_type="Neurons"):
        """The "All neurons" (cell_type 'All': "All cells") project in `folder`, made on an earlier day, or None. (A UMAP of 500,000 of the neurons,
        which this button used to make, is a project like another: it is opened with Load Existing, and this button now makes the project of all of them.)"""
        import abc_project
        import abc_core
        name = BROWSE_ALL[cell_type][1]
        tag = abc_core.DATASETS[abc_core.COORD_SETTINGS["dataset"]].tag              # (each atlas brain has its own)
        path = folder / (name.replace("_allsections_", f"_{tag}_allsections_") if tag else name)
        return path if abc_project.read_project(path) is not None else None

    def open_sequencing():
        folder = committed_folder()
        if folder is None:
            return
        helpers["remember_recent_output_folder"](folder)
        result["outcome"] = ("sequencing", None, sequencing[brain_var.get()], folder)
        root.destroy()

    def make_all_neurons(folder, cell_type="Neurons"):
        helpers["remember_recent_output_folder"](folder)
        result["outcome"] = ("all_neurons", cell_type, None, folder)
        root.destroy()

    def all_neurons(cell_type="Neurons"):
        """Browse All Neurons (cell_type 'Neurons') or Browse All Cells ('All')."""
        folder = committed_folder()
        if folder is None:
            return
        # made on an earlier day: simply opened, like any saved run
        existing = existing_all_neurons(folder, cell_type)
        if existing is not None:
            required = helpers["required_cached_run_files"](existing)
            missing = [f"{label}: {path}" for label, path in required.items() if label not in RECOVERABLE and not path.exists()]
            if missing:
                messagebox.showerror("Missing cached files", f"The saved \"{BROWSE_ALL[cell_type][0]}\" project is missing required cached file(s):\n\n"
                                     + "\n".join(missing), parent=root)
                return
            helpers["remember_recent_output_folder"](folder)
            result["outcome"] = ("all_neurons", cell_type, existing, folder)      # (with the folder: opened, not made)
            root.destroy()
            return
        # not made yet: made now, without asking (a few seconds: see create_no_umap_project; the atlas still downloading, the first time, is waited for in
        # a window of its own, which says so)
        make_all_neurons(folder, cell_type)

    ttk.Separator(outer).pack(fill=tk.X, pady=(20, 14))
    style = ttk.Style(root)
    # On macOS an ordinary button's bezel is drawn at the system's one height, a line of text in its own size, whatever the button's: these
    # bigger buttons were bands of empty space round a bezel too short for them. A Toolbutton's bevel there takes the button's height (as the
    # UMAP viewer's "Reset slider default" buttons do), so the buttons are as tall as their padding makes them, and the gaps are only the pady.
    aqua = root.tk.call("tk", "windowingsystem") == "aqua"
    big = "Big.Toolbutton" if aqua else "Big.TButton"
    style.configure(big, font=("Segoe UI", 12), padding=(10, 9), anchor="center")
    # which atlas brain the two buttons under it open (a saved project opens the one it was made from)
    import abc_core
    import abc_tk_sequencing
    brains = {d.title: key for key, d in abc_core.DATASETS.items()}
    sequencing = {d.title: key for key, d in abc_tk_sequencing.DATASETS.items()}          # (these have no sections: only the UMAP viewer)
    brain_row = ttk.Frame(outer)
    brain_row.pack(fill=tk.X, pady=(0, 6))
    ttk.Label(brain_row, text="Brain:", font=("Segoe UI", 11)).pack(side=tk.LEFT, padx=(0, 8))

    def current_title():
        """The dropdown's choice as it is kept: a sequencing dataset, else the atlas brain of the settings."""
        ds = abc_tk_sequencing.DATASETS.get(abc_tk_sequencing.chosen[0])
        return ds.title if ds is not None else abc_core.DATASETS[abc_core.COORD_SETTINGS["dataset"]].title

    brain_var = tk.StringVar(root, current_title())
    brain_box = ttk.Combobox(brain_row, textvariable=brain_var, values=list(brains) + list(sequencing) + [MORE_DATASETS], state="readonly", font=("Segoe UI", 11))
    ttk.Button(brain_row, text="Dataset info", command=lambda: show_dataset_info(root, brains.get(brain_var.get()) or sequencing[brain_var.get()], abc_cache)).pack(side=tk.RIGHT, padx=(8, 0))
    brain_box.pack(side=tk.LEFT, fill=tk.X, expand=True)

    def brain_chosen(event=None):
        if brain_var.get() == MORE_DATASETS:                        # (not a brain: the list of what else there is, and the brain stays as it was)
            brain_var.set(current_title())
            brain_box.selection_clear()
            show_more_datasets(root)
            return
        abc_tk_sequencing.chosen[0] = sequencing.get(brain_var.get())
        if brain_var.get() in brains:
            abc_core.COORD_SETTINGS["dataset"] = brains[brain_var.get()]
            abc_core.save_coordinate_settings()                     # (remembered for the next start)
        brain_box.selection_clear()
        fit_buttons()

    def fit_buttons():
        """The two buttons under the dropdown, for what is chosen in it."""
        umap_only = brain_var.get() in sequencing
        browse_button.config(text="Open in the UMAP viewer" if umap_only else "Browse Neurons Only", command=open_sequencing if umap_only else all_neurons)
        if umap_only:                                               # (one button across the row: no cells to choose between)
            cells_button.grid_remove()
            browse_frame.grid(row=0, column=0, columnspan=2, sticky="ew", padx=0)
        else:
            browse_frame.grid(row=0, column=0, columnspan=1, sticky="ew", padx=(0, 4))
            cells_button.grid()
        roi_button.state(["disabled"] if umap_only else ["!disabled"])           # (no sections to choose from)

    brain_box.bind("<<ComboboxSelected>>", brain_chosen)
    browse_row = ttk.Frame(outer)                                   # (Browse All Neurons and Browse All Cells side by side)
    browse_row.pack(fill=tk.X, pady=4)
    browse_row.columnconfigure((0, 1), weight=1, uniform="browse")
    # (Browse All Neurons is the one most want first: a green outline round it, a frame of that color just bigger than the button, as a ttk
    # button's own border can't be colored on every system)
    browse_frame = tk.Frame(browse_row, bg=MAIN_BUTTON_OUTLINE, padx=2, pady=2)
    browse_frame.grid(row=0, column=0, sticky="ew", padx=(0, 4))
    browse_button = ttk.Button(browse_frame, text="Browse Neurons Only", style=big, command=all_neurons)
    browse_button.pack(fill=tk.X)
    cells_button = ttk.Button(browse_row, text="Browse All Cells", style=big, command=lambda: all_neurons("All"))
    cells_button.grid(row=0, column=1, sticky="ew", padx=(4, 0), pady=2)          # (pady: as tall as the outlined one beside it)
    # choosing ROIs and loading a saved ROI project go together: set apart by space above and below the two
    ttk.Frame(outer, height=22).pack(fill=tk.X)
    roi_button = ttk.Button(outer, text="Choose ROI(s) for project", style=big, command=new_run)
    roi_button.pack(fill=tk.X, pady=4)
    fit_buttons()
    ttk.Button(outer, text="Load saved ROI project…", style=big, command=load_existing).pack(fill=tk.X, pady=4)
    ttk.Frame(outer, height=22).pack(fill=tk.X)
    pair = ttk.Frame(outer)                                         # (the two less used ones share a row)
    pair.pack(fill=tk.X, pady=4)
    pair.columnconfigure((0, 1), weight=1, uniform="pair")
    ttk.Button(pair, text="Open .h5ad dataset…", style=big, command=own_dataset).grid(row=0, column=0, sticky="ew", padx=(0, 4))
    ttk.Button(pair, text="Open 3D Viewer…", style=big, command=viewer3d).grid(row=0, column=1, sticky="ew", padx=(4, 0))
    def exit_app():
        """Exit (or the window closed): while the atlas is still downloading, warn first, since closing the program stops the download."""
        running = helpers.get("atlas_download_running", lambda: None)()
        if running:
            with question():
                leave = messagebox.askyesno(
                    "The atlas is still downloading",
                    f"The atlas data is still downloading ({running}).\n\n"
                    "Exiting now pauses the download: it continues from where it stopped the next time the program is started.\n\n"
                    "Exit anyway?", icon="warning", default="no", parent=root)
            if not leave:
                return
        root.destroy()

    ttk.Button(outer, text="Exit", style=big, command=exit_app).pack(fill=tk.X, pady=4)

    # The imputed gene dataset ("I plan to use imputed genes"), opened in the background once this window is up. Opening it holds Python's lock for
    # a second or more at a time (millions of cell names made into Python text in one go), and the window can't take a click or redraw until it is
    # let go: on the first start after a restart, when the file comes off the disk, that can be many seconds. So it says so while it lasts.
    preload = helpers.get("imputed_preload") or {}
    imputed_note = None
    if preload.get("needed", lambda: False)():
        root.update_idletasks()
        # (wrapped to the width the buttons ask for, so that the window is no wider for it: the window's width less its padding, less the note's own)
        pad = outer.cget("padding") or (0,)
        pad = [int(float(str(p))) for p in (pad.split() if isinstance(pad, str) else pad)] or [0]
        left, right = pad[0], pad[2] if len(pad) > 2 else pad[0]
        room = max(outer.winfo_reqwidth() - left - right - 2 * 8 - 4, 200)
        imputed_note = tk.Label(outer, text="Loading the imputed gene dataset in the background. Until it is done, this window may not answer "
                                            "clicks for a few seconds at a time (longer on the first start after a restart).",
                                background="#fff4ce", foreground="#5c4400", font=("Segoe UI", 10), justify=tk.LEFT, anchor="w", padx=8, pady=6,
                                wraplength=room)
        imputed_note.pack(fill=tk.X, pady=(10, 0))

    def start_imputed():
        """Once the window and its note are drawn: the load starts, and the note goes when it is done."""
        root.update()
        thread = preload.get("start", lambda: None)()

        def check():
            if thread is not None and thread.is_alive():
                root.after(300, check)
            elif imputed_note is not None and imputed_note.winfo_exists():
                imputed_note.pack_forget()
        check()

    root.protocol("WM_DELETE_WINDOW", exit_app)
    root.update_idletasks()
    screen_area.restore_monitor("launcher")         # (the monitor it was last on, if that one is still there as it was)
    screen_area.center_on_home(root, vertical=1 / 3)
    screen_area.track(root)                         # (where it is moved to is where the windows that open next go)
    screen_area.remember_monitor(root, "launcher")  # (and which monitor that is, for the next start)
    bring_to_front(root)
    root.after(50, helpers.get("launch_screen_shown", lambda: None))           # (the window is up: the start-up time is logged)
    root.after(150, start_imputed)
    root.mainloop()
    # Anything of this window still waiting for the cyclic collector is freed now, here, on the main thread: freed later by a worker thread
    # (the analysis's threads call gc.collect()), Tcl ends the program ("Tcl_AsyncDelete: async handler deleted by the wrong thread").
    try:
        root.destroy()
    except tk.TclError:
        pass
    root = update_button = None
    gc.collect()
    deadline = time.monotonic() + 10.0          # (a project scan given up when the window closed ends within moments: then the collector is back on)
    while not resume_collector() and time.monotonic() < deadline:
        time.sleep(0.05)
    if not resume_collector():                 # (a scan stuck on an unresponsive drive: the collector back on regardless, with no Tk window left)
        with _SCAN_LOCK:
            gc.enable()
            _SCANS["paused"] = False
    return result["outcome"]


if __name__ == "__main__":
    print(prompt_startup_panel_tk(
        Path.cwd(), None, {"load_recent_output_folders": lambda: [], "remember_recent_output_folder": lambda f: None,
                           "required_cached_run_files": lambda p: {}, "open_3d_viewer": lambda c: print("3D viewer"),
                           "settings_dialog": lambda c: print("settings")}))

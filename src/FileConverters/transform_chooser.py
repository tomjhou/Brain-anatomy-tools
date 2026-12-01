"""Step 6: which of a JPX's atlas-transform folders to use, when there are several (NeuroInfo's exports, and the
'<stack>_edited_transforms' folders saved from the Step 6 page).

    choose_transform_folder(parent, jpx_path, folders, remembered=None, always_ask=False)

folders are atlas_view3d.find_transform_folders' (folder, number of section files, date of its newest section file).
Returns the folder (a Path), SCRATCH ("Start from scratch": no transforms; Step 6 makes a plain registration to align
with anchors, atlas_alignment.scratch_registration), or None when cancelled. With no folder found, the list says so and offers
Another folder... and Start from scratch; with exactly one (and nothing else remembered), that one is used without asking. Otherwise a list: newest first by default (a heading
sorts by that column; clicked again, the other way), the folder used last time selected, Enter or a double-click uses it.
always_ask (the Step 6 page's Load transforms): the list even for a single folder. The list comes to the front (it may be asked
for from the browser, with this program's window behind it).

Unsaved edits made from scratch (never saved, so in no folder) are a row of their own, "From scratch (unsaved edits)": choosing it
returns the never-made '<stack> (from scratch)' folder they are kept under (Step 6 restores them), where the Start from scratch
button returns SCRATCH (a fresh start; the old edits are still offered back on the page). Step 6 restores a chosen folder's
unsaved edits by itself.

Cell detections: NeuroInfo's cell detection named X writes X_points.csv and the X_transforms folder it used side by side,
so a folder <X>_transforms with an <X>_points.csv beside it holds that detection's transforms. Its cells are counted per
marker in the background (a large file takes seconds) and shown as they come; counts are cached by the file's size and date.
"""
import json
import os
import queue
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, ttk

from open_file_dialog import place_on_parent_monitor, sort_key

COLUMNS = [  # (key, heading, width, anchor)
    ("name", "Folder", 260, "w"), ("kind", "Made by", 150, "w"), ("sections", "Sections", 70, "e"),
    ("cells", "Cell detections", 230, "w"), ("when", "Last changed", 140, "w"), ("where", "Location (beside the JPX)", 260, "w")]
TRANSFORMS_SUFFIX, POINTS_SUFFIX = "_transforms", "_points.csv"
_COUNTS_FILE = "points_counts.json"       # (in atlas_view3d's cache folder) {path|size|mtime: {marker: cells}}
_counts_lock = threading.Lock()


class _Scratch:
    def __repr__(self):
        return "SCRATCH"


SCRATCH = _Scratch()        # (what choose_transform_folder returns for "Start from scratch")


def points_file_of(folder):
    """NeuroInfo's _points.csv of the cell detection that made this transforms folder, or None."""
    folder = Path(folder)
    if not folder.name.lower().endswith(TRANSFORMS_SUFFIX):
        return None
    p = folder.with_name(folder.name[:-len(TRANSFORMS_SUFFIX)] + POINTS_SUFFIX)
    return p if p.is_file() else None


def _counts_cache():
    import atlas_view3d as v3
    return Path(v3.CACHE_DIR) / _COUNTS_FILE


def count_points(path):
    """{marker: cells} of a _points.csv (two header rows, the marker first on each row); cached by size and date."""
    st = os.stat(path)
    key = f"{os.path.normcase(os.path.abspath(path))}|{st.st_size}|{st.st_mtime_ns}"
    cache_path = _counts_cache()
    with _counts_lock:
        try:
            cache = json.loads(cache_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            cache = {}
    if key in cache:
        return cache[key]
    counts = {}
    with open(path, "rb") as f:
        f.readline()
        f.readline()
        for line in f:
            if len(line) > 2:
                m = line[:line.find(b",")]
                counts[m] = counts.get(m, 0) + 1
    counts = {(m.decode("latin-1").strip() or "(no marker)"): n for m, n in counts.items()}
    with _counts_lock:
        try:
            cache = json.loads(cache_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            cache = {}
        cache[key] = counts
        try:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = cache_path.with_suffix(".partial")
            tmp.write_text(json.dumps(cache), encoding="utf-8")
            tmp.replace(cache_path)
        except OSError:
            pass
    return counts


def describe_counts(counts):
    """'82,139 (Marker 3)' or '10,480,571: Marker 4 8,815,942, Marker 2 1,664,629'."""
    if not counts:
        return "none (an empty file)"
    if len(counts) == 1:
        (m, n), = counts.items()
        return f"{n:,} ({m})"
    parts = ", ".join(f"{m} {n:,}" for m, n in sorted(counts.items(), key=lambda kv: -kv[1]))
    return f"{sum(counts.values()):,}: {parts}"


def _kind(folder):
    import atlas_edit
    return "Step 6 (your edits)" if atlas_edit.is_ours(folder) else "NeuroInfo"


def _with_remembered(folders, remembered):
    """The remembered folder is listed even when the search didn't find it (e.g. browsed for elsewhere last time)."""
    folders = list(folders)
    if remembered is not None and not any(os.path.normcase(str(f)) == os.path.normcase(str(remembered)) for f, *_ in folders):
        try:
            folders.append((Path(remembered), None, os.path.getmtime(remembered)))
        except OSError:
            pass
    return folders


def _browse(parent, jpx_path):
    folder = filedialog.askdirectory(
        parent=parent, initialdir=str(Path(jpx_path).parent), mustexist=True,
        title="NeuroInfo's atlas transforms of this stack (a folder of <stack>s00000001.txt ... files)")
    return Path(folder) if folder else None


SCRATCH_ROW = "From scratch (unsaved edits)"
SCRATCH_SUFFIX = " (from scratch)"        # (as atlas_step5's: the name a registration started from scratch is kept under)


def _unsaved(jpx_path):
    """atlas_edit.unsaved_edits for this JPX ({} if they can't be read)."""
    try:
        import atlas_edit
        import atlas_view3d as v3
        return atlas_edit.unsaved_edits(jpx_path, v3.CACHE_DIR)
    except Exception:
        return {}


def _scratch_work(unsaved):
    """(scratch folder, "YYYY-MM-DD HH:MM") of unsaved edits made from scratch, or None. Such work has no folder to list (it
    was never saved), so the list shows it as a row of its own; choosing it returns that (never made) folder, whose edits
    Step 6 then restores."""
    for folder, when in unsaved.values():
        p = Path(folder)
        if p.name.endswith(SCRATCH_SUFFIX) and not p.is_dir():
            return p, when
    return None


def choose_transform_folder(parent, jpx_path, folders, remembered=None, always_ask=False):
    folders = _with_remembered(folders, remembered)
    unsaved = _unsaved(jpx_path)
    if len(folders) == 1 and not always_ask and _scratch_work(unsaved) is None:
        return Path(folders[0][0])
    return _ask(parent, jpx_path, folders, remembered, unsaved)


def _ask(parent, jpx_path, folders, remembered, unsaved):
    base = Path(jpx_path).parent
    dlg = tk.Toplevel(parent)
    dlg.withdraw()
    dlg.title("Step 6: which atlas transforms?")
    dlg.transient(parent)
    f = ttk.Frame(dlg, padding=12)
    f.pack(fill=tk.BOTH, expand=True)
    if folders:
        heading = ((f"{len(folders)} folders hold" if len(folders) > 1 else "One folder holds")
                   + f" atlas transforms of {Path(jpx_path).name}. Which one should be shown?")
    else:
        heading = (f"No atlas transforms of {Path(jpx_path).name} were found beside it. Choose the folder they are in "
                   "(Another folder...), or Start from scratch.")
    ttk.Label(f, text=heading, wraplength=760, justify="left").pack(anchor="w")
    ttk.Label(f, foreground="gray30", wraplength=760, justify="left",
              text="Newest first (by the date of the newest section file inside). Click a heading to sort by it, again for the "
                   "other way. Double-click a folder, or select it and click Use.\nCell detections: the cells in NeuroInfo's "
                   "<name>_points.csv beside a <name>_transforms folder (the detection those transforms were made "
                   "with), per marker.\n\"Unsaved edits\": atlas edits made on that folder and not saved, kept on this computer; "
                   f"choosing it brings them back (Undo on the page takes them back out). \"{SCRATCH_ROW}\": edits made from "
                   "scratch and not saved.").pack(anchor="w", pady=(2, 8))

    holder = ttk.Frame(f)
    holder.pack(fill=tk.BOTH, expand=True)
    keys = [c[0] for c in COLUMNS]
    tree = ttk.Treeview(holder, columns=keys, show="headings", selectmode="browse", height=min(max(len(folders), 4), 12))
    bar = ttk.Scrollbar(holder, orient="vertical", command=tree.yview)
    tree.configure(yscrollcommand=bar.set)
    tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
    bar.pack(side=tk.RIGHT, fill=tk.Y)

    rows = {}           # item id -> (folder, values, the date as a number)
    cell_totals = {}    # item id -> cells in its detection (-1: none; for sorting)
    to_count = []       # (item id, points file)
    remembered_id = None
    same = lambda a, b: os.path.normcase(os.path.abspath(str(a))) == os.path.normcase(os.path.abspath(str(b)))
    # (unsaved atlas edits kept on this computer, by the folder they were made on: restored when it is chosen)
    scratch = _scratch_work(unsaved)
    if scratch is not None:                         # (work from scratch, never saved: a row of its own)
        folder, when = scratch
        try:
            stamp = time.mktime(time.strptime(when, "%Y-%m-%d %H:%M"))
        except (ValueError, OverflowError):
            stamp = 0
        name = SCRATCH_ROW + ("   (used last time)" if remembered is not None and same(remembered, folder) else "")
        values = {"name": name, "kind": "from scratch", "sections": "", "cells": "", "when": when, "where": "(not saved)"}
        rows["scratch"] = (folder, values, stamp)
        cell_totals["scratch"] = -1
        tree.insert("", "end", iid="scratch", values=[values[k] for k in keys])
        if remembered is not None and same(remembered, folder):
            remembered_id = "scratch"
    for i, (folder, n, mtime) in enumerate(folders):
        folder = Path(folder)
        try:
            where = str(folder.parent.relative_to(base)) if folder.parent != base else "(beside the JPX)"
        except ValueError:
            where = str(folder.parent)
        name = folder.name
        if remembered is not None and os.path.normcase(str(folder)) == os.path.normcase(str(remembered)):
            name += "   (used last time)"
            remembered_id = str(i)
        if os.path.normcase(os.path.abspath(str(folder))) in unsaved:
            name += f"   (unsaved edits, {unsaved[os.path.normcase(os.path.abspath(str(folder)))][1]})"
        try:
            points = points_file_of(folder)
        except OSError:
            points = None
        values = {"name": name, "kind": _kind(folder), "sections": "" if n is None else str(n),
                  "cells": "counting..." if points else "",
                  "when": time.strftime("%Y-%m-%d %H:%M", time.localtime(mtime)) if mtime else "", "where": where}
        rows[str(i)] = (folder, values, mtime or 0)
        cell_totals[str(i)] = -1
        if points:
            to_count.append((str(i), points))
        tree.insert("", "end", iid=str(i), values=[values[k] for k in keys])

    order = {"key": "when", "down": True}           # (newest first)

    def resort():
        key, down = order["key"], order["down"]
        by = {"when": lambda i: rows[i][2], "cells": lambda i: cell_totals[i]}.get(key, lambda i: sort_key(rows[i][1][key]))
        ids = sorted(rows, key=by, reverse=down)
        for pos, i in enumerate(ids):
            tree.move(i, "", pos)
        for k, text, *_ in COLUMNS:
            tree.heading(k, text=text + (("  ▼" if down else "  ▲") if k == key else ""))

    def sort_by(key):
        # (dates: newest first on the first click; cell counts: most first)
        order["down"] = not order["down"] if order["key"] == key else key in ("when", "cells")
        order["key"] = key
        resort()

    for key, heading, width, anchor in COLUMNS:
        tree.heading(key, text=heading, command=lambda k=key: sort_by(k))
        tree.column(key, width=width, anchor=anchor, stretch=key in ("name", "where"))
    resort()
    first = remembered_id if remembered_id is not None else next(iter(tree.get_children()), None)
    if first is not None:
        tree.selection_set(first)
        tree.focus(first)
        tree.see(first)

    # the cell counts, read in the background (one file at a time) and shown as each comes
    counted = queue.Queue()
    stop = threading.Event()

    def counter():
        for iid, points in to_count:
            if stop.is_set():
                return
            try:
                counts = count_points(points)
                counted.put((iid, describe_counts(counts), sum(counts.values())))
            except OSError as e:
                counted.put((iid, f"couldn't read ({e.strerror or e})", -1))

    def show_counts():
        if not dlg.winfo_exists():
            return
        try:
            while True:
                iid, text, total = counted.get_nowait()
                rows[iid][1]["cells"] = text
                cell_totals[iid] = total
                tree.set(iid, "cells", text)
                if order["key"] == "cells":
                    resort()
        except queue.Empty:
            pass
        dlg.after(150, show_counts)

    if to_count:
        threading.Thread(target=counter, daemon=True, name="points-count").start()
        dlg.after(150, show_counts)

    result = {"folder": None}

    def use(event=None):
        sel = tree.selection()
        if sel:
            result["folder"] = rows[sel[0]][0]
            dlg.destroy()

    def browse():
        folder = _browse(dlg, jpx_path)
        if folder:
            result["folder"] = folder
            dlg.destroy()

    def scratch():
        result["folder"] = SCRATCH
        dlg.destroy()

    buttons = ttk.Frame(f)
    buttons.pack(fill=tk.X, pady=(10, 0))
    ttk.Button(buttons, text="Cancel", command=dlg.destroy).pack(side=tk.RIGHT)
    ttk.Button(buttons, text="Use", command=use, default="active", state="normal" if rows else "disabled").pack(
        side=tk.RIGHT, padx=(0, 6))
    ttk.Button(buttons, text="Another folder...", command=browse).pack(side=tk.LEFT)
    start = ttk.Button(buttons, text="Start from scratch", command=scratch)
    start.pack(side=tk.LEFT, padx=(6, 0))
    try:
        from tooltip import Tooltip
        start._tip = Tooltip(start, "No transforms: every section square to the atlas (no tilt, 100% scale), centred on it and "
                                   "spread along anterior-posterior at the stack's spacing. Then place anchors, and set the "
                                   "cutting angle and scale. Saved as NeuroInfo's files, like any edits. A fresh start: "
                                   f"to carry on with unsaved work from scratch, choose \"{SCRATCH_ROW}\" in the list instead.")
    except Exception:
        pass
    tree.bind("<Double-1>", lambda e: use() if tree.identify_row(e.y) else None)
    dlg.bind("<Return>", use)
    dlg.bind("<Escape>", lambda e: dlg.destroy())
    dlg.protocol("WM_DELETE_WINDOW", dlg.destroy)

    place_on_parent_monitor(dlg, parent)
    dlg.deiconify()
    dlg.lift()
    dlg.attributes("-topmost", True)                     # (in front of the browser, if that is where it was asked for)
    dlg.after(300, lambda: dlg.winfo_exists() and dlg.attributes("-topmost", False))
    dlg.focus_force()
    tree.focus_set()
    dlg.grab_set()
    dlg.wait_window()
    stop.set()                                           # (the counting stops after the file it is on; its count is cached)
    return result["folder"]

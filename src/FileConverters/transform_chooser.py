"""Step 6: which of a JPX's atlas-transform folders to use, when there are several (NeuroInfo's exports, and the
'<stack>_edited_transforms' folders saved from the Step 6 page).

    choose_transform_folder(parent, jpx_path, folders, remembered=None, open_folder=None)

folders are atlas_view3d.find_transform_folders' (folder, number of section files, date of its newest section file).
Returns the folder (a Path), SCRATCH ("Start from scratch": no transforms; Step 6 makes a plain registration to align
with anchors, atlas_alignment.scratch_registration), or None when cancelled. With nothing found, a few words instead of a
list, and Start from scratch is the button to go on with (_ask_first_time). Otherwise a list, always, even for a single folder (so that Start from scratch,
Show in Explorer and Rename are always there): newest first by default (a heading sorts by that column; clicked again, the
other way), the folder used last time (else the first) selected, Enter or a double-click uses it. The list comes to the front
(it may be asked for from the browser, with this program's window behind it).

Unsaved edits made from scratch (never saved, so in no folder) are a row of their own, "From scratch (unsaved edits)": choosing it
returns the never-made '<stack> (from scratch)' folder they are kept under (Step 6 restores them), where the Start from scratch
button returns SCRATCH (a fresh start; the old edits are still offered back on the page). Step 6 restores a chosen folder's
unsaved edits by itself.

Right-click a folder: Show in Explorer (Finder on a Mac), and Rename... (rename_set: the folder with the .xml and
_points.csv of the same name beside it, everything Step 6 keeps about it following). The folder Step 6 has open (open_folder:
the page's Load transforms) is not renamed.

Cell detections: NeuroInfo's cell detection named X writes X_points.csv and the X_transforms folder it used side by side,
so a folder <X>_transforms with an <X>_points.csv beside it holds that detection's transforms. Its cells are counted per
marker in the background (a large file takes seconds) and shown as they come; counts are cached by the file's size and date.
"""
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, ttk

import marker_settings
from open_file_dialog import place_on_parent_monitor, sort_key
from modal import hold_input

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


# ---- the folder's set: Show in Explorer, Rename ----------------------------------------------------------------------
SHOW_LABEL = "Show in Finder" if sys.platform == "darwin" else "Show in Explorer"
_BAD_NAME = re.compile(r'[\\/:*?"<>|]')


def show_in_explorer(path):
    """The folder that holds `path`, opened with `path` selected (Explorer; Finder on a Mac; else the folder opened)."""
    path = os.path.normpath(str(path))
    if sys.platform.startswith("win"):
        subprocess.Popen(f'explorer /select,"{path}"')
    elif sys.platform == "darwin":
        subprocess.Popen(["open", "-R", path])
    else:
        subprocess.Popen(["xdg-open", os.path.dirname(path)])


def set_of(folder):
    """[(path, new-name maker)] of what is renamed with a <name>_transforms folder: itself, and the <name>.xml (a NeuroInfo
    data file: NeuroInfo pairs it with the folder by name), <name>_points.csv, <name>_summary.csv and <name>_output.xml
    (NeuroInfo's Map Experiment to Atlas writes the last two) and our detection settings beside it, those that are there."""
    folder = Path(folder)
    stem = folder.name[:-len(TRANSFORMS_SUFFIX)]
    out = [(folder, lambda s: s + TRANSFORMS_SUFFIX)]
    for tail in (".xml", POINTS_SUFFIX, "_summary.csv", "_output.xml", marker_settings.SUFFIX):
        p = folder.with_name(stem + tail)
        if p.is_file():
            out.append((p, lambda s, tail=tail: s + tail))
    return out


def clean_stem(text):
    """The name typed (without _transforms), checked: ValueError says what is wrong."""
    stem = " ".join(str(text).split())
    if stem.lower().endswith(TRANSFORMS_SUFFIX):
        stem = stem[:-len(TRANSFORMS_SUFFIX)].rstrip()
    if not stem:
        raise ValueError("Type a name.")
    if _BAD_NAME.search(stem) or stem.endswith("."):
        raise ValueError('A name can\'t have \\ / : * ? " < > | in it, or end with a dot.')
    return stem


def rename_set(folder, new_stem):
    """Renames a transforms folder, with its .xml and _points.csv (set_of), to new_stem + their endings, all or none: one
    that can't be renamed (open in NeuroInfo, a name taken) puts back those done (ValueError says why). Then what Step 6
    keeps about the folder follows it (_follow_rename). Returns the new folder."""
    folder = Path(folder)
    stem = clean_stem(new_stem)
    same = lambda a, b: os.path.normcase(os.path.abspath(str(a))) == os.path.normcase(os.path.abspath(str(b)))
    pairs = [(p, p.with_name(make(stem))) for p, make in set_of(folder)]
    taken = [t.name for p, t in pairs if t.exists() and not same(p, t)]
    if taken:
        raise ValueError(f"{', '.join(taken)} {'is' if len(taken) == 1 else 'are'} taken already. Choose another name.")
    done = []
    for p, t in pairs:
        if p.name == t.name:
            continue
        try:
            os.rename(p, t)
            done.append((p, t))
        except OSError as e:
            for a, b in reversed(done):
                try:
                    os.rename(b, a)
                except OSError:
                    pass
            if isinstance(e, PermissionError):
                raise ValueError(f"{p.name}{' (or a file in it)' if p.is_dir() else ''} is open in another program: "
                                 "NeuroInfo, if that data set is "
                                 "loaded there, or an Explorer window showing it. Close it there and try again. Nothing was "
                                 "renamed.") from None
            raise ValueError(f"Couldn't rename {p.name}: {e.strerror or e}. Nothing was renamed.") from None
    new_folder = pairs[0][1]
    _follow_rename(dict(done), folder, new_folder)
    return new_folder


def _follow_rename(moved, old, new):
    """What Step 6 keeps about a renamed folder, kept for its new name: unsaved edits made on it (filed by the folder:
    atlas_edit.autosave_key), the folder used last for each JPX, the folders Step 6 saved (so that it stays "Step 6
    (your edits)"), and the cell counts of its _points.csv."""
    norm = lambda p: os.path.normcase(os.path.abspath(str(p)))
    o, n = norm(old), str(new)
    try:
        import atlas_edit as ae
        import atlas_view3d as v3
        cache = Path(v3.CACHE_DIR)
        for p in ae._autosave_files(cache):
            try:
                doc = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(doc, dict) or "base" not in doc or "jpx" not in doc or norm(doc["base"]) != o:
                continue
            k_old, k_new = ae.autosave_key(doc["jpx"], old), ae.autosave_key(doc["jpx"], new)
            for tail in ("", "_earlier", "_level"):
                f = cache / f"atlas_edits_{k_old}{tail}.json"
                if not f.is_file():
                    continue
                try:
                    d = json.loads(f.read_text(encoding="utf-8"))
                    if isinstance(d, dict) and "base" in d:
                        d["base"] = n
                    (cache / f"atlas_edits_{k_new}{tail}.json").write_text(json.dumps(d), encoding="utf-8")
                    if k_new != k_old:
                        f.unlink()
                except (OSError, ValueError):
                    pass
    except Exception:
        pass
    try:
        import jpx_aligner as ja
        s = ja.load_settings()
        known = s.get("atlas_transforms", {})
        if isinstance(known, dict) and any(isinstance(v, str) and norm(v) == o for v in known.values()):
            ja.save_settings(atlas_transforms={k: (n if isinstance(v, str) and norm(v) == o else v) for k, v in known.items()})
        saved = [p for p in s.get("atlas_saved_folders", []) if isinstance(p, str)]
        if any(norm(p) == o for p in saved):
            ja.save_settings(atlas_saved_folders=[n if norm(p) == o else p for p in saved])
    except Exception:
        pass
    try:
        with _counts_lock:                       # (the counts are filed by the file's path, size and date)
            cache_path = _counts_cache()
            cache = json.loads(cache_path.read_text(encoding="utf-8"))
            changed = False
            for a, b in moved.items():
                if Path(a).name.endswith(POINTS_SUFFIX):
                    head = norm(a) + "|"
                    for key in [k for k in cache if k.startswith(head)]:
                        cache[norm(b) + "|" + key[len(head):]] = cache[key]
                        changed = True
            if changed:
                cache_path.write_text(json.dumps(cache), encoding="utf-8")
    except (OSError, ValueError):
        pass


def _ask_rename(parent, folder):
    """The Rename dialog: the new name (without _transforms), what is renamed with it shown as it is typed. Renames
    (rename_set) when OK'd; a refusal is said in it, to try another name. The new folder, or None."""
    folder = Path(folder)
    old = folder.name[:-len(TRANSFORMS_SUFFIX)]
    items = set_of(folder)
    dlg = tk.Toplevel(parent)
    dlg.withdraw()
    dlg.title("Rename")
    dlg.transient(parent)
    f = ttk.Frame(dlg, padding=12)
    f.pack(fill=tk.BOTH, expand=True)
    ttk.Label(f, text="New name:").pack(anchor="w")
    row = ttk.Frame(f)
    row.pack(fill=tk.X, pady=(2, 6))
    var = tk.StringVar(value=old)
    entry = ttk.Entry(row, textvariable=var, width=52)
    entry.pack(side=tk.LEFT, fill=tk.X, expand=True)
    ttk.Label(row, text=TRANSFORMS_SUFFIX, foreground="gray40").pack(side=tk.LEFT)
    listing = ttk.Label(f, justify="left", foreground="gray30")
    listing.pack(anchor="w")
    ttk.Label(f, foreground="gray30", wraplength=520, justify="left",
              text="Renamed together, as NeuroInfo pairs them by name. The section files inside keep their names (they are "
                   "named after the JPX). Unsaved Step 6 edits made on it, and \"used last time\", follow it.").pack(
        anchor="w", pady=(6, 0))
    msg = ttk.Label(f, foreground="#b00020", wraplength=520, justify="left")
    msg.pack(anchor="w", pady=(6, 0))
    result = {"folder": None}

    def show(*_):
        try:
            stem = clean_stem(var.get())
            msg.configure(text="")
        except ValueError as e:
            stem = None
            msg.configure(text=str(e))
        listing.configure(text="\n".join(f"{p.name}  \u2192  {make(stem) if stem else '?'}" for p, make in items))

    def ok(event=None):
        try:
            result["folder"] = rename_set(folder, var.get())
        except ValueError as e:
            msg.configure(text=str(e))
            return
        dlg.destroy()

    var.trace_add("write", show)
    show()
    buttons = ttk.Frame(f)
    buttons.pack(fill=tk.X, pady=(10, 0))
    ttk.Button(buttons, text="Cancel", command=dlg.destroy).pack(side=tk.RIGHT)
    ttk.Button(buttons, text="Rename", command=ok, default="active").pack(side=tk.RIGHT, padx=(0, 6))
    dlg.bind("<Return>", ok)
    dlg.bind("<Escape>", lambda e: dlg.destroy())
    place_on_parent_monitor(dlg, parent)
    dlg.deiconify()
    dlg.lift()
    entry.focus_set()
    entry.select_range(0, tk.END)
    hold_input(dlg)
    dlg.wait_window()
    return result["folder"]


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


def choose_transform_folder(parent, jpx_path, folders, remembered=None, open_folder=None):
    # (asked even for a single folder: once it was used without asking, and starting from scratch then meant loading it
    # first and Load transforms... after)
    folders = _with_remembered(folders, remembered)
    unsaved = _unsaved(jpx_path)
    if not folders and _scratch_work(unsaved) is None:
        return _ask_first_time(parent, jpx_path)
    return _ask(parent, jpx_path, folders, remembered, unsaved, open_folder)


def _scratch_button(parent, command, **options):
    """The Start from scratch button, with its hint."""
    b = ttk.Button(parent, text="Start from scratch", command=command, **options)
    try:
        from tooltip import Tooltip
        b._tip = Tooltip(b, "No transforms: every section square to the atlas (no tilt, 100% scale), centred on it and "
                            "spread along anterior-posterior at the stack's spacing. Then place anchors, and set the "
                            "cutting angle and scale. Saved as NeuroInfo's files, like any edits. A fresh start: "
                            f"to carry on with unsaved work from scratch, choose \"{SCRATCH_ROW}\" in the list instead."
                            if options.get("default") != "active" else
                            "Every section square to the atlas (no tilt, 100% scale), centred on it and spread along "
                            "anterior-posterior at the stack's spacing. Then place anchors, and set the cutting angle and scale.")
    except Exception:
        pass
    return b


def _ask_first_time(parent, jpx_path):
    """Nothing to list (the first time in Step 6, mostly): no empty table, and Start from scratch is the button to go on with (user,
    2026-12-31: with the table, that it was what to choose was not obvious)."""
    dlg = tk.Toplevel(parent)
    dlg.withdraw()
    dlg.title("Step 6: align to the atlas")
    dlg.transient(parent)
    dlg.resizable(False, False)
    f = ttk.Frame(dlg, padding=16)
    f.pack(fill=tk.BOTH, expand=True)
    ttk.Label(f, text=f"No atlas alignment of {Path(jpx_path).name} was found beside it.", wraplength=460, justify="left").pack(anchor="w")
    ttk.Label(f, text="If this is the first time you align it, start from scratch. If it was aligned before (here or in NeuroInfo), click "
                      "Another folder... and choose the folder its atlas transforms are in.",
              wraplength=460, justify="left").pack(anchor="w", pady=(8, 0))
    result = {"folder": None}

    def scratch(event=None):
        result["folder"] = SCRATCH
        dlg.destroy()

    def browse():
        folder = _browse(dlg, jpx_path)
        if folder:
            result["folder"] = folder
            dlg.destroy()

    buttons = ttk.Frame(f)
    buttons.pack(fill=tk.X, pady=(16, 0))
    ttk.Button(buttons, text="Cancel", command=dlg.destroy).pack(side=tk.RIGHT)
    start = _scratch_button(buttons, scratch, default="active")
    start.pack(side=tk.RIGHT, padx=(0, 6))
    other = ttk.Button(buttons, text="Another folder...", command=browse)
    other.pack(side=tk.LEFT, padx=(0, 24))
    _enter_presses(buttons)
    dlg.bind("<Return>", scratch)
    _show(dlg, parent, start)
    return result["folder"]


def _enter_presses(buttons):
    """Enter on a button reached with Tab presses that one, not the dialog's main button."""
    for b in buttons.winfo_children():
        b.bind("<Return>", lambda e: (e.widget.invoke(), "break")[1])


def _show(dlg, parent, focus):
    """Show the dialog on its parent's monitor, and wait until it is closed."""
    dlg.bind("<Escape>", lambda e: dlg.destroy())
    dlg.protocol("WM_DELETE_WINDOW", dlg.destroy)
    place_on_parent_monitor(dlg, parent)
    dlg.deiconify()
    dlg.lift()
    dlg.attributes("-topmost", True)                     # (in front of the browser, if that is where it was asked for)
    dlg.after(300, lambda: dlg.winfo_exists() and dlg.attributes("-topmost", False))
    dlg.focus_force()
    focus.focus_set()
    hold_input(dlg)
    dlg.wait_window()


def _ask(parent, jpx_path, folders, remembered, unsaved, open_folder=None):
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
    else:                      # (without unsaved work from scratch either: _ask_first_time)
        heading = (f"No folder of atlas transforms of {Path(jpx_path).name} was found beside it, but there is unsaved work on it, which Use "
                   "carries on with.")
    ttk.Label(f, text=heading, wraplength=760, justify="left").pack(anchor="w")
    ttk.Label(f, foreground="gray30", wraplength=760, justify="left",
              text="Newest first (by the date of the newest section file inside). Click a heading to sort by it, again for the "
                   "other way. Double-click a folder, or select it and click Use.\nCell detections: the cells in NeuroInfo's "
                   "<name>_points.csv beside a <name>_transforms folder (the detection those transforms were made "
                   "with), per marker.\n\"Unsaved edits\": atlas edits made on that folder and not saved, kept on this computer; "
                   f"choosing it brings them back (Undo on the page takes them back out). \"{SCRATCH_ROW}\": edits made from "
                   f"scratch and not saved.\nRight-click a folder: {SHOW_LABEL}, or Rename... (with its .xml and "
                   "_points.csv).").pack(anchor="w", pady=(2, 8))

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
    _scratch_button(buttons, scratch).pack(side=tk.RIGHT, padx=(0, 6))
    ttk.Button(buttons, text="Another folder...", command=browse).pack(side=tk.LEFT)
    tree.bind("<Double-1>", lambda e: use() if tree.identify_row(e.y) else None)

    # right-click: Show in Explorer, Rename... (not the folder Step 6 has open: its saves and unsaved edits go to it)
    menu = tk.Menu(dlg, tearoff=0)

    def rename(iid):
        folder = rows[iid][0]
        new = _ask_rename(dlg, folder)
        hold_input(dlg)                                   # (the rename dialog had it)
        if new is None:
            return
        _, values, stamp = rows[iid]
        values = dict(values, name=Path(new).name + values["name"][len(Path(folder).name):])
        rows[iid] = (Path(new), values, stamp)
        tree.item(iid, values=[values[k] for k in keys])

    def popup(event):
        iid = tree.identify_row(event.y)
        if not iid:
            return
        tree.selection_set(iid)
        tree.focus(iid)
        folder = rows[iid][0]
        real = iid != "scratch" and Path(folder).is_dir()
        is_open = open_folder is not None and same(folder, open_folder)
        menu.delete(0, "end")
        menu.add_command(label=SHOW_LABEL, state="normal" if real else "disabled",
                         command=lambda: show_in_explorer(folder))
        menu.add_command(label="Rename..." + ("   (open in Step 6 now: load other transforms first)" if is_open else ""),
                         state="normal" if real and Path(folder).name.endswith(TRANSFORMS_SUFFIX) and not is_open
                         else "disabled", command=lambda: rename(iid))
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    tree.bind("<Button-3>", popup)
    if sys.platform == "darwin":                         # (a Mac: the right button is 2; Control-click as well)
        tree.bind("<Button-2>", popup)
        tree.bind("<Control-Button-1>", popup)
    dlg.bind("<Return>", use)
    _enter_presses(buttons)
    _show(dlg, parent, tree)
    stop.set()                                           # (the counting stops after the file it is on; its count is cached)
    return result["folder"]

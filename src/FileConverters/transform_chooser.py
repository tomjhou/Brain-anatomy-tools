"""Step 6: which of a JPX's atlas-transform folders to use, when there are several (NeuroInfo's exports, and the
'<stack>_edited_transforms' folders saved from the Step 6 page).

    choose_transform_folder(parent, jpx_path, folders, remembered=None, always_ask=False)

folders are atlas_view3d.find_transform_folders' (folder, number of section files, date of its newest section file).
Returns the folder (a Path), or None when cancelled. With no folder found, the folder is browsed for; with exactly one
(and nothing else remembered), that one is used without asking. Otherwise a list: newest first by default (a heading
sorts by that column; clicked again, the other way), the folder used last time selected, Enter or a double-click uses it.
always_ask (the Step 6 page's Load transforms): the list even for a single folder. The list comes to the front (it may be asked
for from the browser, with this program's window behind it).
"""
import os
import time
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, ttk

from open_file_dialog import place_on_parent_monitor, sort_key

COLUMNS = [  # (key, heading, width, anchor)
    ("name", "Folder", 260, "w"), ("kind", "Made by", 150, "w"), ("sections", "Sections", 70, "e"),
    ("when", "Last changed", 140, "w"), ("where", "Location (beside the JPX)", 260, "w")]


def _kind(folder):
    return "Step 6 (your edits)" if folder.name.lower().endswith("_edited_transforms") else "NeuroInfo"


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


def choose_transform_folder(parent, jpx_path, folders, remembered=None, always_ask=False):
    folders = _with_remembered(folders, remembered)
    if not folders:
        return _browse(parent, jpx_path)
    if len(folders) == 1 and not always_ask:
        return Path(folders[0][0])
    return _ask(parent, jpx_path, folders, remembered)


def _ask(parent, jpx_path, folders, remembered):
    base = Path(jpx_path).parent
    dlg = tk.Toplevel(parent)
    dlg.withdraw()
    dlg.title("Step 6: which atlas transforms?")
    dlg.transient(parent)
    f = ttk.Frame(dlg, padding=12)
    f.pack(fill=tk.BOTH, expand=True)
    ttk.Label(f, text=(f"{len(folders)} folders hold" if len(folders) > 1 else "One folder holds")
              + f" atlas transforms of {Path(jpx_path).name}. Which one should be shown?",
              wraplength=760, justify="left").pack(anchor="w")
    ttk.Label(f, foreground="gray30", wraplength=760, justify="left",
              text="Newest first (by the date of the newest section file inside). Click a heading to sort by it, again for the "
                   "other way. Double-click a folder, or select it and click Use.").pack(anchor="w", pady=(2, 8))

    holder = ttk.Frame(f)
    holder.pack(fill=tk.BOTH, expand=True)
    keys = [c[0] for c in COLUMNS]
    tree = ttk.Treeview(holder, columns=keys, show="headings", selectmode="browse", height=min(max(len(folders), 4), 12))
    bar = ttk.Scrollbar(holder, orient="vertical", command=tree.yview)
    tree.configure(yscrollcommand=bar.set)
    tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
    bar.pack(side=tk.RIGHT, fill=tk.Y)

    rows = {}           # item id -> (folder, values, the date as a number)
    remembered_id = None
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
        values = {"name": name, "kind": _kind(folder), "sections": "" if n is None else str(n),
                  "when": time.strftime("%Y-%m-%d %H:%M", time.localtime(mtime)) if mtime else "", "where": where}
        rows[str(i)] = (folder, values, mtime or 0)
        tree.insert("", "end", iid=str(i), values=[values[k] for k in keys])

    order = {"key": "when", "down": True}           # (newest first)

    def resort():
        key, down = order["key"], order["down"]
        ids = sorted(rows, key=(lambda i: rows[i][2]) if key == "when" else (lambda i: sort_key(rows[i][1][key])), reverse=down)
        for pos, i in enumerate(ids):
            tree.move(i, "", pos)
        for k, text, *_ in COLUMNS:
            tree.heading(k, text=text + (("  ▼" if down else "  ▲") if k == key else ""))

    def sort_by(key):
        order["down"] = not order["down"] if order["key"] == key else key == "when"   # (dates: newest first on the first click)
        order["key"] = key
        resort()

    for key, heading, width, anchor in COLUMNS:
        tree.heading(key, text=heading, command=lambda k=key: sort_by(k))
        tree.column(key, width=width, anchor=anchor, stretch=key in ("name", "where"))
    resort()
    first = remembered_id if remembered_id is not None else tree.get_children()[0]
    tree.selection_set(first)
    tree.focus(first)
    tree.see(first)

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

    buttons = ttk.Frame(f)
    buttons.pack(fill=tk.X, pady=(10, 0))
    ttk.Button(buttons, text="Cancel", command=dlg.destroy).pack(side=tk.RIGHT)
    ttk.Button(buttons, text="Use", command=use, default="active").pack(side=tk.RIGHT, padx=(0, 6))
    ttk.Button(buttons, text="Another folder...", command=browse).pack(side=tk.LEFT)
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
    return result["folder"]

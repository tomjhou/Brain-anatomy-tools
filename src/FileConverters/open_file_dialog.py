"""A reusable "open a saved file" dialog for Tk programs: a toggle at the top picks one of two panels, and Open acts on the panel that is showing.

  Recent <things>       a list of the recently used files (with optional extra columns, filled in by a background thread), double-click opens, a heading sorts,
                        a right-click offers Open folder (the file's folder in Explorer / Finder, the file selected) and, if the caller can, Rename
  Browse for a <thing>  a "Choose file" button (a file accepted in its system dialog is returned at once), a box for a typed or pasted path,
                        and an area a file can be dragged onto from Explorer

The module knows nothing about any program: it is given the recent paths and a few optional callbacks, and returns what was chosen. It does not
open the file, check that it exists or remember anything (the caller keeps its own list of recent files), so it can be used as it is by any program.
Dragging needs tkinterdnd2 and a window made with it (TkinterDnD.Tk); without that the dialog works the same, minus the dragging.

    from open_file_dialog import ask_open_file
    result = ask_open_file(root, recent_paths, title="Open saved project", noun="project", filetypes=[("Projects", "*.json"), ("All files", "*.*")],
                           columns=[("name", "Project", 280, "w", True), ("sections", "Sections", 110, "e", False), ("folder", "Folder", 400, "w", True)],
                           details=lambda path: {"sections": count(path)}, on_remove=forget_recent, allow_delete=True)
    if result:
        path, from_list = result
"""
import os
import queue
import re
import threading
import tkinter as tk
import tkinter.font as tkfont
from tkinter import filedialog, messagebox, ttk

from color_button import ColorButton
from tooltip import HeadingTips, monitor_area
from modal import hold_input

SELECTED_BG = "#2f6fd4"      # the toggle button of the panel showing
IDLE_BG = "#e8e8e8"
IDLE_HOVER_BG = "#d8d8d8"
DEFAULT_COLUMNS = (("name", "File", 280, "w", True), ("folder", "Folder", 400, "w", True))


def place_on_parent_monitor(dlg, parent, dy=100, margin=8):
    """Put the built dialog in the horizontal middle of the parent's monitor (its work area, without the taskbar), dy below
    the parent's top; moved up where it would stick out at the bottom, never past the monitor's edges. Monitors to the left
    of the main one have negative x (see CLAUDE.md), so no clamping at 0."""
    dlg.update_idletasks()
    w, h = dlg.winfo_reqwidth(), dlg.winfo_reqheight()
    px, py = parent.winfo_rootx(), parent.winfo_rooty()
    left, top, right, bottom = monitor_area(parent, px + parent.winfo_width() // 2, py + parent.winfo_height() // 2)
    x = max(left + margin, min(left + (right - left - w) // 2, right - w - margin))
    y = max(top + margin, min(py + dy, bottom - h - margin))
    dlg.geometry(f"+{int(x)}+{int(y)}")


def open_enclosing_folder(path):
    """The folder a file is in, in Windows Explorer with the file selected (Finder on macOS; the file manager elsewhere).
    A file that is gone: its folder alone, if that is still there. Returns False if neither is."""
    import subprocess
    import sys
    path = os.path.normpath(path)
    folder = os.path.dirname(path)
    there = os.path.exists(path)
    if not there and not os.path.isdir(folder):
        return False
    if sys.platform == "win32":
        # (explorer's exit status says failure even when it works: not checked)
        subprocess.Popen(f'explorer /select,"{path}"' if there else ["explorer", folder])
    elif sys.platform == "darwin":
        subprocess.Popen(["open", "-R", path] if there else ["open", folder])
    else:
        subprocess.Popen(["xdg-open", folder])
    return True


def sort_key(text):
    """How the list sorts a cell: numbers by their value, the rest by its letters, ignoring case ("9 of 10" before "10 of 10", "2026-05-24
    20:42" by date and time, "Image 2" before "Image 10")."""
    parts = re.split(r"(\d+(?:\.\d+)?)", text.replace(",", "").lower())
    return [(0, float(p), "") if i % 2 else (1, 0.0, p) for i, p in enumerate(parts) if p]


def share_width(total, needs, bases, stretch, least=40):
    """The columns' widths, adding up to `total`: each gets the width its text needs (needs) when there is room for them all, the rest
    going to the stretching columns (in proportion to their usual widths, bases); when there isn't, the short ones still get theirs and
    the long ones share what is left equally (each cut to the same width, the "water level"), none below `least`."""
    n = len(needs)
    needs = [max(least, int(w)) for w in needs]
    if total >= sum(needs):
        grow = [i for i in range(n) if stretch[i]] or list(range(n))
        spare, weight = total - sum(needs), sum(bases[i] for i in grow) or 1
        widths = list(needs)
        for i in grow:
            widths[i] += int(spare * bases[i] / weight)
    else:
        lo, hi = least, max(needs)
        while hi - lo > 1:                       # (the level: the widest a column may be, so that they all fit)
            mid = (lo + hi) // 2
            lo, hi = (mid, hi) if sum(min(w, mid) for w in needs) <= total else (lo, mid)
        widths = [min(w, lo) for w in needs]
    left = total - sum(widths)                   # (rounding: to the widest stretching column, so the list is filled exactly)
    if left > 0:
        widths[max(range(n), key=lambda i: (stretch[i], widths[i]))] += left
    return widths


def ask_new_name(parent, path, ending, rename, noun="file"):
    """Ask for another name for the file at `path` (its `ending` is shown after the box, and stays) and call rename(path, stem);
    a ValueError or OSError it raises is shown, to try another. Returns the new path, or None if cancelled."""
    name = os.path.basename(path)
    old = name[:len(name) - len(ending)] if ending else name
    result = []
    dlg = tk.Toplevel(parent)
    dlg.withdraw()
    dlg.title(f"Rename {noun}")
    dlg.transient(parent)
    f = ttk.Frame(dlg, padding=12)
    f.pack(fill=tk.BOTH, expand=True)
    ttk.Label(f, text="New name:").pack(anchor="w")
    row = ttk.Frame(f)
    row.pack(fill=tk.X, pady=(2, 0))
    var = tk.StringVar(dlg, old)
    entry = ttk.Entry(row, textvariable=var, width=52)
    entry.pack(side=tk.LEFT, fill=tk.X, expand=True)
    ttk.Label(row, text=ending).pack(side=tk.LEFT)
    msg = ttk.Label(f, foreground="#b00020", wraplength=480, justify=tk.LEFT)
    msg.pack(anchor="w", pady=(6, 0))
    var.trace_add("write", lambda *_: msg.configure(text=""))

    def ok(event=None):
        stem = var.get().strip()
        if ending and stem.lower().endswith(ending.lower()):       # (typed or pasted with its ending)
            stem = stem[:-len(ending)].rstrip()
        if stem != old:
            try:
                if not stem:
                    raise ValueError("Type a name.")
                if re.search(r'[\\/:*?"<>|\x00-\x1f]', stem):
                    raise ValueError('A name can\'t have \\ / : * ? " < > | in it.')
                result.append(rename(path, stem))
            except (ValueError, OSError) as e:
                msg.configure(text=str(e))
                return "break"
        dlg.destroy()
        return "break"
    buttons = ttk.Frame(f)
    buttons.pack(fill=tk.X, pady=(10, 0))
    ttk.Button(buttons, text="Cancel", command=dlg.destroy).pack(side=tk.RIGHT)
    ttk.Button(buttons, text="Rename", command=ok, default="active").pack(side=tk.RIGHT, padx=(0, 6))
    entry.bind("<Return>", ok)
    dlg.bind("<Escape>", lambda e: dlg.destroy())
    place_on_parent_monitor(dlg, parent)
    dlg.deiconify()
    dlg.lift()
    entry.focus_set()
    entry.select_range(0, tk.END)
    entry.icursor(tk.END)
    hold_input(dlg)
    dlg.wait_window()
    return result[0] if result else None


def ask_open_file(parent, recent, *, title="Open", noun="file", filetypes=(("All files", "*.*"),), columns=DEFAULT_COLUMNS, details=None,
                  on_remove=None, allow_delete=False, delete_note="", drop=True, initial_dir=None, heading_tips=None,
                  multiple=False, on_rename=None, rename_ending=None):
    """Show the dialog over `parent` and wait for it. Returns (path, from_list) for the file chosen (from_list: it was picked in the list, not
    typed, browsed for or dropped), or None if the dialog was cancelled.

    recent        the recently used paths, newest first (the list is shown first when it is not empty)
    noun          what a file is called in the dialog's words ("project", "recording", ...)
    filetypes     for the Browse button's file dialog
    columns       the list's columns: (key, heading, width, anchor, stretches). The keys "name" and "folder" are filled in from the path; any
                  other key is filled in from `details`
    details       details(path) -> {key: text}, called for each recent file in a background thread (reading a file can be slow, on a network
                  drive) while the dialog is already up, those in view first, until it is closed; an OSError makes the row's last detail column read "(missing)". It may
                  also return "moved_to": the file is at that path now (found again after a rename): the row then names it, and
                  choosing the row returns it
    on_remove     on_remove(path): the caller forgets that path; when given, the dialog has a "Remove from list" button (and it is called after a
                  file is deleted too)
    allow_delete  show a "Delete file" button: the file is deleted from the disk, after asking
    delete_note   a few words after the Delete button's text, e.g. "raw files remain intact"
    drop          allow a file to be dragged in from Windows Explorer (if tkinterdnd2 and the window allow it)
    initial_dir   where the Browse dialog starts (default: the folder of the newest recent file)
    heading_tips  {column key: text}: a note shown when the pointer rests on that column's heading (what the column means)
    multiple      several files can be selected in the list (Ctrl- or Shift-click, Ctrl+A): the result is then a list of (path, from_list), in the
                  list's order (or None). Remove from list takes all that are selected
    on_rename     on_rename(path, stem) -> the new path: the caller renames that file (and whatever goes by its name); when given, the right-click
                  menu has Rename. A ValueError or OSError it raises is shown in the rename dialog, to try another name
    rename_ending rename_ending(path): the end of its name that stays (default: its extension), or None if that file can't be renamed here"""
    paths = list(recent)
    a_noun = ("an " if noun[:1].lower() in "aeiou" else "a ") + noun          # ("an experiment", "a project")
    dlg = tk.Toplevel(parent)
    dlg.withdraw()                     # (shown once built and placed: see place_on_parent_monitor)
    r, g, b = dlg.winfo_rgb(dlg.cget("background"))
    light = (0.299 * r + 0.587 * g + 0.114 * b) / 65535 > 0.5         # (the program may use a dark theme: greys that read on it)
    muted, hint = ("#555555", "gray30") if light else ("#a8a8a8", "#b8b8b8")
    dlg.title(title)
    dlg.transient(parent)
    dlg.geometry(f"+{parent.winfo_rootx() + 120}+{parent.winfo_rooty() + 100}")
    mode = tk.StringVar(dlg, "recent" if paths else "browse")
    toggle = ttk.Frame(dlg, padding=(10, 10, 10, 6))
    toggle.pack(fill=tk.X)
    toggle_buttons = {}
    panels = ttk.Frame(dlg, padding=(10, 0))
    panels.pack(fill=tk.BOTH, expand=True)
    recent_panel = ttk.Frame(panels)
    browse_panel = ttk.Frame(panels)

    # ---- the file panel
    var_file = tk.StringVar(dlg)
    top = ttk.Frame(browse_panel)
    top.pack(fill=tk.X, pady=(6, 0))

    def browse():
        start = initial_dir or (os.path.dirname(paths[0]) if paths else "")
        file = filedialog.askopenfilename(parent=dlg, title=title, initialdir=start or None, filetypes=list(filetypes))
        if file:
            var_file.set(os.path.normpath(file))
            choose()                    # (accepted in the system dialog: opened at once, with no second Open here)
    ttk.Button(top, text="Choose file", command=browse).pack(side=tk.LEFT)
    entry = ttk.Entry(top, textvariable=var_file, width=70)
    entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(6, 0))
    drop_note = tk.Label(browse_panel, text=f"...or drag {a_noun}{'' if noun == 'file' else ' file'} here from Windows Explorer", relief=tk.GROOVE, bd=2, fg=muted, height=5)
    drop_note.pack(fill=tk.BOTH, expand=True, pady=(10, 4))
    if drop:
        try:
            from tkinterdnd2 import DND_FILES

            def dropped(event):
                names = parent.tk.splitlist(event.data)
                if names:
                    var_file.set(os.path.normpath(names[0]))
                return event.action
            for target in (browse_panel, drop_note, entry):
                target.drop_target_register(DND_FILES)
                target.dnd_bind("<<Drop>>", dropped)
        except Exception as e:                               # (no tkinterdnd2, or the window was not made with it)
            print(f"Dragging a file into the dialog is not available ({e}).", flush=True)

    # ---- the recent-files panel
    keys = [c[0] for c in columns]
    detail_keys = [k for k in keys if k not in ("name", "folder")]
    holder = ttk.Frame(recent_panel)      # (its size doesn't follow the list's widths, set by fit_columns: else the dialog would shrink to them)
    tree = ttk.Treeview(holder, columns=keys, show="headings", selectmode="extended" if multiple else "browse", height=min(max(len(paths), 4), 12))
    headings = {c[0]: c[1] for c in columns}
    order = {"key": None, "down": False}            # (the column the list is sorted by: None, the recent order, newest first)

    def sort_by(key):
        """A heading clicked: the list sorted by that column; clicked again, the other way; a third time, back to the recent order."""
        if order["key"] != key:
            order["key"], order["down"] = key, False
        elif not order["down"]:
            order["down"] = True
        else:
            order["key"] = None
        resort()

    def resort():
        key = order["key"]
        rows = list(range(len(paths)))
        if key is not None:
            blank = [i for i in rows if tree.exists(str(i)) and tree.set(str(i), key) in ("", "...")]
            rows = sorted((i for i in rows if i not in blank), key=lambda i: sort_key(tree.set(str(i), key)) if tree.exists(str(i)) else (),
                          reverse=order["down"]) + blank       # (not known yet, or empty: last, either way)
        for n, i in enumerate(i for i in rows if tree.exists(str(i))):
            tree.move(str(i), "", n)
        for k, text in headings.items():
            tree.heading(k, text=text + (("  ▼" if order["down"] else "  ▲") if k == key else ""))
        sel = tree.selection()
        if sel:
            tree.see(sel[0])

    for key, heading, width, anchor, stretch in columns:
        tree.heading(key, text=heading, command=lambda k=key: sort_by(k))
        tree.column(key, width=width, anchor=anchor, stretch=False)     # (the widths are shared out by fit_columns, not by the Treeview)
    if heading_tips:
        HeadingTips(tree, heading_tips)
    cell_font = tkfont.nametofont(ttk.Style(dlg).lookup("Treeview", "font") or "TkDefaultFont")
    head_font = tkfont.nametofont(ttk.Style(dlg).lookup("Treeview.Heading", "font") or "TkHeadingFont")
    fitted = {"total": None, "needs": None}
    text_widths = {}                                # (each text measured once: the list can be long)

    def text_width(text):
        if text not in text_widths:
            text_widths[text] = cell_font.measure(text)
        return text_widths[text]

    def fit_columns(event=None):
        """Share the list's width among the columns by what their text needs (see share_width): widening the window widens the columns
        whose text is cut off first. Again when the window is resized, and when the details come in."""
        try:
            total = tree.winfo_width()
            if total < 50:
                return
            needs = []
            for key, heading, *_ in columns:
                texts = [tree.set(i, key) for i in tree.get_children()]
                needs.append(max([head_font.measure(heading + "  ▼") + 16] + [text_width(t) + 14 for t in texts]))
            if (total, needs) == (fitted["total"], fitted["needs"]):
                return
            fitted["total"], fitted["needs"] = total, needs
            widths = share_width(total - 4, needs, [c[2] for c in columns], [c[4] for c in columns])
            for (key, *_), w in zip(columns, widths):
                tree.column(key, width=w)
        except tk.TclError:
            pass                                     # (the dialog was closed)
    tree.bind("<Configure>", fit_columns, add="+")

    def row_values(path, fill):
        return tuple(os.path.basename(path) if k == "name" else os.path.dirname(path) if k == "folder" else fill for k in keys)
    # The dialog comes up at once, from the names alone; the details are filled in, row by row, by a thread.
    for i, p in enumerate(paths):
        tree.insert("", tk.END, iid=str(i), values=row_values(p, "..."))
    found = queue.Queue()
    closed = threading.Event()
    in_view = [[]]                                  # (the rows in view, noted by show_details: Tk isn't asked from the thread)

    def note_view():
        rows = tree.get_children()
        top, bottom = tree.yview()
        in_view[0] = [int(i) for i in rows[int(top * len(rows)):int(bottom * len(rows)) + 1]]

    def read_details(rows=None):
        left = dict.fromkeys(range(len(paths)) if rows is None else rows)
        while left and not closed.is_set():
            i = next((i for i in in_view[0] if i in left), next(iter(left)))
            del left[i]
            p = paths[i]
            try:
                found.put((i, p, details(p) if details else {}))
            except OSError:
                found.put((i, p, {k: "" for k in detail_keys} | ({detail_keys[-1]: "(missing)"} if detail_keys else {})))
            except Exception:
                found.put((i, p, {k: "" for k in detail_keys}))

    if detail_keys:
        threading.Thread(target=read_details, daemon=True).start()

        def show_details():
            changed = False
            try:
                note_view()
                while True:
                    i, p, values = found.get_nowait()
                    if p != paths[i]:
                        continue                         # (read under the name it had before a rename here: read again since)
                    moved = values.get("moved_to")
                    if moved and tree.exists(str(i)):
                        paths[i] = moved
                        for k, text in zip(keys, row_values(moved, "")):
                            if k in ("name", "folder"):
                                tree.set(str(i), k, text)
                    if tree.exists(str(i)):
                        for k in detail_keys:
                            tree.set(str(i), k, values.get(k, ""))
                        changed = True
            except queue.Empty:
                pass
            except tk.TclError:
                return                                   # (the dialog was closed)
            if changed and order["key"] in detail_keys:
                resort()                                 # (sorted by a detail still coming in: the new ones put in their place)
            if changed:
                fit_columns()                            # (their widths, for the new texts)
            if dlg.winfo_exists():
                dlg.after(100, show_details)
        dlg.after(50, show_details)
    scroll = ttk.Scrollbar(holder, orient=tk.VERTICAL, command=tree.yview)
    tree.configure(yscrollcommand=scroll.set)
    if len(paths) > int(tree.cget("height")):
        scroll.pack(side=tk.RIGHT, fill=tk.Y)
    tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
    holder.configure(width=tree.winfo_reqwidth() + (scroll.winfo_reqwidth() if scroll.winfo_manager() else 0), height=tree.winfo_reqheight())
    holder.pack_propagate(False)
    holder.pack(fill=tk.BOTH, expand=True)
    right_click = "open its folder" if on_rename is None else "rename it or open its folder"
    ttk.Label(recent_panel, text=(f"Double-click {a_noun}, or select one or more (Ctrl-click or Shift-click) and click Open. Right-click one to {right_click}. Click a "
                                       "heading to sort by it (again: the other way; a third time: the recent order).") if multiple else f"Double-click {a_noun}, or select it and click Open. Right-click it to {right_click}. Click a heading to sort by "
                                    "it (again: the other way; a third time: the recent order).", foreground=hint, wraplength=760, justify=tk.LEFT).pack(anchor="w", pady=(4, 0))
    if paths:
        tree.selection_set("0")
        tree.focus("0")
    chosen = []                                             # [(path, from the list)]

    def choose(event=None):
        if mode.get() == "browse":
            typed = var_file.get().strip().strip('"')
            if not typed:
                return
            chosen.append((typed, False))
        else:
            sel = tree.selection()
            if not sel:
                return
            chosen.extend((paths[int(i)], True) for i in tree.get_children() if i in sel)
        dlg.destroy()
    entry.bind("<Return>", choose)
    tree.bind("<Double-1>", lambda e: choose() if tree.identify_row(e.y) else None)       # (not on a heading: that sorts)
    tree.bind("<Return>", choose)

    # a right-click on a row: that row selected, and a menu (Open folder: the file's folder in Explorer / Finder; Remove from list: as
    # the button below)
    menu = tk.Menu(dlg, tearoff=False)

    def clicked_row():
        sel = tree.selection()
        return tree.focus() if tree.focus() in sel else sel[0] if sel else None         # (the one right-clicked)

    def ending_of(path):
        return rename_ending(path) if rename_ending else os.path.splitext(path)[1]

    def rename():
        row = clicked_row()
        if not row:
            return
        i = int(row)
        ending = ending_of(paths[i])
        if ending is None:
            return
        new = ask_new_name(dlg, paths[i], ending, on_rename, noun)
        if not new:
            return
        paths[i] = new
        for k, text in zip(keys, row_values(new, "...")):
            tree.set(row, k, text)
        if detail_keys:
            threading.Thread(target=read_details, args=([i],), daemon=True).start()
        if order["key"]:
            resort()
        fit_columns()
        tree.focus_set()

    def open_folder():
        row = clicked_row()
        if row and not open_enclosing_folder(paths[int(row)]):
            messagebox.showerror("Can't open folder", f"This folder no longer exists:\n{os.path.dirname(paths[int(row)])}",
                                 parent=dlg)
    menu.add_command(label="Open folder", command=open_folder)
    if on_rename:
        menu.add_command(label="Rename...", command=rename)
    if on_remove:
        menu.add_command(label="Remove from list", command=lambda: forget())

    def row_menu(event):
        row = tree.identify_row(event.y)
        if not row:
            return
        if row not in tree.selection():         # (one of several selected: they stay so)
            tree.selection_set(row)
        tree.focus(row)
        if on_rename:
            menu.entryconfigure("Rename...", state="normal" if ending_of(paths[int(row)]) is not None else "disabled")
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()
    tree.bind("<Button-3>", row_menu)
    if dlg.tk.call("tk", "windowingsystem") == "aqua":       # (macOS: the right button is Button-2 there, or Control-click)
        tree.bind("<Button-2>", row_menu)
        tree.bind("<Control-Button-1>", row_menu)

    def forget():
        for i in tree.selection():
            on_remove(paths[int(i)])
            tree.delete(i)

    def delete():
        sel = tree.selection()
        if not sel:
            return
        p = paths[int(sel[0])]
        if not messagebox.askyesno(f"Delete {noun}", f"Delete the {noun} file{chr(10)}{chr(10)}{p}{chr(10)}{chr(10)}from the disk? Only this file goes"
                                   + (f" ({delete_note})" if delete_note else "") + ". This can't be undone.", icon="warning", default="no", parent=dlg):
            return
        try:
            if os.path.isfile(p):
                os.remove(p)
        except OSError as e:
            messagebox.showerror("Can't delete", str(e), parent=dlg)
            return
        if on_remove:
            on_remove(p)
        tree.delete(sel[0])

    # ---- the buttons below: Remove / Delete belong to the list, so they show with it only
    bar = ttk.Frame(dlg, padding=10)
    bar.pack(fill=tk.X)
    list_buttons = ttk.Frame(bar)
    list_buttons.pack(side=tk.LEFT)
    if on_remove:
        ttk.Button(list_buttons, text=f"Remove {noun} from list", command=forget).pack(side=tk.LEFT)
    if allow_delete:
        ttk.Button(list_buttons, text=f"Delete {noun} file" + (f" ({delete_note})" if delete_note else ""), command=delete).pack(side=tk.LEFT, padx=8)
    ttk.Button(bar, text="Cancel", command=dlg.destroy).pack(side=tk.RIGHT)       # (packed first: the rightmost)
    open_button = ttk.Button(bar, text="Open", command=choose)
    open_button.pack(side=tk.RIGHT, padx=(0, 8))

    def label_open(event=None):
        n = len(tree.selection()) if mode.get() == "recent" else 1
        open_button.configure(text=f"Open {n} {noun}s" if n > 1 else "Open")
    if multiple:
        tree.bind("<<TreeviewSelect>>", label_open, add="+")
        for key in ("<Control-a>", "<Command-a>") if dlg.tk.call("tk", "windowingsystem") == "aqua" else ("<Control-a>",):
            tree.bind(key, lambda e: (tree.selection_set(tree.get_children()), "break")[1])

    # ---- the toggle: the panel showing is the one Open acts on
    def show_mode(which):
        mode.set(which)
        for key, button in toggle_buttons.items():
            on = key == which
            button.configure(bg=SELECTED_BG if on else IDLE_BG, fg="white" if on else "black", relief=tk.SUNKEN if on else tk.RAISED,
                             activebackground=SELECTED_BG if on else IDLE_HOVER_BG, activeforeground="white" if on else "black")
        recent_panel.pack_forget()
        browse_panel.pack_forget()
        if which == "recent":
            recent_panel.pack(fill=tk.BOTH, expand=True)
            list_buttons.pack(side=tk.LEFT)
            tree.focus_set()
        else:
            browse_panel.pack(fill=tk.BOTH, expand=True)
            list_buttons.pack_forget()
            entry.focus_set()
        label_open()
    for key, text in (("recent", f"Recent {noun}s"), ("browse", f"Browse for {a_noun}")):
        b = ColorButton(toggle, text=text, font=("Segoe UI", 10, "bold"), bd=2, padx=16, pady=4, cursor="hand2", command=lambda k=key: show_mode(k))
        b.pack(side=tk.LEFT, padx=(0, 6))
        toggle_buttons[key] = b
    show_mode(mode.get())
    dlg.bind("<Escape>", lambda e: dlg.destroy())
    place_on_parent_monitor(dlg, parent)
    dlg.deiconify()
    hold_input(dlg)
    parent.wait_window(dlg)
    closed.set()
    return (chosen if multiple else chosen[0]) if chosen else None

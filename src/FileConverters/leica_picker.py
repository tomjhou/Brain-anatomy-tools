"""Step 1 of the Section Assembler, for a Leica LAS X project (.xlef): which of its images to add, in a tree of its folders.

    choose_images(parent, xlef_path, thumb)   -> [.xlif path, ...] in the chosen order, or None if cancelled

The tree is the project's own (sequences, then a folder per brain, its images), each line with a tick box: ticking a folder ticks
every image under it that can be used (a click on a line ticks or unticks it; a folder's box ticks all its images, or unticks them
all when all are ticked). The top line, the project itself (not in rows(): the tree's own, kept open), has a box for every
usable image in the project, folders or not (a project with no folders has no folder box to do it); Ctrl+A does the same. Shift+click on an image: every image from the one
clicked before to this one (as shown: not those in closed folders) is ticked, or unticked, as that one was left. Columns: size, channels, pixel size; images the assembler can't take (not stitched, a z-stack, unreadable)
are greyed out with the reason, and can't be ticked. Clicking an image shows its thumbnail (thumb(xlif) -> RGB uint8 array, made in
the background). Order: as listed in the project (LAS X's order), or by the number in each image's name (where the project lists
them in the order they were scanned, e.g. two slides scanned in turn: section 1, 8, 2, 9, ...).

No Tk in the functions above choose_images (rows, order_selection, check_selection, ids_between): they are what the tests exercise.
"""
import os
import re
import threading
import tkinter as tk
from tkinter import messagebox, ttk

import leica_images as li
from modal import hold_input

ORDERS = (("listed", "As listed in the project"), ("number", "By the number in each image's name"))
BOX_OFF, BOX_ON, BOX_SOME = "☐", "☑", "▣"


def rows(root):
    """The project's tree as rows, in its order: dicts {id, parent, name, kind ("folder"/"image"), path, depth, usable, why, size,
    channels, pixel_um, entry}."""
    out = []

    def walk(node, parent, depth):
        for i, c in enumerate(getattr(node, "children", ())):
            rid = f"{parent}/{i}" if parent else str(i)
            if li.is_image(c):
                why = li.why_not(c)
                out.append({"id": rid, "parent": parent, "name": c.name, "kind": "image", "path": c.path, "depth": depth,
                            "usable": not why, "why": why, "size": (c.width, c.height), "channels": len(c.channels),
                            "pixel_um": float(c.pixel_um or 0.0), "entry": c})
            else:
                out.append({"id": rid, "parent": parent, "name": c.name, "kind": "folder", "path": getattr(c, "path", ""),
                            "depth": depth, "usable": True, "why": "", "size": None, "channels": None, "pixel_um": None, "entry": c})
                walk(c, rid, depth + 1)
    walk(root, "", 0)
    return out


def _number(name):
    """The (last) number in an image's name, for ordering ("section 12" -> 12); None if it has none."""
    found = re.findall(r"\d+", name)
    return int(found[-1]) if found else None


def order_selection(all_rows, ticked, mode="listed"):
    """The ticked images' paths in order: folder by folder as the project lists them; within a folder as listed, or (mode "number") by
    the number in each name (names without a number keep their place after the numbered ones)."""
    by_folder, folders = {}, []
    for r in all_rows:
        if r["kind"] == "image" and r["id"] in ticked and r["usable"]:
            if r["parent"] not in by_folder:
                by_folder[r["parent"]] = []
                folders.append(r["parent"])
            by_folder[r["parent"]].append(r)
    out = []
    for f in folders:
        items = by_folder[f]
        if mode == "number":
            items = sorted(enumerate(items), key=lambda p: (_number(p[1]["name"]) is None, _number(p[1]["name"]) or 0, p[0]))
            items = [r for _, r in items]
        out += [r["path"] for r in items]
    return out


def check_selection(all_rows, ticked):
    """Problems with the ticked images as a whole: [] if none, else short texts (all must have the same pixel size and channels,
    as the assembler's stack needs; images from several folders are noted, a project being usually one brain)."""
    chosen = [r for r in all_rows if r["kind"] == "image" and r["id"] in ticked and r["usable"]]
    if not chosen:
        return ["No image is ticked."]
    problems = []
    # (the same pixel size within 1%, as the assembler's stack takes it: section_project.build_stack)
    px = sorted({r["pixel_um"] for r in chosen})
    nch = sorted({r["channels"] for r in chosen})
    if px and px[0] > 0 and px[-1] / px[0] - 1 > 0.01:
        problems.append("They don't all have the same pixel size (" + ", ".join(sorted({f"{p:.4g} µm" for p in px})) + ").")
    if len(nch) > 1:
        problems.append("They don't all have the same number of channels (" + ", ".join(str(n) for n in nch) + ").")
    return problems


def ids_between(all_rows, a, b, shown=lambda r: True):
    """The usable images from image a to image b (either way round, both included), in the listed order, of those shown."""
    order = [r["id"] for r in all_rows if r["kind"] == "image" and r["usable"] and shown(r)]
    if a not in order or b not in order:
        return [b] if b in order else []
    i, j = sorted((order.index(a), order.index(b)))
    return order[i:j + 1]


def folders_of(all_rows, ticked):
    names = {r["id"]: r["name"] for r in all_rows if r["kind"] == "folder"}
    return sorted({names.get(r["parent"], "(top)") for r in all_rows if r["kind"] == "image" and r["id"] in ticked and r["usable"]})


def choose_images(parent, xlef_path, thumb=None):
    """The picker (see the module's text). Returns the chosen images' .xlif paths in order, or None."""
    from open_file_dialog import place_on_parent_monitor
    root_entry = li.load_project(xlef_path)
    all_rows = rows(root_entry)
    by_id = {r["id"]: r for r in all_rows}
    children = {}
    for r in all_rows:
        children.setdefault(r["parent"], []).append(r["id"])

    dlg = tk.Toplevel(parent)
    dlg.withdraw()
    dlg.title("Leica project: which images?")
    dlg.transient(parent)
    f = ttk.Frame(dlg, padding=12)
    f.pack(fill=tk.BOTH, expand=True)
    n_img = sum(1 for r in all_rows if r["kind"] == "image")
    ttk.Label(f, text=f"{os.path.basename(xlef_path)}: {n_img} images. Tick the ones to add (a folder's box ticks all its images, "
                      "the top line's every image; a project is usually one brain, one folder).", wraplength=820, justify="left").pack(anchor="w")
    body = ttk.Frame(f)
    body.pack(fill=tk.BOTH, expand=True, pady=(8, 0))
    left = ttk.Frame(body)
    left.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
    cols = ("size", "channels", "pixel", "note")
    tree = ttk.Treeview(left, columns=cols, show="tree headings", selectmode="browse", height=18)
    bar = ttk.Scrollbar(left, orient="vertical", command=tree.yview)
    tree.configure(yscrollcommand=bar.set)
    tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
    bar.pack(side=tk.LEFT, fill=tk.Y)
    tree.heading("#0", text="Image")
    for c, text, w in (("size", "Size (px)", 110), ("channels", "Channels", 70), ("pixel", "Pixel (µm)", 80), ("note", "", 190)):
        tree.heading(c, text=text)
        tree.column(c, width=w, anchor="w", stretch=c == "note")
    tree.column("#0", width=260)
    tree.tag_configure("off", foreground="gray55")
    ticked = set()
    TOP = "__project__"                           # (the project's own line: its box ticks every usable image)
    usable_ids = [r["id"] for r in all_rows if r["kind"] == "image" and r["usable"]]
    top_name = os.path.basename(xlef_path)

    def box(rid):
        if rid == TOP:
            n = sum(1 for i in usable_ids if i in ticked)
            return BOX_OFF if n == 0 else BOX_ON if n == len(usable_ids) else BOX_SOME
        r = by_id[rid]
        if r["kind"] == "image":
            return BOX_ON if rid in ticked else BOX_OFF
        imgs = [i for i in images_under(rid) if by_id[i]["usable"]]
        n = sum(1 for i in imgs if i in ticked)
        return BOX_OFF if n == 0 else BOX_ON if n == len(imgs) else BOX_SOME

    def images_under(rid):
        out = []
        for c in children.get(rid, ()):
            out += [c] if by_id[c]["kind"] == "image" else images_under(c)
        return out

    tree.insert("", tk.END, iid=TOP, text=f"{box(TOP)} {top_name}", open=True,
                values=("", "", "", f"{n_img} image{'s' if n_img != 1 else ''}"))
    tree.bind("<<TreeviewClose>>", lambda e: tree.after_idle(lambda: tree.item(TOP, open=True)), add="+")     # (it holds everything: kept open)
    for r in all_rows:
        vals = ("", "", "", "")
        if r["kind"] == "image":
            vals = (f"{r['size'][0]} × {r['size'][1]}", r["channels"], f"{r['pixel_um']:.3f}" if r["pixel_um"] else "?", r["why"])
        else:
            k = len([i for i in images_under(r["id"])])
            vals = ("", "", "", f"{k} image{'s' if k != 1 else ''}")
        tree.insert(r["parent"] or TOP, tk.END, iid=r["id"], text=f"{box(r['id'])} {r['name']}", values=vals, open=True,
                    tags=("off",) if not r["usable"] else ())

    def redraw():
        tree.item(TOP, text=f"{box(TOP)} {top_name}")
        for r in all_rows:
            tree.item(r["id"], text=f"{box(r['id'])} {r['name']}")
        n = sum(1 for i in ticked if by_id[i]["usable"])
        fs = folders_of(all_rows, ticked)
        var_count.set(f"{n} image{'s' if n != 1 else ''} ticked" + (f", in {len(fs)} folders" if len(fs) > 1 else ""))
        add_btn.state(["!disabled"] if n else ["disabled"])

    last = {"id": None}                           # (the image clicked last: where a Shift+click's range starts)

    def shown(r):                                 # (not inside a closed folder)
        p = r["parent"]
        while p:
            if not tree.item(p, "open"):
                return False
            p = by_id[p]["parent"]
        return True

    def toggle(rid, shift=False):
        if rid == TOP:
            tick_all()
            return
        r = by_id[rid]
        if r["kind"] == "image":
            if not r["usable"]:
                return
            if shift and last["id"] is not None:
                span = ids_between(all_rows, last["id"], rid, shown)
                (ticked.update if last["id"] in ticked else ticked.difference_update)(span)
            else:
                ticked.symmetric_difference_update({rid})
            last["id"] = rid
        else:
            imgs = [i for i in images_under(rid) if by_id[i]["usable"]]
            if imgs and all(i in ticked for i in imgs):
                ticked.difference_update(imgs)
            else:
                ticked.update(imgs)
        redraw()

    def on_click(event):
        rid = tree.identify_row(event.y)
        if rid and tree.identify_region(event.x, event.y) in ("tree", "cell"):
            # (a click on the little open/close arrow of a folder only opens or closes it)
            if tree.identify_element(event.x, event.y).endswith("indicator"):
                return
            toggle(rid, shift=bool(event.state & 0x0001))

    tree.bind("<Button-1>", on_click, add="+")
    tree.bind("<space>", lambda e: tree.focus() and toggle(tree.focus()))

    # the thumbnail of the image clicked
    side = ttk.Frame(body, padding=(10, 0, 0, 0))
    side.pack(side=tk.LEFT, fill=tk.Y)
    thumb_label = ttk.Label(side, text="Click an image\nto see it here.", anchor="center", justify="center", width=36)
    thumb_label.pack(fill=tk.BOTH, expand=True)
    shown = {"id": None, "photo": None}

    def show_thumb(_event=None):
        rid = tree.focus()
        r = by_id.get(rid)
        if not r or r["kind"] != "image" or thumb is None or rid == shown["id"]:
            return
        shown["id"] = rid
        thumb_label.config(image="", text="Loading…")

        def work():
            try:
                rgb = thumb(r["path"])
            except Exception as e:
                rgb = e
            dlg.after(0, lambda: put(rid, rgb))
        threading.Thread(target=work, daemon=True, name="leica-thumb").start()

    def put(rid, rgb):
        if not dlg.winfo_exists() or shown["id"] != rid:
            return
        if isinstance(rgb, Exception):
            thumb_label.config(image="", text=f"No picture:\n{rgb}")
            return
        from PIL import Image, ImageTk
        im = Image.fromarray(rgb)
        im.thumbnail((300, 300))
        shown["photo"] = ImageTk.PhotoImage(im)
        thumb_label.config(image=shown["photo"], text="")

    tree.bind("<<TreeviewSelect>>", show_thumb, add="+")

    opts = ttk.Frame(f)
    opts.pack(fill=tk.X, pady=(8, 0))
    ttk.Label(opts, text="Order of the sections:").pack(side=tk.LEFT)
    var_order = tk.StringVar(value="listed")
    for value, text in ORDERS:
        ttk.Radiobutton(opts, text=text, value=value, variable=var_order).pack(side=tk.LEFT, padx=(8, 0))

    buttons = ttk.Frame(f)
    buttons.pack(fill=tk.X, pady=(10, 0))
    var_count = tk.StringVar()

    def tick_all(_event=None):
        if usable_ids and all(i in ticked for i in usable_ids):
            ticked.difference_update(usable_ids)
        else:
            ticked.update(usable_ids)
        redraw()
        return "break"

    ttk.Label(buttons, textvariable=var_count).pack(side=tk.LEFT)
    result = {"paths": None}

    def add():
        problems = check_selection(all_rows, ticked)
        if problems:
            messagebox.showinfo("Can't add these together", "\n\n".join(problems), parent=dlg)
            return
        fs = folders_of(all_rows, ticked)
        if len(fs) > 1 and not messagebox.askyesno(
                "Several folders", f"The ticked images are in {len(fs)} folders ({', '.join(fs[:6])}"
                f"{', ...' if len(fs) > 6 else ''}). A project is usually one brain.\n\nAdd them all to this one project?", parent=dlg):
            return
        result["paths"] = order_selection(all_rows, ticked, var_order.get())
        dlg.destroy()

    ttk.Button(buttons, text="Cancel", command=dlg.destroy).pack(side=tk.RIGHT)
    add_btn = ttk.Button(buttons, text="Add", command=add, default="active")
    add_btn.pack(side=tk.RIGHT, padx=(0, 6))
    redraw()
    dlg.bind("<Escape>", lambda e: dlg.destroy())
    dlg.bind("<Control-a>", tick_all)
    dlg.bind("<Control-A>", tick_all)
    place_on_parent_monitor(dlg, parent)
    dlg.deiconify()
    hold_input(dlg)
    tree.focus_set()
    parent.wait_window(dlg)
    return result["paths"]

"""The exports and 3D views of the Tk UMAP viewer (abc_tk_umap.py): Save UMAP, Save section maps, Export DEGs, Export expression, Export
coordinates, 3D view and 3D in browser. They are the same outputs as the matplotlib viewer's (the same file contents, and the same file
names as the ones proposed); the statistics, dialogs and 3D viewers are the browser's own functions, which it hands to the window as `host`.

`ExportsMixin` is mixed into UmapWindow: it reads the window's state (what is colored by what, the cells, the view) and writes files. Each
export first shows a Save dialog with the file name it would use (in the run's folder, or the folder of the last export), so that the name
can be changed; cancelling the dialog cancels the export.
"""
import math
import re
import threading
from pathlib import Path
from tkinter import filedialog, messagebox

import numpy as np
import pandas as pd

import abc_core as core
import screen_area
from modal_window import hold_input

EXPORT_FONTSIZE = 14
EXPORT_AXES_PX = 6400                         # the UMAP's plotting square in a saved file, at the save DPI
EXPORT_MARGIN_IN = 2.5
EXPORT_LEGEND_MAX_ROWS = 35
SECTION_MAPS_FULL_WIDTH_PX = 4000            # a panel at the largest Section map size (one across) is this many pixels wide in a saved PNG; smaller sizes in proportion
PANEL_PAD_IN, PANEL_TITLE_IN = 0.08, 0.25     # the space round a panel in a saved section map figure, and above it for its title
PANELS_ACROSS_CHOICES = ("Auto (near-square)", "As on screen", "1", "2", "3", "4", "5", "6", "8", "10", "12")
RESOLUTION_CHOICES = ("Standard", "High (2x)", "Very high (4x)")        # a saved section map's detail: as the Section size slider sets it, or that many times the pixels (or a number of pixels per panel)
JPG_ARGS = {"quality": 85, "subsampling": 2, "optimize": True}      # a saved JPG: quality 85, colors at half resolution: on a section map, 2 to 4 times smaller than the PNG
JPG_MAX_SIDE_PX = 65500                       # the JPEG format cannot hold a picture more than 65,535 pixels on a side
FOLDER_RESOLUTION_FACTOR = 4                  # a folder of separate section images is saved at this many times the chosen resolution: one panel per picture, far from the size limits (user, 2026-12-08)
SVG_PICTURE_DPI = 200                         # the pictures inside a saved SVG (the blank and gray cells): a picture costs the same however many cells it holds, so a big one loses to vector dots below about 70,000 cells
UMAP_POINT_SIZE = 10                          # matplotlib's s (an area) of a dot in a saved UMAP
POINT_ALPHA = 0.75


LEGEND_MAX_ROWS = 400          # the most groups a saved legend lists (the largest)

def hexcolor(rgb):
    return "#%02x%02x%02x" % tuple(int(v) for v in rgb)


def thinner(handles, k):
    """Legend handles whose outlines are `k` times as wide (copies: a marker's outline is a width in points, which a legend's markerscale leaves alone)."""
    import copy
    out = []
    for h in handles:
        h = copy.copy(h)
        if hasattr(h, "set_markeredgewidth") and k != 1.0:
            h.set_markeredgewidth(h.get_markeredgewidth() * k)
        out.append(h)
    return out


def ring_width(d):
    """The width in points of the circle round a dot `d` points across (the Mixed view), as on the screen: outside the dot."""
    return max(0.15 * d, 0.25)


def draw_rings(ax, x, y, rgb, ring, d, ratio):
    """The Mixed view's circled cells: dots `d` points across, each with its circle, whose inside is `ratio` times as wide (1: it touches the dot)."""
    lw = ring_width(d)
    if ratio <= 1.0:                                      # (one marker: the line is centered on its edge, one line wider than the dot)
        ax.scatter(x, y, c=rgb / 255.0, edgecolors=ring / 255.0, s=(d + lw) ** 2, linewidths=lw)
        return
    # with a gap: two markers a cell, the empty circle and the dot, one cell after the other as on the screen
    n = len(x)
    fill, edge = np.zeros((2 * n, 4)), np.zeros((2 * n, 4))
    edge[0::2, :3], edge[0::2, 3] = ring / 255.0, 1.0
    fill[1::2, :3], fill[1::2, 3] = rgb / 255.0, 1.0
    ax.scatter(np.repeat(x, 2), np.repeat(y, 2), c=fill, edgecolors=edge, s=np.tile([(d * ratio + lw) ** 2, d ** 2], n), linewidths=np.tile([lw, 0.0], n))


def parse_resolution(text):
    """The choice picked or typed in the "Resolution" box: ('scale', n) for a multiple of the standard pixels (the "2x" in 'High (2x)'; 1 for Standard or
    anything not understood), or ('px', n) for a number typed, the pixels across each panel."""
    text = (text or "").strip().lower()
    if text.replace(",", "").isdigit() and int(text.replace(",", "")) >= 1:
        return "px", int(text.replace(",", ""))
    m = re.search(r"(\d+(?:\.\d+)?)\s*x", text)
    return "scale", (float(m.group(1)) if m and float(m.group(1)) > 0 else 1.0)


def parse_panels_across(text):
    """The choice typed or picked in the "Panels across" box: 'auto', 'screen', or a whole number of columns."""
    text = (text or "").strip().lower()
    if text.isdigit() and int(text) >= 1:
        return int(text)
    return "screen" if text.startswith("as on") else "auto"


def section_map_columns(n, panel_w_in, panel_h_in, choice, screen_cols):
    """The number of panels across in a saved section map figure. 'screen': as the pane has them. A whole number: that many. 'auto': the number
    that makes the figure closest to a square, and if it cannot be square, taller than wide is preferred to wider than tall (a small extra cost
    for wider: it decides between layouts about as far from a square, but never picks a tall thin strip over a wide one that is much closer to a
    square); a layout that leaves few empty places is preferred to one that leaves many. Only the panels count in the shape: the legend band under
    them goes as far past the square as it needs to. The panels' size is set by the Section size slider, so the figure is as big as that makes it."""
    pad, title = PANEL_PAD_IN, PANEL_TITLE_IN
    if choice == "screen":
        return max(1, screen_cols)
    if isinstance(choice, int):
        return min(max(choice, 1), n)
    best = None
    for cols in range(1, n + 1):
        rows = -(-n // cols)
        width = cols * (panel_w_in + pad)
        aspect = width / (rows * (panel_h_in + pad + title))
        cost = abs(math.log(aspect)) + (0.12 if aspect > 1.0 else 0.0) + 0.15 * (cols * rows - n) / (cols * rows)
        if best is None or cost < best[0] - 1e-9:
            best = (cost, cols)
    return best[1]


def sibling(path, tail, ext):
    """`path`, a file name that ends in `ext`, with `tail` put before the ending. The name may have dots inside it (a UMAP's md0.5_pc100), so
    Path.with_suffix, which takes the text after the last dot for an ending, must not be used on it."""
    return path.with_name(path.name[:-len(ext)] + tail + ext)


def safe_token(text, default="view"):
    return re.sub(r"[^A-Za-z0-9._-]+", "_", str(text)).strip("_") or default


class ExportsMixin:
    # ---- shared helpers

    def target_dir(self):
        d = Path(self.run_folder) if self.run_folder is not None else Path(self.host["CACHE_DIR"])
        d.mkdir(parents=True, exist_ok=True)
        return d

    def ask_save_path(self, title, proposed, extension, kind, parent=None):
        """The file the user picks in a Save dialog, or None if the dialog was cancelled. The dialog offers `proposed` (a file name) in the run's
        folder, or in the folder of the last export of this window; a name typed without the extension gets it. The dialog itself asks before
        replacing a file."""
        folder = getattr(self, "export_dir", None)
        if folder is None or not Path(folder).is_dir():
            folder = self.target_dir()
        chosen = filedialog.asksaveasfilename(
            parent=parent or self.root, title=title, initialdir=str(folder), initialfile=proposed, defaultextension=extension,
            filetypes=[(kind, "*" + extension), ("All files", "*.*")])
        if not chosen:
            return None
        path = Path(chosen)
        if path.suffix.lower() != extension:       # (a name typed with some other ending keeps it, and gets this one after it)
            path = path.with_name(path.name + extension)
        self.export_dir = path.parent
        return path

    def ask_image_format(self, title, svg_note, panels_across=False, summary=None, parent=None):
        """The formats to save, a list of one or more of "png", "jpg" and "svg" (each ticked in a small dialog over `parent`, the window by default; each
        is saved), or None if it was cancelled or closed. The last choice made in this window is offered first. `svg_note` is added under the SVG choice.
        With `panels_across` (the section maps): first one large file or a folder of separate images, then the layout (greyed for a folder, where it does
        not apply) and the resolution, which are the same whatever the format, and the format's own description (from `summary`, see
        section_map_summary) under each format."""
        import tkinter as tk
        from tkinter import ttk
        owner = parent or self.root
        dlg = tk.Toplevel(owner)
        dlg.title(title)
        dlg.transient(owner)
        dlg.resizable(False, False)
        last = [f for f in getattr(self, "export_formats", [getattr(self, "export_format", "png")]) if f in ("png", "jpg", "svg")] or ["png"]
        fmt_vars = {f: tk.BooleanVar(dlg, f in last) for f in ("png", "jpg", "svg")}
        box = ttk.Frame(dlg, padding=16)
        box.pack()
        jpg_base = "Compressed: typically 2 to 4 times smaller than the PNG, with slight blurring and color fringes at the edges of dots and text."
        layout_info, panel_info, png_info, jpg_info, svg_info = (tk.StringVar(dlg, "") for _ in range(5))
        jpg_info.set(jpg_base)
        svg_info.set(svg_note or "")
        across = tk.StringVar(dlg, getattr(self, "export_panels_across", PANELS_ACROSS_CHOICES[0]))
        resolution = tk.StringVar(dlg, getattr(self, "export_resolution", RESOLUTION_CHOICES[0]))
        legend_scales = tk.BooleanVar(dlg, bool(getattr(self, "export_legend_scales", False)))
        scalebar = tk.BooleanVar(dlg, bool(getattr(self, "export_scalebar", True)))      # (section maps: a scale bar or not; user, 2026-12-08)
        split = tk.StringVar(dlg, getattr(self, "export_split", "one") if getattr(self, "export_split", "one") in ("one", "folder") else "one")
        note = dict(foreground="gray30", wraplength=540 if panels_across else 380, justify=tk.LEFT)      # (section maps: wider, so the notes take fewer lines)
        if panels_across:                          # (section maps: all in one figure, or one file per section in a folder; user, 2026-12-08; on top, 2026-12-26)
            ttk.Label(box, text="Files:", font=("Segoe UI", 9, "bold")).pack(anchor="w")
            ttk.Radiobutton(box, text="One large file with all sections", value="one", variable=split).pack(anchor="w", pady=(6, 0))
            ttk.Radiobutton(box, text="Folder of separate images", value="folder", variable=split).pack(anchor="w", pady=(4, 0))
            ttk.Label(box, text="One file per section (section01, section02, ...) in each format chosen below, in a new folder you name next; "
                                f"the legend, if any, goes in its own file (legend). PNG and JPG are saved at {FOLDER_RESOLUTION_FACTOR}x the resolution "
                                "chosen below; Panels across does not apply.", **note).pack(anchor="w", padx=(22, 0))
            ttk.Separator(box).pack(fill=tk.X, pady=(12, 8))
        if panels_across:                          # (section maps: the arrangement and the detail, for every format)
            ttk.Label(box, text="Layout and resolution (for every format)", font=("Segoe UI", 9, "bold")).pack(anchor="w")
            line = ttk.Frame(box)
            line.pack(anchor="w", pady=(6, 0))
            across_label = ttk.Label(line, text="Panels across:")
            across_label.pack(side=tk.LEFT)
            across_box = ttk.Combobox(line, textvariable=across, values=PANELS_ACROSS_CHOICES, width=18)
            across_box.pack(side=tk.LEFT, padx=(8, 0))
            layout_label = ttk.Label(box, textvariable=layout_info, **note)
            layout_label.pack(anchor="w")

            def split_changed(*_a):                # (a folder of separate images: Panels across does not apply, so it is greyed)
                folder = split.get() == "folder"
                across_label.state(["disabled"] if folder else ["!disabled"])
                across_box.state(["disabled"] if folder else ["!disabled"])
                layout_label.configure(foreground="gray65" if folder else "gray30")
            split.trace_add("write", split_changed)
            split_changed()
            line2 = ttk.Frame(box)
            line2.pack(anchor="w", pady=(8, 0))
            ttk.Label(line2, text="Resolution:").pack(side=tk.LEFT)
            ttk.Combobox(line2, textvariable=resolution, values=RESOLUTION_CHOICES, width=18).pack(side=tk.LEFT, padx=(8, 0))
            ttk.Label(box, text="Standard: based on Section size slider. High=2x, Very high=4x. "
                                "Or type a pixel width into the box. Applies to PNG and JPG only.", **note).pack(anchor="w")
            ttk.Label(box, textvariable=panel_info, **note).pack(anchor="w")
            ttk.Checkbutton(box, text="Resolution applies to the legend too", variable=legend_scales).pack(anchor="w", pady=(4, 0))
            ttk.Label(box, text="Off: the legend keeps its Standard pixels, so it takes a smaller part of a higher-resolution picture.", **note).pack(anchor="w")
            ttk.Checkbutton(box, text="Include a scale bar", variable=scalebar).pack(anchor="w", pady=(8, 0))
            ttk.Label(box, text="On the first section (in a folder of separate images, on every one).", **note).pack(anchor="w")
            ttk.Separator(box).pack(fill=tk.X, pady=(12, 8))
        ttk.Label(box, text="Save as (tick one or more: each is saved):", font=("Segoe UI", 9, "bold") if panels_across else None).pack(anchor="w")
        ttk.Checkbutton(box, text="PNG: a picture", variable=fmt_vars["png"]).pack(anchor="w", pady=(6, 0))
        if summary is not None:
            ttk.Label(box, textvariable=png_info, **note).pack(anchor="w", padx=(22, 0))
        ttk.Checkbutton(box, text="JPG: a picture in a much smaller file", variable=fmt_vars["jpg"]).pack(anchor="w", pady=(4, 0))
        ttk.Label(box, textvariable=jpg_info, **note).pack(anchor="w", padx=(22, 0))
        ttk.Checkbutton(box, text="SVG: vector graphics, for editing in a drawing program", variable=fmt_vars["svg"]).pack(anchor="w", pady=(4, 0))
        if svg_note or summary is not None:
            ttk.Label(box, textvariable=svg_info, **note).pack(anchor="w", padx=(22, 0))
        if panels_across and summary is not None:                    # (what the choices make, updated as they are changed)
            def refresh(*args):
                try:
                    layout_text, panels_text, picture_text, svg_text, jpg_text = summary(across.get(), resolution.get(), legend_scales.get())
                except Exception:
                    layout_text = panels_text = picture_text = svg_text = jpg_text = ""
                layout_info.set(layout_text)
                panel_info.set(panels_text)
                png_info.set("Lossless - perfect quality but also large files.")
                svg_info.set(((svg_note + " ") if svg_note else "") + svg_text)
                jpg_info.set(jpg_base + jpg_text)
            across.trace_add("write", refresh)
            resolution.trace_add("write", refresh)
            legend_scales.trace_add("write", refresh)
            refresh()
        result = []

        def chosen_formats():
            return [f for f in ("png", "jpg", "svg") if fmt_vars[f].get()]

        def finish(value):
            if value is not None and not value:      # (OK with nothing ticked: OK is greyed then, and Return does nothing)
                return
            result.append(value)
            dlg.destroy()
        row = ttk.Frame(box)
        row.pack(anchor="e", pady=(14, 0))
        ok = ttk.Button(row, text="OK", command=lambda: finish(chosen_formats()))
        ok.pack(side=tk.LEFT)
        ttk.Button(row, text="Cancel", command=lambda: finish(None)).pack(side=tk.LEFT, padx=(6, 0))
        for fv in fmt_vars.values():
            fv.trace_add("write", lambda *_a: ok.state(["!disabled"] if chosen_formats() else ["disabled"]))
        dlg.bind("<Return>", lambda e: finish(chosen_formats()))
        dlg.bind("<Escape>", lambda e: finish(None))
        dlg.protocol("WM_DELETE_WINDOW", lambda: finish(None))
        dlg.update_idletasks()
        try:                                        # (in the middle of the window, not in a corner of the screen)
            screen_area.center_over(dlg, owner, vertical=1 / 3)
            hold_input(dlg)
        except tk.TclError:
            pass
        owner.wait_window(dlg)
        choice = result[0] if result else None
        if choice:
            self.export_formats = list(choice)
            self.export_format = choice[0]
            if panels_across:
                self.export_panels_across = across.get()
                self.export_resolution = resolution.get()
                self.export_legend_scales = bool(legend_scales.get())
                self.export_split = split.get()
                self.export_scalebar = bool(scalebar.get())
        return choice

    def ask_export_paths(self, fmts, stem, title, parent=None):
        """The files to save for the formats `fmts` (a list of "png", "jpg" and "svg", or one of them): {format: path}, or None if the Save dialog was
        cancelled. One Save dialog, for the first format; the others get the same name with their own ending (asked about if they exist)."""
        fmts = [fmts] if isinstance(fmts, str) else list(fmts)
        exts = tuple("." + f for f in fmts)
        proposed = self.host["unique_export_paths"](self.target_dir(), stem, exts)[exts[0]].name
        also = f" (also saved as {', '.join(e for e in exts[1:])})" if len(exts) > 1 else ""
        chosen = self.ask_save_path(title + also, proposed, exts[0], fmts[0].upper() + " image", parent=parent)
        if chosen is None:
            return None
        base = chosen.name[:-len(exts[0])]
        paths = {f: chosen.with_name(base + e) for f, e in zip(fmts, exts)}
        if not self.confirm_replacing([paths[f] for f in fmts[1:]]):
            return None
        return paths

    def confirm_replacing(self, paths):
        """True unless some of `paths` (files the Save dialog did not ask about, saved along with the one it did) exist and the user declines
        to replace them."""
        existing = [p for p in paths if Path(p).exists()]
        if not existing:
            return True
        return messagebox.askyesno("Replace files?", "These files exist and would be replaced:\n\n" + "\n".join(str(p) for p in existing)
                                   + "\n\nReplace them?", icon="warning", parent=self.root)

    def begin_wait(self, message):
        """The hourglass at once, wherever the pointer is: the widgets that have a cursor of their own (the legend's hand, ...) get it too, since a
        window's cursor does not reach them. The pending events are handled first, so that the Save dialog that was just closed is gone from the screen
        before the long work begins. `end_wait` puts the cursors back."""
        self.wait_cursors = []
        stack = [self.root]
        while stack:
            w = stack.pop()
            for child in w.winfo_children():
                if child.winfo_class() == "Toplevel":
                    continue
                stack.append(child)
                try:
                    own = str(child.cget("cursor"))
                    if own:
                        self.wait_cursors.append((child, own))
                        child.config(cursor="watch")
                except Exception:
                    pass
        self.root.config(cursor="watch")
        self.var_status.set(message)
        self.root.update()

    def end_wait(self):
        for w, own in getattr(self, "wait_cursors", []):
            try:
                w.config(cursor=own)
            except Exception:
                pass
        self.wait_cursors = []
        self.root.config(cursor="")

    def view_token_safe(self):
        token = safe_token(getattr(self, "view_token", "view"))
        params_token = self.host["umap_params_token"](self.params) if self.params is not None else ""
        return f"{token}_{params_token}" if params_token else token

    def level_ids(self, level):
        return self.group_keys(level, self.info[level])

    def group_choice(self, action):
        """(level, targets) of the groups highlighted in Single group(s) that have cells in this run, or None (saying why)."""
        sel = getattr(self, "last_ids", None)
        if self.mode == "single" and sel and sel.get("mixed"):          # (groups of several levels: (None, the units that have cells of their own))
            units = [u for u in sel["targets"] if sel["counts"].get(u, 0) > 0]
            if not units:
                self.var_status.set(f"None of the groups chosen has any cells: choose some before {action}.")
                return None
            return None, units
        if self.mode != "single" or not sel or not sel["targets"]:
            self.var_status.set(f"Enter at least one group number that exists in this run before {action}.")
            return None
        targets = [t for t in sel["targets"] if sel["counts"].get(t, 0) > 0]
        if not targets:
            self.var_status.set(f"Enter at least one group number that exists in this run before {action}.")
            return None
        return sel["level"], targets

    def mixed_membership(self, units):
        """For groups of several levels: (each run cell's group, as a number: 1 + the position of the finest group it is in, or 0; those numbers for `units`; the
        group_id text of each number). A cell is in one group only, the finest, so that the groups can be compared as they are colored."""
        sel = self.last_ids
        every = sel["units"]
        keys = [every.index(u) + 1 for u in units]
        return sel["hit"], keys, {k: self.unit_group_id(every[k - 1]) for k in keys}

    def group_selection(self, action):
        """The groups the 3D view shows: {"level", "targets", "colors", "counts"}, or None (saying why). In Specific group(s) the groups typed; in All groups the
        ones switched on, if there are at most MAX_3D_GROUPS of them (so that "All groups" works at a level with few groups, or after switching most off)."""
        if self.mode == "single" and (getattr(self, "last_ids", None) or {}).get("mixed"):
            sel = self.last_ids
            targets = [u for u in sel["targets"] if sel["counts"].get(u, 0) > 0]
            if not targets:
                self.var_status.set(f"None of the groups chosen has any cells: choose some before {action}.")
                return None
            if len(targets) > self.MAX_3D_GROUPS:
                self.var_status.set(f"{len(targets)} groups are chosen: at most {self.MAX_3D_GROUPS} can be shown in 3D. Remove some in Choose groups before {action}.")
                return None
            return {"level": None, "targets": targets, "colors": sel["colors"], "counts": sel["counts"], "mixed": True}
        if self.mode == "single":
            chosen = self.group_choice(action)
            if chosen is None:
                return None
            return {"level": chosen[0], "targets": chosen[1], "colors": self.last_ids["colors"], "counts": self.last_ids["counts"]}
        if self.mode == "all" and self.info.get(self.level) is not None:
            level = self.level
            codes, uniques = self.category_codes(level)
            counts = np.bincount(codes[codes >= 0], minlength=len(uniques))
            on = [int(u) for u in np.argsort(-counts, kind="stable") if counts[u] > 0 and str(uniques[u]) not in self.off_groups]
            if not on:
                self.var_status.set(f"No group is switched on: switch some on in the list before {action}.")
                return None
            if len(on) > self.MAX_3D_GROUPS:
                self.var_status.set(f"{len(on)} groups are switched on: at most {self.MAX_3D_GROUPS} can be shown in 3D. Click groups in the list to switch some off, "
                                    f"or use Specific group(s), before {action}.")
                return None
            keys = self.group_keys(level, uniques)
            palette = getattr(self, "group_rgb", None)
            targets, colors, sizes = [], {}, {}
            for u in on:
                v = keys[u]
                t = int(v) if isinstance(v, (int, float, np.integer, np.floating)) and v == v else str(v)
                targets.append(t)
                colors[t] = palette[u] if palette is not None else None
                sizes[t] = int(counts[u])
            return {"level": level, "targets": targets, "colors": colors, "counts": sizes}
        self.var_status.set(f"Choose All groups (with {self.MAX_3D_GROUPS} or fewer switched on) or Specific group(s) before {action}.")
        return None

    def background(self, text, work, done):
        """Run `work` (no Tk in it) off the main thread; `done(result)` runs back on it."""
        return self.job(text, work, done)

    # ---- Save UMAP

    def view_limits(self):
        c = self.umap
        w, h = c.size()
        return (c.cx - w / (2 * c.scale), c.cx + w / (2 * c.scale)), (c.cy - h / (2 * c.scale), c.cy + h / (2 * c.scale))

    def export_channels(self):
        """(the colours, the names) of the three genes' channels for the legend of a saved UMAP, in the theme on the screen."""
        if self.var_theme.get() == "light":
            return ("#00a8cc", "#d81b9a", "#d99a00") * 2, ("cyan", "magenta", "yellow") * 2
        return ("red", "green", "#4040ff", "red", "green", "#4040ff"), ("red", "green", "blue", "red", "green", "blue")

    def build_umap_figure(self):
        from matplotlib.figure import Figure
        from matplotlib.backends.backend_agg import FigureCanvasAgg
        from matplotlib.lines import Line2D
        h = self.host
        dpi = h["UMAP_SAVE_DPI"]
        axes_in = EXPORT_AXES_PX / dpi
        total = axes_in + 2 * EXPORT_MARGIN_IN
        fig = Figure(figsize=(total, total))
        FigureCanvasAgg(fig)
        frac, margin = axes_in / total, EXPORT_MARGIN_IN / total
        ax = fig.add_axes([margin, margin, frac, frac])
        ax.set_aspect("equal", adjustable="box")
        xlim, ylim = self.view_limits()
        ax.set_xlim(xlim)
        ax.set_ylim(ylim)
        ax.set_facecolor(tuple(v / 255 for v in self.umap.bgcolor))                    # (the background on the screen, black to white)
        ax.set_xticks([])
        ax.set_yticks([])
        ax.set_xlabel("UMAP1", fontsize=EXPORT_FONTSIZE)
        ax.set_ylabel("UMAP2", fontsize=EXPORT_FONTSIZE)
        ax.set_title(getattr(self, "view_title", ""), fontsize=EXPORT_FONTSIZE)
        size = UMAP_POINT_SIZE * self.dot_scale() ** 2
        coords = self.coords
        kind = getattr(self, "view_kind", "all")
        entries = None
        if kind == "gene":
            gene, dataset, scale, vals = self.shown_values
            fin = np.isfinite(vals)
            vmin, vmax = getattr(self, "shown_range", None) or ((float(np.nanmin(vals)), float(np.nanmax(vals))) if fin.any() else (0.0, 1.0))      # (as shown: with the levels of the slider)
            order = np.argsort(np.where(fin, vals, -np.inf), kind="stable")
            cmap = self.gene_cmap()
            lowest = (fin & (vals <= vmin))[order]                              # (the cells with no expression: most of them, all alike)
            rings = getattr(self, "shown_rings", None)
            plain = rings["run"][order] == 0 if rings is not None else np.ones(len(order), bool)          # (the circled cells of the Mixed view are drawn after)
            sc = None
            for part, raster in ((lowest & plain, True), (~lowest & plain, False)):
                if part.any():
                    sc = ax.scatter(coords[order[part], 0], coords[order[part], 1], c=vals[order[part]], cmap=cmap, vmin=vmin, vmax=vmax, s=size,
                                    alpha=POINT_ALPHA, linewidths=0, rasterized=raster)
            if sc is None:                                                      # (every cell circled)
                from matplotlib.cm import ScalarMappable
                from matplotlib.colors import Normalize
                sc = ScalarMappable(norm=Normalize(vmin, vmax), cmap=cmap)
            self.draw_umap_rings(ax, size)
            cb = fig.colorbar(sc, ax=ax)
            cb.set_label(gene, fontsize=EXPORT_FONTSIZE)
            cb.ax.tick_params(labelsize=EXPORT_FONTSIZE)
            self.umap_ring_legend(fig, ax)
        elif kind == "multi":
            zero = np.array(self.zero_color() or (-1, -1, -1))
            for lay in self.umap.layers:
                blank = (lay["rgb"] == zero).all(axis=1)                          # (no expression of any gene: a picture in an SVG)
                dot = size * (0.25 if lay.get("shape") != "half" and lay["size"] < 4 * self.dot_scale() else 1.0)
                for part, raster in ((blank, True), (~blank, False)):
                    if part.any():
                        ax.scatter(lay["x"][part], lay["y"][part], c=lay["rgb"][part] / 255.0, s=dot, linewidths=0, alpha=None, rasterized=raster)
            handles = [Line2D([0], [0], marker="o", linestyle="", color=color, label=f"{g} ({name})")
                       for i, (g, color, name) in enumerate(zip(self.multi_genes, *self.export_channels()))
                       if i not in self.hidden]
            fig.legend(handles=handles, loc="center left", bbox_to_anchor=(1.02, 0.5), bbox_transform=ax.transAxes, fontsize=EXPORT_FONTSIZE, frameon=True)
        else:
            cat = getattr(self, "export_cat", None)
            if cat is None:
                ax.scatter(coords[:, 0], coords[:, 1], c="lightgray", s=size, alpha=POINT_ALPHA, linewidths=0, rasterized=True)
                self.draw_umap_rings(ax, size)                                    # (Mixed without a gene)
                self.umap_ring_legend(fig, ax)
            else:
                from abc_tk_umap import SHAPE_SCALE, SHAPE_DRAW_RANK, mpl_marker, open_marker_size
                rest = cat["rank"] < 0
                ax.scatter(coords[rest, 0], coords[rest, 1], c="lightgray", s=size, alpha=POINT_ALPHA, linewidths=0, rasterized=True)
                ranks = sorted(range(len(cat["entries"])), key=lambda r: SHAPE_DRAW_RANK.get(h["category_rank_shape"](r)[0], 0))   # (spiky shapes last)
                for r in ranks:
                    color = cat["entries"][r][0]
                    m = cat["rank"] == r
                    if not m.any():
                        continue
                    marker, is_open = h["category_rank_shape"](r)
                    mk, s = (mpl_marker(marker), size * SHAPE_SCALE[marker] ** 2) if marker in SHAPE_SCALE else (marker, size)
                    if is_open:                    # (its line in proportion to its size, inside its edge: a fixed 1 pt hid the hole)
                        box, lw = open_marker_size(math.sqrt(size), marker) if marker in SHAPE_SCALE else (math.sqrt(size), 1.0)
                        ax.scatter(coords[m, 0], coords[m, 1], facecolors="none", edgecolors=color, marker=mk, s=box ** 2, alpha=POINT_ALPHA, linewidths=lw)
                    else:
                        ax.scatter(coords[m, 0], coords[m, 1], c=color, marker=mk, s=s, alpha=POINT_ALPHA, linewidths=0)
                entries = cat
            from abc_tk_umap import ink_for
            for text, x, y, color, weight in getattr(self, "label_info", []):          # (sized by their group's cell count, as on the screen)
                if xlim[0] <= x <= xlim[1] and ylim[0] <= y <= ylim[1]:
                    ax.text(x, y, text, fontsize=EXPORT_FONTSIZE * 0.6 * weight, color=ink_for(color, self.umap.bgcolor), fontweight="bold", ha="center", va="center", clip_on=True)
            if entries is not None:
                handles = self.legend_handles(entries, sort="id")
                ncol = max(1, math.ceil(len(handles) / EXPORT_LEGEND_MAX_ROWS))
                fig.legend(handles=handles, title=entries["title"], loc="center left", bbox_to_anchor=(1.02, 0.5), bbox_transform=ax.transAxes,
                           fontsize=EXPORT_FONTSIZE * 0.85, title_fontsize=EXPORT_FONTSIZE, ncol=ncol, frameon=True, handlelength=1.0,
                           handleheight=1.0, labelspacing=0.4, columnspacing=1.5)
        return fig

    def draw_umap_rings(self, ax, size):
        """The Mixed view's circled cells in a saved UMAP: each dot in its color with its circle round it. `size`: the dots' area, matplotlib's s."""
        if getattr(self, "shown_rings", None) is None:
            return
        for lay in self.umap.layers:
            if lay.get("ring") is not None and len(lay["x"]):
                draw_rings(ax, lay["x"], lay["y"], lay["rgb"], lay["ring"], math.sqrt(size), lay.get("ring_ratio", 1.0))

    def ring_handles(self):
        """The legend entries of the circled groups (those switched on), or []."""
        from matplotlib.lines import Line2D
        rings = getattr(self, "shown_rings", None)
        if rings is None:
            return []
        dark = sum(self.umap.bgcolor) < 300                                          # (on the page's white, a circle of the dark theme needs its background)
        several = len({level for level, _ in rings["units"]}) > 1
        out = []
        for i, u in enumerate(rings["units"]):
            if u in self.off_groups:
                continue
            numbered = self.level_has_ids.get(u[0], True)
            name = f"{self.unit_short(u) if several else core.key_text(u[1])} {self.unit_name(u)}".strip() if numbered else core.key_text(u[1])
            color = tuple(rings["lut"][i + 1] / 255.0)
            out.append(Line2D([], [], marker="o", linestyle="none", markersize=9, markerfacecolor=tuple(v / 255 for v in self.umap.bgcolor) if dark else "none",
                              markeredgecolor=color, markeredgewidth=1.8, label=f"{name}  ({rings['counts'][u]} cells)"))
        return out

    def ring_legend_title(self):
        levels = {level for level, _ in self.shown_rings["units"]}
        return f"Circles: {self.level_names[next(iter(levels))]}" if len(levels) == 1 else "Circles"

    def umap_ring_legend(self, fig, ax):
        """The circled groups under a saved UMAP (the gene's color bar is beside it)."""
        handles = self.ring_handles()
        if handles:
            fig.legend(handles=handles, title=self.ring_legend_title(), loc="upper left", bbox_to_anchor=(0.0, -0.06), bbox_transform=ax.transAxes,
                       fontsize=EXPORT_FONTSIZE * 0.85, title_fontsize=EXPORT_FONTSIZE, frameon=False, alignment="left")

    def section_map_plan(self, choice, resolution="", legend_scales=False):
        """What a saved section map will be for this choice of panels across ('auto', 'screen' or a number): the layout, and the size of the picture.
        A panel's size in the picture follows the Section size slider and nothing else (not the window or the screen): at full width it is
        SECTION_MAPS_FULL_WIDTH_PX pixels wide, at one half of the width half of that, and so on; its shape is the shape of the panels on the screen. `resolution`
        (see parse_resolution) makes the picture sharper without changing its layout or the size of anything in it: the same page, at more dots to the inch.
        `legend_scales`: whether the legend gets the resolution too; if not, it keeps the pixels it has at Standard (so it is smaller on the page, and takes a
        smaller part of the picture): "legend_k" is the factor its sizes on the page are multiplied by (1/scale), "band_std" its band's height at Standard."""
        dpi = self.host["SECTION_MAPS_SAVE_DPI"]
        n = len(self.tiles)
        screen_w, screen_h = self.tiles[0]["pc"].size()
        pw_px = round(SECTION_MAPS_FULL_WIDTH_PX / max(1, self.tile_cols))
        ph_px = round(pw_px * screen_h / screen_w)
        pw_in, ph_in = pw_px / dpi, ph_px / dpi
        kind, amount = parse_resolution(resolution)
        scale = min(max(amount if kind == "scale" else amount / pw_px, 0.1), 40.0)
        out_dpi = dpi * scale
        legend = self.section_legend()                                  # (what the view on the screen says its colors are: a band under the panels)
        cols = section_map_columns(n, pw_in, ph_in, choice, max(1, self.tile_cols))
        rows = -(-n // cols)
        width = cols * (pw_in + PANEL_PAD_IN)
        band_std = self.legend_band_height(legend, width)
        legend_k = 1.0 if legend_scales else 1.0 / scale
        band_h = band_std * legend_k
        height = rows * (ph_in + PANEL_PAD_IN + PANEL_TITLE_IN) + band_h
        return {"cols": cols, "rows": rows, "pw_in": pw_in, "ph_in": ph_in, "width": width, "height": height, "band_h": band_h, "band_std": band_std, "legend_k": legend_k, "legend": legend,
                "panel_px": (round(pw_px * scale), round(ph_px * scale)), "px": (round(width * out_dpi), round(height * out_dpi)), "dpi": out_dpi, "scale": scale}

    def section_map_summary(self, choice_text, resolution_text="", legend_scales=False):
        """The texts the save dialog shows for this choice of panels across and resolution, each under what it belongs to: (the layout, which every format has;
        the panels' pixels and the whole picture's, for the PNG and the JPG alike; the SVG's page; the JPG's warning, if it is too big)."""
        plan = self.section_map_plan(parse_panels_across(choice_text), resolution_text, legend_scales)
        w_px, h_px = plan["px"]
        mp = w_px * h_px / 1e6
        layout = f"{plan['cols']} panel{'s' if plan['cols'] > 1 else ''} across and {plan['rows']} down" + (", legend below" if plan["band_h"] else "") + "."
        panels = (f"Each panel is {plan['panel_px'][0]:,} x {plan['panel_px'][1]:,} pixels. "
                  + f"Overall PNG or JPG is {w_px:,} x {h_px:,} pixels.")
        if mp > 250:
            panels += " That is very large: recommend using more panels across, a smaller Section size, or a lower resolution."
        picture = ""
        svg = f"The page is {plan['width']:.1f} x {plan['height'] - plan['band_h'] + plan['band_std']:.1f} inches; the resolution does not apply (only the gray pictures inside it have one)."
        jpg = (f" Too big for a JPG, which can be at most {JPG_MAX_SIDE_PX:,} pixels on a side: use more panels across, a smaller Section size, or a lower resolution."
               if max(w_px, h_px) > JPG_MAX_SIDE_PX else "")
        return layout, panels, picture, svg, jpg

    def gene_cmap(self):
        """The colormap of a single gene in the theme on the screen."""
        from matplotlib import colormaps
        from matplotlib.colors import LinearSegmentedColormap
        from abc_tk_umap import LIGHT_STOPS, color_stops
        if self.gene_color is not None:
            return LinearSegmentedColormap.from_list("gene_color", [tuple(v / 255 for v in c) for _, c in color_stops(self.gene_color, self.var_theme.get() == "dark")])
        if self.var_theme.get() == "light":
            return LinearSegmentedColormap.from_list("light_gene", [(s[0], tuple(v / 255 for v in s[1])) for s in LIGHT_STOPS])
        return colormaps["viridis"]

    def section_legend(self):
        """What the legend band of a saved section map holds, as the view on the screen has it (None if there is nothing to say):
        {"kind": "groups", "title", "handles", "labels"} | {"kind": "colorbar", ...} | {"kind": "genes", "rows"}."""
        kind = getattr(self, "view_kind", "all")
        cat = getattr(self, "export_cat", None)
        if kind in ("all", "single") and cat is not None:
            handles = self.legend_handles(cat, sort="screen" if kind == "all" else "given")
            return {"kind": "groups", "title": cat["title"], "handles": handles, "labels": [h.get_label() for h in handles]}
        if kind == "gene" and getattr(self, "shown_values", None) is not None:
            gene, dataset, scale, vals = self.shown_values
            vmin, vmax = getattr(self, "shown_range", None) or ((float(np.nanmin(vals)), float(np.nanmax(vals))) if np.isfinite(vals).any() else (0.0, 1.0))
            return {"kind": "colorbar", "gene": gene, "units": self.units_text(dataset, scale), "vmin": vmin, "vmax": vmax, "cmap": self.gene_cmap(),
                    "circles": self.ring_spec()}
        if kind == "rings":
            return self.ring_spec()
        if kind == "multi" and getattr(self, "multi_ranges", None):
            colors, names = self.export_channels()
            linear = getattr(self, "multi_scale", "log") == "linear"
            rows = [(g, colors[i], names[i], f"{'' if linear else 'log2: '}{lo:.1f}\u2013{hi:.1f}") for i, (g, (lo, hi)) in enumerate(zip(self.multi_genes, self.multi_ranges))
                    if i not in self.hidden]
            return {"kind": "genes", "rows": rows}
        return None

    def ring_spec(self):
        """The circled groups of the Mixed view as a "groups" legend (see section_legend), or None if there are none."""
        handles = self.ring_handles()
        return {"kind": "groups", "title": self.ring_legend_title(), "handles": handles, "labels": [h.get_label() for h in handles]} if handles else None

    def legend_grid(self, spec, width):
        """(columns, rows) of the entries of a group legend in a band `width` inches wide."""
        chars = max((len(s) for s in spec["labels"]), default=10)
        ncol = max(1, int((width - 0.5) // (0.55 + 0.072 * chars)))
        return ncol, -(-len(spec["labels"]) // ncol)

    def legend_band_height(self, spec, width):
        """The height in inches of the band under the panels for this legend (0: none)."""
        if spec is None:
            return 0.0
        if spec["kind"] == "groups":
            return 0.55 + 0.2 * self.legend_grid(spec, width)[1]
        if spec["kind"] == "colorbar":
            return 1.3 + self.legend_band_height(spec.get("circles"), width)          # (Mixed: the circled groups over the color bar)
        return 0.5 + 0.26 * len(spec["rows"])

    def draw_legend_band(self, fig, spec, fw, fh, band_h, k=1.0):
        """The legend in the band along the bottom of the figure (band_h inches high). `k`: everything in it (type, symbols, the colorbar) is this
        times its usual size on the page, with the same arrangement (1/scale: the legend keeps its pixels at a higher resolution)."""
        from matplotlib.lines import Line2D
        ax = fig.add_axes([0, 0, 1, band_h / fh])
        ax.axis("off")
        groups = spec if spec["kind"] == "groups" else spec.get("circles")
        if groups is not None:
            ncol = self.legend_grid(groups, fw)[0]
            ax.legend(handles=thinner(groups["handles"], k), loc="upper left", bbox_to_anchor=(0.01 * k, 0.98), ncol=ncol, frameon=False, fontsize=10 * k, markerscale=k, title=groups["title"],
                      title_fontsize=11 * k, handlelength=1.0, handleheight=1.0, labelspacing=0.4, columnspacing=1.5, alignment="left")
        if spec["kind"] == "colorbar":
            from matplotlib.cm import ScalarMappable
            from matplotlib.colors import Normalize
            cax = fig.add_axes([0.5 * k / fw, 0.45 * k / fh, min(0.4 * fw, 8.0) * k / fw, 0.2 * k / fh])
            cb = fig.colorbar(ScalarMappable(norm=Normalize(spec["vmin"], spec["vmax"]), cmap=spec["cmap"]), cax=cax, orientation="horizontal")
            cb.set_label(f"{spec['gene']}   ({spec['units']})", fontsize=11 * k)
            cb.ax.tick_params(labelsize=10 * k)
        elif spec["kind"] == "genes":
            ax.legend(handles=thinner([Line2D([0], [0], marker="o", linestyle="", color=color, label=f"{g} ({name})   {rng}") for g, color, name, rng in spec["rows"]], k),
                      loc="upper left", bbox_to_anchor=(0.01 * k, 0.98), frameon=False, fontsize=10 * k, markerscale=k, alignment="left")

    def legend_handles(self, cat, sort="id"):
        from matplotlib.lines import Line2D
        rows = []
        for r, (color, label, count) in enumerate(cat["entries"][:LEGEND_MAX_ROWS]):          # (a saved legend of thousands of groups would be a wall)
            marker, is_open = self.host["category_rank_shape"](r)
            rows.append((color, label, count, marker, is_open))
        if sort == "given":                                              # (as the entries are: the groups in the order they were typed)
            pass
        elif sort == "screen":                                           # (the order of the list on the screen)
            place = {k: i for i, k in enumerate(getattr(self, "group_rows", []))}
            rows.sort(key=lambda e: place.get(e[1], math.inf))
        elif sort == "count":
            rows.sort(key=lambda e: e[2], reverse=True)
        else:
            def key(e):
                m = re.match(r"^(\d+)", e[1])
                return int(m.group(1)) if m else math.inf
            rows.sort(key=key)
        from abc_tk_umap import SHAPE_SCALE, mpl_marker
        return [Line2D([], [], marker=mpl_marker(m) if m in SHAPE_SCALE else m, linestyle="none", markersize=9 * SHAPE_SCALE.get(m, 1.0),
                       markerfacecolor="none" if o else c, markeredgecolor=c,
                       markeredgewidth=1.2 if o else 0.5, label=f"{lab}  ({n} cells)") for c, lab, n, m, o in rows]

    def save_umap(self):
        if self.busy:
            return
        token, dpi = self.view_token_safe(), self.host["UMAP_SAVE_DPI"]
        fmt = self.ask_image_format("Save the UMAP", "The gray cells, and in a gene view the cells with no expression, are pictures inside it, to keep the file small; "
                                                     "the colored cells stay vector graphics.")
        if not fmt:
            self.var_status.set("Save UMAP cancelled.")
            return
        cat = getattr(self, "export_cat", None)
        has_legend = getattr(self, "view_kind", "all") in ("all", "single") and cat is not None
        paths = self.ask_export_paths(fmt, f"umap_{token}", "Save the UMAP" + (" (its legend is saved with it, as _legend)" if has_legend else ""))
        if paths is None:
            self.var_status.set("Save UMAP cancelled.")
            return
        legend_paths = {f: sibling(path, "_legend", "." + f) for f, path in paths.items()}
        if has_legend and not self.confirm_replacing(list(legend_paths.values())):
            self.var_status.set("Save UMAP cancelled.")
            return
        self.begin_wait("Saving the UMAP...")
        try:
            fig = self.build_umap_figure()
            written = []
            for f, path in paths.items():
                self.var_status.set(f"Saving {f}...")
                self.root.update()
                fig.savefig(path, bbox_inches="tight", dpi=SVG_PICTURE_DPI if f == "svg" else dpi, **({"pil_kwargs": JPG_ARGS} if f == "jpg" else {}))          # (for an SVG the dpi is that of the pictures in it)
                written.append(path)
                if has_legend:
                    from matplotlib.figure import Figure
                    from matplotlib.backends.backend_agg import FigureCanvasAgg
                    handles = self.legend_handles(cat, sort="count")
                    lf = Figure()
                    FigureCanvasAgg(lf)
                    lf.legend(handles=handles, title=cat["title"], loc="center", fontsize=EXPORT_FONTSIZE * 0.85, title_fontsize=EXPORT_FONTSIZE,
                              ncol=max(1, math.ceil(len(handles) / EXPORT_LEGEND_MAX_ROWS)), frameon=True, handlelength=1.0, handleheight=1.0,
                              labelspacing=0.4, columnspacing=1.5)
                    lf.savefig(legend_paths[f], bbox_inches="tight", dpi=None if f == "svg" else dpi, **({"pil_kwargs": JPG_ARGS} if f == "jpg" else {}))
                    written.append(legend_paths[f])
            folders = list(dict.fromkeys(str(p.parent) for p in written))
            self.var_status.set(f"Saved {', '.join(p.name for p in written)} to {' and '.join(folders)}.")
        except Exception as e:
            self.var_status.set(f"Could not save the UMAP: {e}")
            print(f"Could not save the UMAP: {e}", flush=True)
        self.end_wait()

    # ---- Save section maps

    def save_section_maps(self):
        if self.busy or not self.tiles:
            if not self.tiles:
                self.var_status.set("No section panels to save.")
            return
        from matplotlib.figure import Figure
        from matplotlib.backends.backend_agg import FigureCanvasAgg
        h = self.host
        fmt = self.ask_image_format("Save the section maps", "The gray cells, and in a gene view the cells with no expression, are pictures inside it, to keep the file small; the colored cells and the "
                                                              "outlines stay vector graphics.", panels_across=True, summary=self.section_map_summary)
        if not fmt:
            self.var_status.set("Save section maps cancelled.")
            return
        fmts = fmt                                                          # (the formats ticked: each is saved)
        folder_mode = getattr(self, "export_split", "one") == "folder"       # (a folder of separate images, one per section)
        if "jpg" in fmts:
            plan = self.section_map_plan(parse_panels_across(getattr(self, "export_panels_across", "")), getattr(self, "export_resolution", ""), getattr(self, "export_legend_scales", False))
            big = max(round(v * FOLDER_RESOLUTION_FACTOR) for v in plan["panel_px"]) if folder_mode else max(plan["px"])
            if big > JPG_MAX_SIDE_PX:
                self.var_status.set(f"A JPG can be at most {JPG_MAX_SIDE_PX:,} pixels on a side and this picture would be {big:,}: use more panels across, "
                                    "a smaller Section size, a lower resolution, or a PNG (nothing was saved).")
                return
        roi_only = "_ROI_only" if self.var_roi_only.get() else ""        # (the ROI only box above the panels: the name says what the maps show)
        ccf = "_CCF-overlay" if any(t["pc"].outlines for t in self.tiles) else ""        # (and the CCF atlas box)
        if folder_mode:
            self.save_section_folder(fmts)
            return
        paths = self.ask_export_paths(fmts, f"{self.view_token_safe()}_section_maps{roi_only}{ccf}", "Save the section maps")
        if paths is None:
            self.var_status.set("Save section maps cancelled.")
            return
        self.begin_wait("Saving the section maps...")
        try:
            written = []
            n = len(self.tiles)
            pw_px, ph_px = self.tiles[0]["pc"].size()
            plan = self.section_map_plan(parse_panels_across(getattr(self, "export_panels_across", "")), getattr(self, "export_resolution", ""), getattr(self, "export_legend_scales", False))
            legend, cols, rows, pw_in, ph_in = plan["legend"], plan["cols"], plan["rows"], plan["pw_in"], plan["ph_in"]
            pad, row_extra = PANEL_PAD_IN, PANEL_TITLE_IN
            for fmt, chosen in paths.items():             # (each format is made on its own: the SVG holds its gray cells as pictures)
                legend_k = 1.0 if fmt == "svg" else plan["legend_k"]            # (an SVG has no resolution: its legend is as usual)
                band_h = plan["band_std"] * legend_k
                fig = Figure(figsize=(cols * (pw_in + pad), rows * (ph_in + pad + row_extra) + band_h))
                FigureCanvasAgg(fig)
                fw, fh = fig.get_size_inches()
                for k, t in enumerate(self.tiles):
                    r, c = divmod(k, cols)
                    x0 = c * (pw_in + pad) / fw
                    y0 = 1 - (r + 1) * (ph_in + pad + row_extra) / fh
                    self.draw_section_panel(fig, [x0, y0, pw_in / fw, ph_in / fh], t, fmt,
                                            scalebar=k == 0 and getattr(self, "export_scalebar", True))     # (on the first panel)
                if legend is not None:
                    self.draw_legend_band(fig, legend, fw, fh, band_h, legend_k)
                self.var_status.set(f"Saving {fmt}...")
                self.root.update()
                fig.savefig(chosen, dpi=h["SECTION_MAPS_SAVE_DPI"] if fmt == "svg" else plan["dpi"], **({"pil_kwargs": JPG_ARGS} if fmt == "jpg" else {}))         # (for an SVG the dpi is that of the pictures in it)
                written.append(chosen)
            folders = list(dict.fromkeys(str(p.parent) for p in written))
            self.var_status.set(f"Saved {', '.join(p.name for p in written)} to {' and '.join(folders)} "
                                f"({cols} panels across, {rows} down; {fw:.0f} x {fh:.0f} in).")
        except Exception as e:
            self.var_status.set(f"Could not save section maps: {e}")
            print(f"Could not save section maps: {e}", flush=True)
        self.end_wait()

    def save_section_folder(self, fmts):
        """Save section maps as a folder of separate images: the folder is picked in a folder dialog, and gets section01.<fmt>, section02.<fmt>, ...
        (one panel each, with its title, at the chosen resolution) and legend.<fmt> if the view has a legend (user, 2026-12-08), for each format in
        `fmts` (a list, or one format)."""
        fmts = [fmts] if isinstance(fmts, str) else list(fmts)
        from matplotlib.figure import Figure
        from matplotlib.backends.backend_agg import FigureCanvasAgg
        n = len(self.tiles)
        # (the folder's name, proposed from what is shown, e.g. subclass_sections_1-69, in the data folder; a Save dialog, since a folder dialog
        # cannot propose a name for a new folder: the name typed is the folder made)
        token = re.sub(r"^all_", "", getattr(self, "view_token", "view"))
        proposed = f"{safe_token(token)}_sections_1-{n}" + ("_ROI_only" if self.var_roi_only.get() else "")             + ("_CCF-overlay" if any(t["pc"].outlines for t in self.tiles) else "")
        chosen = filedialog.asksaveasfilename(parent=self.root, title="Save the section maps: name the folder for the images", initialdir=str(self.target_dir()),
                                              initialfile=proposed, confirmoverwrite=False, filetypes=[("Folder", "*")])
        if not chosen:
            self.var_status.set("Save section maps cancelled.")
            return
        out = Path(chosen)
        if out.exists() and not out.is_dir():
            self.var_status.set(f"Could not save section maps: {out} is a file, not a folder.")
            return
        plan = self.section_map_plan(parse_panels_across(getattr(self, "export_panels_across", "")), getattr(self, "export_resolution", ""), getattr(self, "export_legend_scales", False))
        digits = max(2, len(str(n)))
        legend = plan["legend"]
        names = {fmt: [out / f"section{k + 1:0{digits}d}.{fmt}" for k in range(n)] for fmt in fmts}
        legend_paths = {fmt: out / f"legend.{fmt}" for fmt in fmts}
        if not self.confirm_replacing([p for fmt in fmts for p in names[fmt] + ([legend_paths[fmt]] if legend is not None else [])]):
            self.var_status.set("Save section maps cancelled.")
            return
        self.begin_wait("Saving the section maps...")
        try:
            out.mkdir(parents=True, exist_ok=True)
            pw_in, ph_in, pad, row_extra = plan["pw_in"], plan["ph_in"], PANEL_PAD_IN, PANEL_TITLE_IN
            for fmt in fmts:
                dpi = self.host["SECTION_MAPS_SAVE_DPI"] if fmt == "svg" else plan["dpi"] * FOLDER_RESOLUTION_FACTOR       # (for an SVG the dpi is that of the pictures in it)
                save_args = {"pil_kwargs": JPG_ARGS} if fmt == "jpg" else {}
                for k, t in enumerate(self.tiles):
                    self.var_status.set(f"Saving section {k + 1} of {n}" + (f" ({fmt.upper()})" if len(fmts) > 1 else "") + "...")
                    self.root.update()
                    fw, fh = pw_in + pad, ph_in + pad + row_extra
                    fig = Figure(figsize=(fw, fh))
                    FigureCanvasAgg(fig)
                    ax, width_mm = self.draw_section_panel(fig, [pad / 2 / fw, pad / 2 / fh, pw_in / fw, ph_in / fh], t, fmt,
                                                           scalebar=getattr(self, "export_scalebar", True), frame=False)       # (each image stands alone: a bar on every one; no box round it)
                    pixel_um = self.panel_pixel_um(fig, ax, width_mm, dpi)          # (recorded in the file, for the section assembler)
                    fig.savefig(names[fmt][k], dpi=dpi, **self.pixel_um_save_args(fmt, pixel_um, save_args))
                if legend is not None:                 # (its own file: as wide as a panel, or 8 inches if that is wider; Standard pixels unless the resolution applies to it)
                    lw = max(pw_in + pad, 8.0)
                    lh = self.legend_band_height(legend, lw)
                    fig = Figure(figsize=(lw, lh))
                    FigureCanvasAgg(fig)
                    self.draw_legend_band(fig, legend, lw, lh, lh, 1.0)
                    legend_dpi = self.host["SECTION_MAPS_SAVE_DPI"] if fmt == "svg" or not getattr(self, "export_legend_scales", False) else plan["dpi"] * FOLDER_RESOLUTION_FACTOR
                    fig.savefig(legend_paths[fmt], dpi=legend_dpi, **save_args)
            self.var_status.set(f"Saved {n} section image{'s' if n != 1 else ''}" + (" and the legend" if legend is not None else "")
                                + f" ({', '.join(f.upper() for f in fmts)}) to {out}.")
        except Exception as e:
            self.var_status.set(f"Could not save section maps: {e}")
            print(f"Could not save section maps: {e}", flush=True)
        self.end_wait()

    def draw_section_panel(self, fig, rect, t, fmt, scalebar=False, frame=True):
        """One section panel `t`, as on the screen, in axes at `rect` ([x0, y0, w, h], fractions of `fig`), for the format `fmt` (in an SVG the gray
        cells are pictures). `frame`: the black box round the panel (a folder of separate images has none; user, 2026-12-08)."""
        from matplotlib.patches import Rectangle
        if t.get("dirty") or not t["pc"].layers:
            self.build_tile(t)
        pc = t["pc"]
        ax = fig.add_axes(rect)
        ax.set_aspect("equal", adjustable="box")
        w, hh = pc.size()
        xl = (pc.cx - w / (2 * pc.scale), pc.cx + w / (2 * pc.scale))
        yl = (pc.cy - hh / (2 * pc.scale), pc.cy + hh / (2 * pc.scale))
        ax.set_xlim(xl)
        ax.set_ylim(yl[1], yl[0])                            # (a section's y grows downward)
        ax.set_xticks([])
        ax.set_yticks([])
        if not frame:
            for spine in ax.spines.values():
                spine.set_visible(False)             # (the background color still fills the panel)
        ax.set_facecolor(tuple(v / 255 for v in pc.bgcolor))
        ax.set_title(t["title"].get(), fontsize=9, loc="left", pad=3)
        pw_in = rect[2] * fig.get_size_inches()[0]                 # (the panel's width on the page)
        pts_per_mm = 72.0 * pw_in / (xl[1] - xl[0])
        from abc_tk_umap import DOT_MM, GREY, LIGHT_GREY, SHAPE_MARKERS, SHAPE_SCALE, SHAPE_DRAW_RANK, mpl_marker, open_marker_size
        zero_rgb = np.array(self.zero_color()) if self.zero_color() is not None else None
        for lay in pc.layers:
            dot_mm = lay.get("size_mm", DOT_MM) * pc.dot_factor          # (a dot's width on the tissue, as on the screen: the Cell size slider)
            m = (lay["x"] >= xl[0]) & (lay["x"] <= xl[1]) & (lay["y"] >= yl[0]) & (lay["y"] <= yl[1])
            x, y, rgb = lay["x"][m], lay["y"][m], lay["rgb"][m]
            shown = rgb if pc.cell_alpha >= 0.999 else np.rint(rgb * pc.cell_alpha + np.asarray(pc.bgcolor) * (1.0 - pc.cell_alpha))      # (dimmed, as on the screen)
            if lay.get("ring") is not None:            # (the Mixed view's circled cells: the dot, and its circle outside it, as on the screen)
                if len(x):
                    ring = lay["ring"][m]
                    if pc.cell_alpha < 0.999:
                        ring = np.rint(ring * pc.cell_alpha + np.asarray(pc.bgcolor) * (1.0 - pc.cell_alpha))
                    draw_rings(ax, x, y, shown, ring, dot_mm * pts_per_mm, lay.get("ring_ratio", 1.0))
                continue
            marks = lay["marks"][m] if lay.get("marks") is not None else None         # (a marker code for each cell: the shape of its group)
            # (in an SVG the gray cells, many thousands of them, are pictures: a vector dot apiece would make the file huge. They are told by
            # their color, so that the gray ones of a layer that is mostly colored, or the other way round, are found too.)
            if fmt == "svg" and not lay.get("gray"):
                gray = (rgb == GREY).all(axis=1) | (rgb == LIGHT_GREY).all(axis=1)
                if zero_rgb is not None:
                    gray |= (rgb == zero_rgb).all(axis=1)                  # (and the cells with no expression, in a gene view)
                parts = ((gray, True), (~gray, False))
            else:
                parts = ((np.ones(len(x), bool), fmt == "svg" and bool(lay.get("gray"))),)
            for sel, raster in parts:
                if not sel.any():
                    continue
                codes = np.unique(marks[sel]) if marks is not None else [0]
                for code in sorted(codes, key=lambda c: SHAPE_DRAW_RANK[SHAPE_MARKERS[int(c) % 10]]):     # (spiky shapes over blocky ones, as on the screen)
                    sub = sel & (marks == code) if marks is not None else sel
                    marker, is_open = SHAPE_MARKERS[int(code) % 10], int(code) >= 10
                    s = (dot_mm * pts_per_mm * SHAPE_SCALE[marker]) ** 2          # (each shape with the disc's ink, as on the screen)
                    if is_open:                    # (its line in proportion to its size, inside its edge, as on the screen: not a fixed width)
                        box, lw = open_marker_size(dot_mm * pts_per_mm, marker)
                        ax.scatter(x[sub], y[sub], facecolors="none", edgecolors=shown[sub] / 255.0, marker=mpl_marker(marker), s=box ** 2,
                                   linewidths=lw, rasterized=raster)
                    else:
                        ax.scatter(x[sub], y[sub], c=shown[sub] / 255.0, marker=mpl_marker(marker), s=s, linewidths=0,
                                   rasterized=raster)
        if pc.outlines and getattr(pc, "outline_alpha", 1.0) > 0.001:     # (the CCF atlas box: the regions' outlines, as on the screen)
            from matplotlib.collections import LineCollection
            seen = [np.vstack([p, p[:1]]) for p in pc.outlines
                    if p[:, 0].max() >= xl[0] and p[:, 0].min() <= xl[1] and p[:, 1].max() >= yl[0] and p[:, 1].min() <= yl[1]]
            ink = "#d7d7d7" if sum(pc.bgcolor) < 300 else "#5a5a5a"
            ax.add_collection(LineCollection(seen, colors=ink, linewidths=0.4 * pc.outline_px,       # (as wide as on the screen,
                                         alpha=min(1.0, getattr(pc, "outline_alpha", 1.0))))     #  and as see-through)
        for _it, a, b, c2, d in pc.rects:
            ax.add_patch(Rectangle((a, b), c2 - a, d - b, fill=False, edgecolor="#ff8c00", linestyle=(0, (4, 2)), linewidth=1.2))
        if scalebar:                               # (the dialog's "Include a scale bar")
            from abc_tk_umap import SCALEBAR_UM
            view_mm = xl[1] - xl[0]
            cands = [u for u in SCALEBAR_UM if u <= view_mm * 1000 * 0.22]
            um = cands[-1] if cands else SCALEBAR_UM[0]
            ink = "white" if sum(pc.bgcolor) < 300 else "black"
            bx0 = xl[0] + 0.06 * view_mm
            by = yl[1] - 0.06 * (yl[1] - yl[0])
            ax.plot([bx0, bx0 + um / 1000], [by, by], color=ink, linewidth=1.25, solid_capstyle="butt")      # (half the old 2.5; user, 2026-12-08)
            ax.text(bx0 + um / 2000, by - 0.01 * view_mm, f"{um:g} µm" if um < 1000 else f"{um / 1000:g} mm", color=ink, fontsize=8,
                    ha="center", va="bottom")
        return ax, xl[1] - xl[0]

    @staticmethod
    def panel_pixel_um(fig, ax, width_mm, dpi):
        """The tissue's microns per pixel of a panel saved at `dpi` (its axes as placed after the equal aspect is applied)."""
        ax.apply_aspect()
        return width_mm * 1000.0 / (ax.get_position().width * fig.get_size_inches()[0] * dpi)

    @staticmethod
    def pixel_um_save_args(fmt, pixel_um, save_args):
        """savefig's arguments for a single-section image that records its pixel size, for the section assembler (and anything that reads a
        picture's resolution) to read (user, 2026-12-08): the text "pixel_um=<value>" (a JPEG's comment, a PNG's text chunk "pixel_um"), and
        the resolution set to the tissue's (dots per inch = 25400 / pixel_um, which a JPEG can hold up to 65535)."""
        if fmt not in ("png", "jpg") or not pixel_um > 0:
            return save_args
        tissue_dpi = 25400.0 / pixel_um
        pil = dict(save_args.get("pil_kwargs", {}))
        if fmt == "png" or tissue_dpi <= 65535:
            pil["dpi"] = (tissue_dpi, tissue_dpi)
        out = dict(save_args, pil_kwargs=pil)
        if fmt == "jpg":
            pil["comment"] = f"ABC atlas browser section map; pixel_um={pixel_um:.6g}"
        else:
            out["metadata"] = {"pixel_um": f"{pixel_um:.6g}", "Software": "ABC atlas browser section map"}
        return out

    # ---- Export DEGs / expression

    def imputed_for_export(self):
        """The imputed dataset (loaded now, with the browser's own prompt, if it is not), or None."""
        if not self.has_imputed:
            return None
        if self.imputed_state["adata"] is None and self.ensure_imputed:
            self.ensure_imputed(self.imputed_state, self.abc_cache)
        return self.imputed_state["adata"]

    def ask_csv_paths(self, what, prefix, token, has_counts, has_imputed):
        """{"merfish": path, "imputed": path} for the .csv files an export of `what` will write: a Save dialog for each of the two datasets that
        has data (a file is only written if its dataset has something to put in it), each proposing `<prefix>_<token>_<dataset>.csv`. None if a
        dialog was cancelled (nothing is exported then)."""
        paths = {}
        for key, present in (("merfish", has_counts), ("imputed", has_imputed)):
            if not present:
                continue
            proposed = self.host["unique_export_paths"](self.target_dir(), f"{prefix}_{token}_{key}", (".csv",))[".csv"].name
            path = self.ask_save_path(f"Save the {what} of the {'MERFISH' if key == 'merfish' else 'imputed'} dataset", proposed, ".csv", "CSV file")
            if path is None:
                return None
            paths[key] = path
        return paths

    def export_degs(self):
        if self.busy:
            return
        chosen = self.group_choice("exporting DE genes")
        if chosen is None:
            return
        level, targets = chosen
        h = self.host
        mixed = level is None
        if mixed:        # (groups of several levels: a reference group is named at one level, so it is not offered)
            ids_arr, targets, gids = self.mixed_membership(targets)
            level, level_name = "mixed", "Group"
            tag = lambda t: gids[t].replace(":", "")
            choice = h["prompt_deg_comparison_mode"](self.root, f"DEGs for {', '.join(gids[t] for t in targets)}", level_name,
                                                     n_selected=len(targets), allow_reference=False)
        else:
            level_name = LEVEL_LONG[level]
            ids_arr = self.level_ids(level)
            tag = core.key_text
            choice = h["prompt_deg_comparison_mode"](self.root, f"DEGs for {level_name} {', '.join(core.typed_text(t) for t in targets)}", level_name,
                                                     n_selected=len(targets))
        if choice is None:
            self.var_status.set("DEG export cancelled.")
            return
        mode, reference = choice["mode"], choice["reference"]
        eff = [t for t in targets if t != reference] if mode == "reference" else list(targets)
        if not eff:
            self.var_status.set(f"Every entered {level_name.lower()} ID equals the reference ({reference}); nothing to compare.")
            return
        if mode == "each_other" and len(eff) < 2:
            self.var_status.set("Comparing the groups with each other needs at least 2 groups.")
            return
        adata, sc, has_counts = self.adata, h["sc"], self.has_counts
        imputed_full = self.imputed_for_export()
        token = safe_token(f"{level}_{'-'.join(tag(t) for t in eff)}"
                           + {"reference": f"_vsRef{reference}", "each_other": "_vsEachOther"}.get(mode, ""), level)
        paths = self.ask_csv_paths("DE genes", "DEG", token, has_counts, imputed_full is not None)
        if paths is None:
            self.var_status.set("DEG export cancelled.")
            return

        label = (lambda t: gids[t]) if mixed else core.group_id_value

        def compared(data, ids, t, base):
            """The DE table of group `t` against the cells the chosen mode compares it with, or None if either side has no cells."""
            if mode == "reference":
                keep = core.in_group(ids, t) | (ids == reference)
            elif mode == "each_other":
                keep = np.zeros(len(ids), dtype=bool)
                for u in eff:
                    keep |= core.in_group(ids, u)
            else:
                keep = None
            comp, gm = (data, core.in_group(ids, t)) if keep is None else (data[keep], core.in_group(ids[keep], t))
            if not gm.any() or gm.all():
                return None
            df = h["compute_de_genes"](comp, gm, log1p_base=base)
            df.insert(0, "group_id", label(t))
            if mode == "reference":
                df.insert(1, "reference_id", reference)
            elif mode == "each_other":
                df.insert(1, "compared_with", " + ".join(str(label(u)) for u in eff if u != t))
            return df

        def work():
            written, skipped = [], []
            if has_counts:
                m = self.counts_adata()
                sc.pp.normalize_total(m)
                sc.pp.log1p(m)
                frames = [df for df in (compared(m, ids_arr, t, None) for t in eff) if df is not None]
                if frames:
                    out = pd.concat(frames, ignore_index=True)
                    path = paths["merfish"]
                    out.to_csv(path, index=False)
                    written.append((path, len(out), len(frames)))
                else:
                    skipped.append("MERFISH (no specified ID had both its own cells and a group to compare with)")
            else:
                skipped.append("MERFISH (no counts layer on this dataset)")
            if imputed_full is not None:
                pos = core.cell_positions(adata.obs_names, imputed_full.obs_names)
                found = pos >= 0
                if found.any():
                    sub = h["materialize_subset"](imputed_full, pos[found])
                    iid = ids_arr[found]
                    frames = [df for df in (compared(sub, iid, t, 2) for t in eff) if df is not None]
                    if frames:
                        out = pd.concat(frames, ignore_index=True)
                        path = paths["imputed"]
                        out.to_csv(path, index=False)
                        written.append((path, len(out), len(frames)))
                    else:
                        skipped.append("imputed (no specified ID had both its own cells and a group to compare with)")
                else:
                    skipped.append("imputed (none of this run's cells found in the imputed dataset)")
            elif self.has_imputed:
                skipped.append("imputed (dataset not loaded)")
            return written, skipped

        def done(res):
            if isinstance(res, BaseException):
                self.var_status.set(f"Could not export DE genes: {res}")
                return
            written, skipped = res
            if written:
                summary = "; ".join(f"{p.name} ({n} rows, {k} of {len(eff)} IDs)" for p, n, k in written)
                versus = f" vs. reference {level_name.lower()} {reference}" if mode == "reference" else ""
                after = {"each_other": " Each group against the other chosen groups together.",
                         "others": " Each group against all the other cells." if mixed else ""}.get(mode, "")
                msg = f"Exported {summary}{versus} to {', '.join(sorted({str(p.parent) for p, _n, _k in written}))}.{after}"
                if skipped:
                    msg += f" Skipped: {'; '.join(skipped)}."
                self.var_status.set(msg)
            else:
                self.var_status.set(f"Could not export DE genes: {'; '.join(skipped) or 'nothing to export'}.")

        self.background("Computing DE genes...", work, done)

    def export_expression(self):
        if self.busy:
            return
        chosen = self.group_choice("exporting expression")
        if chosen is None:
            return
        level, targets = chosen
        h = self.host
        if level is None:        # (groups of several levels: a cell counts in the finest group it is in)
            ids_arr, targets, gids = self.mixed_membership(targets)
            level = "mixed"
            tag = lambda t: gids[t].replace(":", "_")
        else:
            ids_arr = self.level_ids(level)
            tag = core.key_text
        adata, sc, has_counts = self.adata, h["sc"], self.has_counts
        imputed_full = self.imputed_for_export()
        token = safe_token(f"{level}_{'-'.join(tag(t) for t in targets)}", level)
        paths = self.ask_csv_paths("expression", "EXPR", token, has_counts, imputed_full is not None)
        if paths is None:
            self.var_status.set("Expression export cancelled.")
            return

        def work():
            written, skipped = [], []
            if has_counts:
                m = self.counts_adata()
                sc.pp.normalize_total(m)
                sc.pp.log1p(m)
                df = pd.DataFrame({"gene_symbol": m.var["gene_symbol"].values, "ensembl_id": m.var_names})
                included = []
                for t in targets:
                    gm = core.in_group(ids_arr, t)
                    if gm.any():
                        df[f"mean_log2_expr_{tag(t)}"] = h["mean_log2_expression"](m, gm, log1p_base=None).values
                        included.append(t)
                if included:
                    df = df.sort_values("gene_symbol", kind="stable").reset_index(drop=True)
                    path = paths["merfish"]
                    df.to_csv(path, index=False)
                    written.append((path, len(df), len(included)))
                else:
                    skipped.append("MERFISH (no specified ID had any matching cells)")
            else:
                skipped.append("MERFISH (no counts layer on this dataset)")
            if imputed_full is not None:
                pos = core.cell_positions(adata.obs_names, imputed_full.obs_names)
                found = pos >= 0
                if found.any():
                    sub = h["materialize_subset"](imputed_full, pos[found])
                    iid = ids_arr[found]
                    df = pd.DataFrame({"gene_symbol": sub.var["gene_symbol"].values, "ensembl_id": sub.var_names})
                    included = []
                    for t in targets:
                        gm = core.in_group(iid, t)
                        if gm.any():
                            df[f"mean_log2_expr_{tag(t)}"] = h["mean_log2_expression"](sub, gm, log1p_base=2).values
                            included.append(t)
                    if included:
                        df = df.sort_values("gene_symbol", kind="stable").reset_index(drop=True)
                        path = paths["imputed"]
                        df.to_csv(path, index=False)
                        written.append((path, len(df), len(included)))
                    else:
                        skipped.append("imputed (no specified ID had any matching cells)")
                else:
                    skipped.append("imputed (none of this run's cells found in the imputed dataset)")
            elif self.has_imputed:
                skipped.append("imputed (dataset not loaded)")
            return written, skipped

        def done(res):
            if isinstance(res, BaseException):
                self.var_status.set(f"Could not export expression: {res}")
                return
            written, skipped = res
            if written:
                msg = ("Exported " + "; ".join(f"{p.name} ({n} rows, {k} of {len(targets)} IDs)" for p, n, k in written)
                       + f" to {', '.join(sorted({str(p.parent) for p, _n, _k in written}))}.")
                if skipped:
                    msg += f" Skipped: {'; '.join(skipped)}."
                self.var_status.set(msg)
            else:
                self.var_status.set(f"Could not export expression: {'; '.join(skipped) or 'nothing to export'}.")

        self.background("Computing expression...", work, done)

    # ---- coordinates and the 3D views

    def cells_frame(self, rows, gid, use_bg):
        """The table rows of the cells `rows` (indexes into the all-cell table when use_bg, else into the run), all of the group called `gid`."""
        bg = self.bg
        if use_bg:
            f = pd.DataFrame({"cell_label": bg["ids"][rows], "group_id": gid, "brain_section_label": bg["sec_arr"][rows]})
            for tl in ("class", "subclass", "supertype", "cluster"):
                v = bg["levels"].get(tl)
                if v is not None:
                    f[tl] = v[rows]
            f["section_x_mm"] = bg["x"][rows]
            f["section_y_mm"] = bg["y"][rows]
            if bg.get("z") is not None:
                f["section_z_mm"] = bg["z"][rows]
            return f
        f = pd.DataFrame({"cell_label": self.adata.obs_names[rows], "group_id": gid})
        if self.section_of is not None:
            f["brain_section_label"] = self.section_of[rows]
        for tl in ("class", "subclass", "supertype", "cluster"):
            if self.info.get(tl) is not None:
                f[tl] = self.info[tl][rows]
        if self.cx is not None:
            f["section_x_mm"] = self.cx[rows]
            f["section_y_mm"] = self.cy[rows]
        return f

    def finish_cells_table(self, frames, use_bg):
        table = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame(columns=["cell_label", "group_id"])
        umap_rows = self.run_index.get_indexer(table["cell_label"])
        in_run = umap_rows >= 0
        table["in_run"] = in_run
        table["umap1"] = np.where(in_run, self.coords[np.maximum(umap_rows, 0), 0], np.nan)
        table["umap2"] = np.where(in_run, self.coords[np.maximum(umap_rows, 0), 1], np.nan)
        return table, ("whole brain" if use_bg else "this run only")

    def selected_group_cells(self, level, targets):
        """(table, scope): one row per cell of the groups: the whole brain when the all-cell table is loaded, else only this run's cells."""
        bg = self.bg
        frames = []
        barr = bg["levels"].get(level) if bg else None
        use_bg = bg is not None and barr is not None and bg.get("sec_arr") is not None
        ids = self.group_keys(level, barr) if use_bg else self.level_ids(level)
        for t in targets:
            rows = np.flatnonzero(core.in_group(ids, t))
            if rows.size:
                frames.append(self.cells_frame(rows, core.group_id_value(t), use_bg))
        return self.finish_cells_table(frames, use_bg)

    def unit_group_id(self, unit):
        level, target = unit
        return f"{level}:{core.key_text(target)}"

    def unit_short(self, unit):
        level, target = unit
        return f"{self.UNIT_ABBREVIATIONS.get(level, level)} {core.key_text(target)}"

    def selected_unit_cells(self, units):
        """(table, scope) like selected_group_cells, for units of several levels (see UmapWindow.parse_units): a cell is in the finest unit it belongs to, so the
        table has each cell once, its group_id the unit's 'level:number'."""
        bg = self.bg
        use_bg = bg is not None and bg.get("sec_arr") is not None and all(bg["levels"].get(level) is not None for level, _ in units)
        depth = {level: i for i, level in enumerate(self.levels)}
        hit = np.zeros(len(bg["ids"]) if use_bg else len(self.adata.obs_names), np.int32)
        for i in sorted(range(len(units)), key=lambda i: (depth.get(units[i][0], 99), i)):           # (coarse first: the finer ones paint over them)
            level, target = units[i]
            ids = self.group_keys(level, bg["levels"][level]) if use_bg else self.level_ids(level)
            hit[core.in_group(ids, target)] = i + 1
        frames = []
        for i, unit in enumerate(units):
            rows = np.flatnonzero(hit == i + 1)
            if rows.size:
                frames.append(self.cells_frame(rows, self.unit_group_id(unit), use_bg))
        return self.finish_cells_table(frames, use_bg)

    def attach_ccf(self, table, shell_points=0):
        h = self.host
        if not h["ensure_ccf_downloaded"](self.abc_cache, parent=self.root):
            return None, False
        aligned, shell = h["run_with_loading_window"](
            "Reading the CCF coordinates (the first read of this 4-million-cell table takes about a minute).",
            lambda: h["load_ccf_for_cells"](self.abc_cache, table["cell_label"].tolist(), shell_points))
        for source, name in (("x_ccf", "ccf_x_mm"), ("y_ccf", "ccf_y_mm"), ("z_ccf", "ccf_z_mm")):
            table[name] = aligned[source].to_numpy()
        names = h["load_parcellation_names"](self.abc_cache)
        if names is not None:
            parcel = aligned["parcellation_index"].to_numpy()
            parcel = np.where(np.isfinite(parcel), parcel, -1).astype(int)
            for column in ("division", "structure", "substructure"):
                table[f"ccf_{column}"] = names[column].reindex(parcel).to_numpy()
        return shell, True

    def export_coordinates(self):
        if self.busy:
            return
        chosen = self.group_choice("exporting coordinates")
        if chosen is None:
            return
        level, targets = chosen
        mixed = level is None        # (groups of several levels: each cell once, in the finest group it is in)
        stem = ("coordinates_mixed_" + "-".join(self.unit_short(u).replace(" ", "") for u in targets)) if mixed else \
            f"coordinates_{level}_{'-'.join(core.key_text(t) for t in targets)}"
        proposed = self.host["unique_export_paths"](self.target_dir(), stem, (".csv",))[".csv"].name
        path = self.ask_save_path("Save the coordinates of the cells of those groups", proposed, ".csv", "CSV file")
        if path is None:
            self.var_status.set("Coordinates export cancelled.")
            return
        self.root.config(cursor="watch")
        self.var_status.set("Gathering cells...")
        self.root.update()
        try:
            table, scope = self.selected_unit_cells(targets) if mixed else self.selected_group_cells(level, targets)
            if table.empty:
                self.var_status.set("None of those IDs has any cells to export.")
            else:
                _shell, have_ccf = self.attach_ccf(table)
                front = ["cell_label", "group_id", "brain_section_label", "class", "subclass", "supertype", "cluster", "section_x_mm", "section_y_mm",
                         "section_z_mm", "ccf_x_mm", "ccf_y_mm", "ccf_z_mm", "ccf_division", "ccf_structure", "ccf_substructure", "in_run", "umap1", "umap2"]
                table = table[[c for c in front if c in table.columns]]
                table.to_csv(path, index=False)
                self.var_status.set(f"Saved {len(table):,} cells ({scope})" + ("" if have_ccf else " (no CCF columns: the CCF atlas files could not be downloaded)") + f" to {path}.")
        except Exception as e:
            self.var_status.set(f"Could not export coordinates: {e}")
            print(f"Could not export coordinates: {e}", flush=True)
        self.root.config(cursor="")

    def ask_3d_jitter(self):
        """Ask how to make the 3D page: whether to jitter the section-axis coordinate of the cells (they sit on the planes of the sections, which looks
        layered), and whether to add envelope surfaces (they make the file much bigger). (the spread in mm (0 = none), the envelopes' smoothness 1 to 6 or
        None for no envelopes, the landmarks to mark: 'bregma' and/or 'lambda', whether to add the outlines and surfaces of the regions the cells are in), or None
        if cancelled. The last answers are the defaults."""
        import tkinter as tk
        from tkinter import ttk
        top = tk.Toplevel(self.root)
        top.title("3D in browser")
        top.transient(self.root)
        top.resizable(False, False)
        on = tk.BooleanVar(top, getattr(self, "jitter_3d_on", True))
        spread = tk.StringVar(top, getattr(self, "jitter_3d_mm", "0.15"))
        envelopes_on = tk.BooleanVar(top, getattr(self, "envelopes_3d_on", False))
        smoothness = tk.StringVar(top, getattr(self, "envelope_smoothness_3d", "3"))
        landmarks_on = tk.BooleanVar(top, getattr(self, "landmarks_3d_on", True))
        regions_on = tk.BooleanVar(top, getattr(self, "regions_3d_on", False))
        body = ttk.Frame(top, padding=12)
        body.pack()
        ttk.Checkbutton(body, text="Randomly jitter the section-axis (z) position of the cells", variable=on).grid(row=0, column=0, columnspan=3, sticky="w")
        ttk.Label(body, text="Spread, +/- mm:").grid(row=1, column=0, sticky="w", pady=(8, 0))
        ttk.Entry(body, textvariable=spread, width=6).grid(row=1, column=1, sticky="w", padx=4, pady=(8, 0))
        ttk.Label(body, foreground="#555555", wraplength=300, justify="left",
                  text="The cells lie on the planes of the sections, which gives a layered look. Jitter spreads them out along that axis "
                       "(by default +/- 0.15 mm). Only the picture changes.").grid(row=2, column=0, columnspan=3, sticky="w", pady=(6, 0))
        ttk.Separator(body).grid(row=3, column=0, columnspan=3, sticky="ew", pady=(10, 6))
        ttk.Checkbutton(body, text="Add a surface around the 8 biggest groups", variable=envelopes_on).grid(row=4, column=0, columnspan=3, sticky="w")
        ttk.Label(body, text="Smoothness, 1 to 6:").grid(row=5, column=0, sticky="w", pady=(6, 0))
        smooth_box = ttk.Spinbox(body, from_=1, to=6, textvariable=smoothness, width=4, state="normal")
        smooth_box.grid(row=5, column=1, sticky="w", padx=4, pady=(6, 0))
        ttk.Label(body, foreground="#555555", wraplength=300, justify="left",
                  text="Note: this makes the file bigger (about 1 MB for each group) and a little slower to open."
                  ).grid(row=6, column=0, columnspan=3, sticky="w", pady=(6, 0))

        ttk.Separator(body).grid(row=7, column=0, columnspan=3, sticky="ew", pady=(10, 6))
        ttk.Checkbutton(body, text="Mark bregma and lambda with small red cubes", variable=landmarks_on).grid(row=8, column=0, columnspan=3, sticky="w")
        ttk.Label(body, foreground="#555555", wraplength=300, justify="left",
                  text="Bregma as set in Settings; lambda about 4.2 mm behind it. Only when the cells have CCF coordinates."
                  ).grid(row=9, column=0, columnspan=3, sticky="w", pady=(4, 0))
        ttk.Separator(body).grid(row=10, column=0, columnspan=3, sticky="ew", pady=(10, 6))
        ttk.Checkbutton(body, text="Add outlines and surfaces of the regions the cells are in", variable=regions_on).grid(row=11, column=0, columnspan=3, sticky="w")
        ttk.Label(body, foreground="#555555", wraplength=300, justify="left",
                  text="The brain, ventricles and white-matter tracts are always shown."
                  ).grid(row=12, column=0, columnspan=3, sticky="w", pady=(4, 0))

        def show_smoothness(*_):
            smooth_box.configure(state="normal" if envelopes_on.get() else "disabled")
        envelopes_on.trace_add("write", show_smoothness)
        show_smoothness()
        result = []

        def ok():
            try:
                mm = max(0.0, float(spread.get())) if on.get() else 0.0
            except ValueError:
                spread.set("0.15")
                return
            try:
                step = min(6, max(1, int(float(smoothness.get())))) if envelopes_on.get() else None
            except ValueError:
                smoothness.set("3")
                return
            self.jitter_3d_on, self.jitter_3d_mm = on.get(), spread.get()
            self.envelopes_3d_on = envelopes_on.get()
            if step is not None:
                self.envelope_smoothness_3d = str(step)
            self.landmarks_3d_on, self.regions_3d_on = landmarks_on.get(), regions_on.get()
            result.append((mm, step, ("bregma", "lambda") if landmarks_on.get() else (), regions_on.get()))
            top.destroy()
        buttons = ttk.Frame(body)
        buttons.grid(row=13, column=0, columnspan=3, sticky="e", pady=(10, 0))
        ttk.Button(buttons, text="Cancel", command=top.destroy).pack(side="right")
        ttk.Button(buttons, text="Open", command=ok).pack(side="right", padx=(0, 6))
        top.bind("<Return>", lambda e: ok())
        top.bind("<Escape>", lambda e: top.destroy())
        self.center_dialog(top)
        hold_input(top)
        self.root.wait_window(top)
        return result[0] if result else None

    def center_dialog(self, top, owner=None):
        """Put the dialog `top` in the middle of `owner` (the window by default): a new window otherwise opens wherever the system puts it, often in a corner of the screen."""
        import tkinter as tk
        owner = owner or self.root
        try:
            top.update_idletasks()
            screen_area.center_over(top, owner)
        except tk.TclError:
            pass

    def prepare_3d(self, action, jitter_mm=0.0):
        selection = self.group_selection(action)
        if selection is None:
            return None
        level, targets = selection["level"], selection["targets"]
        mixed = bool(selection.get("mixed"))
        h = self.host
        table, scope = self.selected_unit_cells(targets) if mixed else self.selected_group_cells(level, targets)
        if table.empty:
            self.var_status.set("None of those IDs has any cells to show.")
            return None
        shell, have_ccf = self.attach_ccf(table, shell_points=h["THREED_SHELL_POINTS"])
        if have_ccf:
            columns = ("ccf_z_mm", "ccf_x_mm", "ccf_y_mm")
            axis_labels = ("left - right (CCF z, mm)", "anterior - posterior (CCF x, mm)", "dorsal - ventral (CCF y, mm)")
            shell_xyz = shell[:, [2, 0, 1]]
            outline = h["brain_outline_segments"](shell_xyz)
        else:
            columns = ("section_x_mm", "section_z_mm", "section_y_mm")
            axis_labels = ("section x (mm)", "section position (mm)", "section y (mm)")
            shell_xyz, outline = None, None
        level_name = "Groups" if mixed else LEVEL_LONG[level]
        groups = []
        for t in targets:
            rows = table[table["group_id"] == (self.unit_group_id(t) if mixed else core.group_id_value(t))]
            hover = None
            if have_ccf and "ccf_structure" in rows.columns:
                hover = (rows["ccf_structure"].fillna("?").astype(str) + " | section " + rows["brain_section_label"].astype(str).str.rsplit(".", n=1).str[-1]).to_numpy()
            color = selection["colors"].get(t)
            xyz = rows[list(columns)].to_numpy(dtype=float)
            if jitter_mm > 0:                    # (the middle column is the one across the sections)
                xyz[:, 1] += np.random.default_rng().uniform(-jitter_mm, jitter_mm, len(xyz))
            groups.append({"label": f"{self.unit_short(t) if mixed else level_name + ' ' + core.key_text(t)} ({len(rows):,})",
                           "color": hexcolor(color) if color is not None else "red", "xyz": xyz, "hover": hover})
        names = [self.unit_short(t) for t in targets] if mixed else [core.key_text(t) for t in targets]
        structures = table["ccf_structure"].to_numpy() if have_ccf and "ccf_structure" in table.columns else None
        return {"groups": groups, "shell_xyz": shell_xyz, "outline": outline, "axis_labels": axis_labels, "structures": structures,
                "title": f"3D view: {level_name.lower()} {', '.join(names if mixed else [core.typed_text(t) for t in targets])} ({scope})", "have_ccf": have_ccf,
                "level": level, "targets": targets,
                "stem": ("3d_mixed_" + "-".join(n.replace(" ", "") for n in names)) if mixed else f"3d_{level}_{'-'.join(core.key_text(t) for t in targets)}"}

    def show_3d_browser(self):
        if self.busy:
            return
        try:
            import plotly  # noqa: F401
        except ImportError:
            self.var_status.set("The browser 3D view needs plotly: run  python -m pip install plotly  and restart.")
            return
        if self.group_selection("opening the 3D view") is None:
            return
        choice = self.ask_3d_jitter()
        if choice is None:
            return
        jitter, envelope_smoothness, landmarks, with_regions = choice
        self.root.config(cursor="watch")
        self.var_status.set("Preparing the 3D view...")
        self.root.update()
        try:
            p = self.prepare_3d("opening the 3D view", jitter)
            if p is not None:
                h = self.host
                proposed = h["unique_export_paths"](self.target_dir(), p["stem"], (".html",))[".html"].name
                self.root.config(cursor="")
                path = self.ask_save_path("Save the 3D view", proposed, ".html", "HTML page")        # (the name and the folder can be changed)
                if path is None:
                    self.var_status.set("3D view cancelled.")
                    return
                path = Path(path)
                target = path.parent
                self.root.config(cursor="watch")
                # (no regions asked for: none are chosen, so none are built)
                edges = h["build_3d_edges"](self.abc_cache, p["structures"] if with_regions else None, self.root) if p["have_ccf"] else None
                self.var_status.set("Writing the 3D page...")
                self.root.update()
                h["write_3d_group_html"](p["groups"], p["shell_xyz"], p["outline"], p["axis_labels"], p["title"], path, edges=edges,
                                       envelope_smoothness=envelope_smoothness, landmarks=landmarks if p["have_ccf"] else ())
                h["open_with_default_viewer"](path)
                self.var_status.set(f"Opened {path.name} in your browser (saved in {target}).")
        except Exception as e:
            self.var_status.set(f"Could not open the 3D view in the browser: {e}")
            print(f"Could not open the 3D view in the browser: {e}", flush=True)
        self.root.config(cursor="")


LEVEL_LONG = {"class": "Class", "subclass": "Subclass", "supertype": "Supertype", "cluster": "Cluster", "leiden": "Leiden", "neurotransmitter": "Neurotransmitter"}

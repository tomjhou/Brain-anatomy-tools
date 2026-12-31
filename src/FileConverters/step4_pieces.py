"""
step4_pieces.py

Step 4 (jpx_aligner): pieces of a section's tissue moved or hidden on their own, for tissue that broke and was mounted with a
part in the wrong place (a cortex flap, the cerebellum), or debris and folds to hide. A piece (neuroinfo_stack.Piece) is an
outline on the section's source image with its own move and turn, after the section's; Step 4's view and the export draw it
from the source (ns.place_pieces), so nothing is resampled twice.

The Pieces box (right of the picture): "Edit pieces" on, the image's mouse works on pieces instead of the section:
  Split outline     two things in one outline: cut in two, both pieces. At the outline's narrowest point, or, with two
                    lines of the outline selected, through those (Edit pieces off: click the outline, click a line, Shift-click the
                    other; or drag a box over the neck) (outline_split.py). With Edit pieces off the parts are pieces too, and
                    the picture is left alone: click one, and Remove part (or Delete) takes it out of the outline (user, 2026-12-30).
                    Again: the part (or, Edit pieces on, the piece) selected is split, not the whole outline
  Pick a piece      then click the tissue: the separate blob under the pointer (what is brighter than the background, or
                    darker on a brightfield scan) becomes a piece
  Draw around one   click points around it; click the first point again, double-click, or Enter to close it (Backspace: the
                    last point off; Esc: stop)
  drag a piece      move it;  Shift-drag or right-drag: turn it about its centre;  a drag off the pieces pans the view
  arrows, [ ]       nudge, turn the selected piece;  H: hide or show it;  Delete: hide it (its tissue is deleted)
Delete tissue / Reset / Unsplit act on the selected piece. Every change is a step of the window's one Undo.
The section keeps its one whole outline (case_points); shown, leveled with and sent to Step 6 is what is left of it without the
pieces moved or hidden (Section.rest_points; user, 2026-12-30).
"""

import math
import time

import numpy as np
import cv2
import tkinter as tk
from tkinter import ttk

import neuroinfo_stack as ns
import outline_split
import step4_redraw
from tooltip import Tooltip

PIECE_COLOR = "#ff9a2e"          # (orange, as Step 6's anchors: "this moves on its own")
SELECTED_COLOR = "#ffe0a0"
HIDDEN_COLOR = "gray60"
DRAW_COLOR = "#5be37d"
CLOSE_PX = 10                    # (a click this near the first point closes the outline being drawn)
NUDGE_UM, NUDGE_BIG_UM = 5.0, 50.0
ROT_STEP, ROT_BIG_STEP = 0.1, 1.0


MIN_SEPARATION = 0.75            # (found_tissue: below it, the picture has no tissue to tell from its background)


def tissue_side(lum):
    """Tissue in a greyscale picture (uint8): H x W uint8 0/1, the pixels on the other side of an Otsu threshold from the
    background (the picture's edge says which side: a brightfield scan's background is bright), specks taken out."""
    thr, _ = cv2.threshold(lum, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    edge = np.concatenate([lum[0], lum[-1], lum[:, 0], lum[:, -1]])
    tissue = (lum < thr) if np.median(edge) > thr else (lum > thr)
    return cv2.morphologyEx(tissue.astype(np.uint8), cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))


def found_tissue(img, min_frac=0.05, max_frac=0.98):
    """The tissue of a section picture with no outline (H x W x C, any bit depth), for the display's Auto levels: H x W bool,
    or None when what is found can't be tissue (under min_frac or over max_frac of the picture: a blank section's noise, or
    no background to tell it from). Each channel scaled by its own 1st-99.5th percentiles of the non-empty pixels (so any
    brightness scale), averaged, smoothed, then tissue_side (if Otsu's split is a real one: MIN_SEPARATION); pieces under
    0.5 % of the picture dropped, holes filled."""
    img = np.asarray(img)
    if img.ndim == 2:
        img = img[..., None]
    h, w = img.shape[:2]
    lum = np.zeros((h, w), np.float32)
    for c in range(img.shape[2]):
        v = img[..., c].astype(np.float32)
        nz = v[v > 0]
        if nz.size < 100:
            continue
        lo, hi = np.percentile(nz[:: max(1, nz.size // 200_000)], (1, 99.5))
        if hi > lo:
            lum += np.clip((v - lo) / (hi - lo), 0, 1)
    if not lum.any():
        return None
    lum = np.round(cv2.GaussianBlur(lum / lum.max(), (0, 0), 2.0) * 255).astype(np.uint8)
    # (two real populations, or one split in two? Otsu's separation, between-class / total variance: 0.84-0.94 for sections,
    # about 0.65 for a blank picture's noise or shading; measured on SVGF-56f, 2026-12-06)
    thr, _ = cv2.threshold(lum, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    x = lum.ravel()[:: max(1, lum.size // 500_000)].astype(np.float64)
    a, b = x[x <= thr], x[x > thr]
    if not a.size or not b.size or x.var() <= 0:
        return None
    if a.size * b.size / x.size ** 2 * (a.mean() - b.mean()) ** 2 / x.var() < MIN_SEPARATION:
        return None
    tissue = tissue_side(lum)
    found, _ = cv2.findContours(tissue, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    big = [c for c in found if cv2.contourArea(c) >= 0.005 * h * w]
    mask = np.zeros((h, w), np.uint8)
    cv2.drawContours(mask, big, -1, 1, cv2.FILLED)            # (holes filled: ventricles count, as inside an outline)
    mask = mask.astype(bool)
    frac = mask.mean()
    return mask if min_frac <= frac <= max_frac else None


def blob_outline(lum, x, y, max_vertices=600):
    """The outline (n, 2, in lum's pixels) of the separate piece of tissue at (x, y) in a greyscale picture (uint8), or None
    where there is no tissue. Tissue: on the other side of an Otsu threshold from the background (the picture's edge says
    which side: a brightfield scan's background is bright). A click just off the tissue (within 4 px) still finds it."""
    h, w = lum.shape[:2]
    xi, yi = int(round(x)), int(round(y))
    if not (0 <= xi < w and 0 <= yi < h):
        return None
    n, lab = cv2.connectedComponents(tissue_side(lum), connectivity=8)
    k = lab[yi, xi]
    if k == 0:                                   # (just off it: the nearest tissue within 4 px)
        y0, y1, x0, x1 = max(yi - 4, 0), min(yi + 5, h), max(xi - 4, 0), min(xi + 5, w)
        ys, xs = np.nonzero(lab[y0:y1, x0:x1])
        if not len(xs):
            return None
        j = int(np.argmin((ys + y0 - yi) ** 2 + (xs + x0 - xi) ** 2))
        k = lab[ys[j] + y0, xs[j] + x0]
    m = (lab == k).astype(np.uint8)
    found, _ = cv2.findContours(m, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
    if not found:
        return None
    c = max(found, key=cv2.contourArea)
    eps = 0.7
    poly = cv2.approxPolyDP(c, eps, True)
    while len(poly) > max_vertices:
        eps *= 1.5
        poly = cv2.approxPolyDP(c, eps, True)
    poly = poly.reshape(-1, 2).astype(float)
    return poly if len(poly) >= 3 else None


REST = "rest"                # (PiecesTool.parts: the outline outside the pieces)


class PiecesTool:
    """The Pieces box and the image's mouse and keys while "Edit pieces" is on. `app` is the jpx_aligner.Aligner."""

    def __init__(self, app):
        self.app = app
        self.var_on = tk.BooleanVar(app.root, False)
        self.var_info = tk.StringVar(app.root, "")
        self.tool = "move"           # move | blob | polygon
        self.part = None             # the part selected with Edit pieces off (index in the pieces, or REST): see parts
        self.covered = None          # (cover's last answer)
        self.sel = None              # the selected piece (index in the current section's pieces)
        self.poly = []               # the outline being drawn: source um of the current section
        self.drag = None
        self.frame = None            # the section the selection and drawing are of
        self.pointer = None          # (x, y) on the image, for the line to the pointer while drawing

    # ---- the box -----------------------------------------------------------------------------------------------------
    def build(self, parent):
        f = ttk.LabelFrame(parent, text="Pieces (broken tissue)", padding=6)
        f.pack(fill=tk.X, pady=(0, 6))
        row = ttk.Frame(f)
        row.pack(fill=tk.X)
        cb = ttk.Checkbutton(row, text="Edit pieces", variable=self.var_on, command=self.toggled)
        cb.pack(side=tk.LEFT)
        Tooltip(cb, "On: the mouse on the picture works on pieces of this section's tissue (parts that broke off and were "
                    "mounted in the wrong place, or debris to hide) instead of the whole section. A drag on a piece moves it, "
                    "Shift- or right-drag turns it, a drag elsewhere pans.", wraplength=320)
        self.b_pick = ttk.Button(row, text="Pick", width=6, command=lambda: self.set_tool("blob"))
        self.b_pick.pack(side=tk.LEFT, padx=(6, 1))
        Tooltip(self.b_pick, "Then click a separate piece of tissue: it becomes a piece (its outline found where the tissue "
                             "stops). For a piece still touching the rest, use Draw.", wraplength=320)
        self.b_draw = ttk.Button(row, text="Draw", width=6, command=lambda: self.set_tool("polygon"))
        self.b_draw.pack(side=tk.LEFT, padx=1)
        Tooltip(self.b_draw, "Then click points around a piece; click the first point again, double-click, or press Enter to "
                             "close it. Backspace takes the last point off, Esc stops.", wraplength=320)
        self.b_split = ttk.Button(f, text="Split outline", command=self.split_outline)
        self.b_split.pack(fill=tk.X, pady=(4, 0))
        self.b_redraw = ttk.Button(f, text="Redraw outline...", command=lambda: step4_redraw.open_redraw_window(self.app))
        self.b_redraw.pack(fill=tk.X, pady=(4, 0))
        Tooltip(self.b_redraw, "Finds this section's outline again from scratch, with a brightness threshold of its own (as step 2 does, "
                               "but for this section only). Its place, the order and the other sections stay as they are.", wraplength=320)
        Tooltip(self.b_split, "Two different things in one outline (debris, a detached hemisphere or cortex): cut it in two at its "
                              "narrowest point.\n\nEdit pieces off: click either part; Remove part (or the Delete key) takes it out "
                              "of the outline, and clicking its red outline lets you edit its points. The parts stay apart (Undo or Unsplit joins them); turn Edit pieces on to move them. The image is not changed (but the export of a .czi or brightfield section is, as always, "
                              "blank outside its outline).\n\nEdit pieces on: drag either part to move its tissue, "
                              "or delete it.\n\nTo choose the place, first select two lines of the outline (Edit pieces off): "
                              "click the outline, click one line, Shift-click the other (or drag a box over the neck). Two parts joined by what looks "
                              "like a single line: it is two, one on the other, and one click selects both.", wraplength=320)
        row2 = ttk.Frame(f)
        row2.pack(fill=tk.X, pady=(4, 0))
        self.b_hide = ttk.Button(row2, text="Delete tissue", width=13, command=self.delete_pressed)
        self.b_hide.pack(side=tk.LEFT, padx=(0, 1))
        Tooltip(self.b_hide, "After Split outline with Edit pieces off: Remove part takes the red part out of the outline; the image is "
                             "not changed.\n\nWith Edit pieces on: take the selected piece's tissue out (debris, a fold): blank in the export, and left out of the "
                             "section's outline. Press again to bring it back (Delete key, or H).", wraplength=320)
        self.b_reset = ttk.Button(row2, text="Reset", width=7, command=self.reset_piece)
        self.b_reset.pack(side=tk.LEFT, padx=1)
        Tooltip(self.b_reset, "Put the selected piece back where the section has it (shown, unmoved), keeping its outline.")
        self.b_remove = ttk.Button(row2, text="Unsplit", width=8, command=self.unsplit_pressed)
        self.b_remove.pack(side=tk.LEFT, padx=1)
        Tooltip(self.b_remove, "No longer a piece: its tissue goes back with the section, as it was. With Edit pieces off: joins the parts "
                                "of a split outline again.", wraplength=320)
        ttk.Label(f, textvariable=self.var_info, foreground="gray30", justify=tk.LEFT,
                  wraplength=round(250 * self.app.root.winfo_fpixels("1i") / 96)).pack(anchor="w", pady=(4, 0))
        self.update_box()

    def toggled(self):
        self.tool, self.poly, self.drag = "move", [], None
        s = self.section()
        if self.var_on.get():                             # (the part selected stays so, as the piece it is, and the other way)
            self.sel = self.part if isinstance(self.part, int) and s is not None and self.part < len(s.pieces) else None
            self.end_part_edit()
        else:
            self.part, self.sel = self.sel, None
        self.app.canvas.focus_set()
        self.app.refresh_canvas_cursor()
        self.update_box()
        self.app.redraw()

    def end_part_edit(self):
        """Edit pieces turned on: points selected of a part are no longer. (Of a whole outline they stay: two lines, for Split outline.)"""
        s = self.section()
        if s is not None and s.pieces:
            self.app.sel_outline, self.app.sel_vertices, self.app.hover = False, set(), None

    def set_tool(self, tool):
        if not self.var_on.get():
            self.var_on.set(True)
            self.end_part_edit()
        s = self.section()
        if s is None:
            return
        if not self.usable(s):
            self.app.var_status.set(self.why_not(s))
            return
        self.tool, self.poly = tool, []
        self.app.var_status.set("Click a separate piece of tissue." if tool == "blob" else
                                "Click points around the piece; click the first point, double-click or Enter to close it.")
        self.app.canvas.focus_set()
        self.app.refresh_canvas_cursor()
        self.update_box()
        self.app.draw_overlay()

    def update_box(self):
        s = self.section()
        self.b_redraw.state(["!disabled"] if s is not None and not step4_redraw.why_not(self.app) else ["disabled"])
        on = self.var_on.get() and s is not None
        ok = on and self.usable(s)
        p = self.piece()
        for b in (self.b_pick, self.b_draw):
            b.state(["!disabled"] if (ok or not on) and self.app.stack is not None else ["disabled"])
        for b in (self.b_hide, self.b_reset, self.b_remove):
            b.state(["!disabled"] if ok and p is not None else ["disabled"])
        self.b_split.state(["!disabled"] if s is not None and len(s.case_points) >= 4 and (ok or not on) else ["disabled"])
        if self.parts() is not None:                                    # (the outline split, Edit pieces off: its red part)
            self.b_hide.state(["!disabled"] if self.parts()["sel"] is not None else ["disabled"])
            self.b_remove.state(["!disabled"])
        self.b_hide.config(text="Remove part" if self.parts() is not None else "Restore tissue" if p is not None and p.hidden else "Delete tissue")
        if s is None:
            info = ""
        elif self.parts() is not None:
            info = (f"Outline in {len(self.parts()['keys'])} parts. " + (
                "Click one to select it." if self.parts()["sel"] is None else "The red one is selected; click another to select it instead."))
        elif not on:
            n = len(s.pieces)
            info = f"This section: {n} piece{'s' if n != 1 else ''}." if n else ""
        elif not self.usable(s):
            info = self.why_not(s)
        else:
            n = len(s.pieces)
            info = (f"{n} piece{'s' if n != 1 else ''} on this section." if n else "No pieces on this section yet.")
            if p is not None:
                info += (f"\nSelected: {'deleted' if p.hidden else 'shown'}, turned {-p.rotation_deg:+.1f}° (clockwise), "
                         f"moved {p.dx_um:+.0f}, {p.dy_um:+.0f} µm.")
        self.var_info.set(info)

    # ---- the state -----------------------------------------------------------------------------------------------------
    def active(self):
        return self.var_on.get() and self.app.stack is not None and bool(self.app.stack.sections)

    def section(self):
        app = self.app
        if not app.stack or not app.stack.sections:
            return None
        s = app.stack.sections[app.cur]
        if s.frame != self.frame:                     # (another section: nothing selected or being drawn there)
            self.frame, self.sel, self.part, self.poly, self.drag = s.frame, None, None, [], None
            if self.tool != "move":
                self.tool = "move"
        return s

    def piece(self):
        s = self.section()
        if s is None or self.sel is None or self.sel >= len(s.pieces):
            return None
        return s.pieces[self.sel]

    def usable(self, s):
        app = self.app
        return (app.editable() is s and s.frame in app.previews and s.frame not in app.frame_previews)

    def why_not(self, s):
        app = self.app
        if app.stack.read_only:
            return "This JPX is open read-only: no pieces."
        if not s.renderable or s.frame in app.frame_previews:
            return "Pieces need the section's own source image (this one shows the JPX's frame)."
        return "Wait for this section's picture to load."

    def base(self, s):
        return self.app.shown(s).effective()

    def to_view(self, P_stack):
        s, ox, oy = self.app.view
        px = self.app.stack.pixel_um
        return np.column_stack([ox + P_stack[:, 0] / px * s, oy - P_stack[:, 1] / px * s])

    def view_to_src(self, sec, x, y):
        s, ox, oy = self.app.view
        px = self.app.stack.pixel_um
        R, t = self.base(sec)
        return np.linalg.solve(R, np.array([(x - ox) / s * px, -(y - oy) / s * px]) - t)

    def src_to_view(self, sec, P):
        R, t = self.base(sec)
        return self.to_view((R @ np.asarray(P, float).reshape(-1, 2).T).T + t)

    def piece_view(self, sec, p):
        return self.to_view(sec.piece_points(p, self.base(sec)))

    def piece_at(self, sec, x, y):
        # (the topmost: drawn last; one whose tissue is deleted only where no other is)
        for i in sorted(range(len(sec.pieces)), key=lambda i: (sec.pieces[i].hidden, -i)):
            V = self.piece_view(sec, sec.pieces[i]).astype(np.float32)
            if len(V) >= 3 and cv2.pointPolygonTest(V.reshape(-1, 1, 2), (float(x), float(y)), False) >= 0:
                return i
        return None

    def rest_at(self, sec, x, y):
        """Whether canvas pixel (x, y) is in what the pieces leave of the outline, when it is one part of several (Edit pieces on)."""
        if not any(not p.hidden for p in sec.pieces) or not self.usable(sec):
            return False
        c = self.cover(sec)
        if len(c["rest"]) < 3 or not any(i and not p.hidden for p, i in zip(sec.pieces, c["inside"])):
            return False
        V = self.src_to_view(sec, c["rest"]).astype(np.float32)
        return cv2.pointPolygonTest(V.reshape(-1, 1, 2), (float(x), float(y)), False) >= 0

    def rest_clicked(self, x, y):
        """A click (no drag: that pans) on what the pieces leave of the outline: it is a piece too from now on, selected, so that it
        can be moved like the others (user, 2026-12-30: one part of a split wouldn't move). Nothing is moved: no Undo step."""
        sec = self.section()
        if sec is None or not self.rest_at(sec, x, y):
            return
        gone = [p.points for p, i in zip(sec.pieces, self.cover(sec)["inside"]) if i]
        rest = ns.outline_minus(sec.case_points, gone, holes=True)       # (not the tissue of a piece in the middle of it)
        if len(rest) < 3:
            return
        sec.pieces = sec.pieces + [ns.Piece(rest, changed_at=time.time())]
        self.sel, self.over = len(sec.pieces) - 1, True
        self.update_box()
        self.app.refresh_canvas_cursor()
        self.app.draw_overlay()
        self.app.var_status.set("Selected the rest of the outline: drag it to move it, Shift-drag to turn it.")

    def pivot_view(self, sec, p):
        R, t = self.base(sec)
        c = R @ p.pivot_src + t + [p.dx_um, p.dy_um]
        return self.to_view(c[None])[0]

    def push_undo(self, sec):
        app = self.app
        app.undo.append(("pieces", sec.frame, [p.copy() for p in sec.pieces], sec.case_points.copy()))
        if len(app.undo) > 500:
            app.undo.pop(0)

    def undo_step(self, step):
        """Undo (or Redo) of a pieces change: the section's pieces, and its outline, as they were, and that section shown."""
        frame, pieces = step[1:3]
        app = self.app
        sec = app.by_frame(frame)
        if sec is None:
            return
        sec.pieces = pieces
        if len(step) > 3:
            sec.case_points = step[3]
        app.sel_outline, app.sel_vertices, app.odrag, app.hover = False, set(), None, None
        if sec.index != app.cur:
            app.select(sec.index)
        self.sel = None if self.sel is None or self.sel >= len(pieces) else self.sel
        self.changed(sec)

    def changed(self, sec, touched=None):
        now = time.time()
        if touched is not None:
            touched.changed_at = now
        sec.pieces_changed_at = now                  # (Step 6: its work on this section made before this is out of date)
        self.app.refresh_list_item(sec.index)
        self.update_box()
        self.app.redraw()

    # ---- drawing on the picture --------------------------------------------------------------------------------------
    def draw_into(self, sec, layer, out, shrink=None):
        """The section's pieces on its warped display layer `out` (the view), from `layer` (its preview, coloured; shrunk: then
        `shrink` is the 3x3 map from the preview's pixels to the layer's, Aligner.shrink_map)."""
        app = self.app
        if not sec.pieces or sec.frame in app.frame_previews or app.view is None:
            return out
        if app.redrawing(sec):                           # (the tissue where it was: what the new outline is found on)
            return out
        pv = app.previews.get(sec.frame)
        if pv is None:
            return out
        _img, kx, ky = pv
        P = np.array([[1 / kx, 0, 0.5 / kx - 0.5], [0, 1 / ky, 0.5 / ky - 0.5], [0, 0, 1]])   # source px -> preview px
        if shrink is not None:
            P = shrink @ P                                                         # (-> the shrunk preview's px)
        return ns.place_pieces(out, layer, sec, app.stack.pixel_um, offset=ns.section_source_offset(sec, app.stack),
                               base=self.base(sec), view=app.view, src_to_image=P)

    def draw_overlay(self, sec):
        """The pieces' outlines (Edit pieces on), the selected one's pivot, and the outline being drawn."""
        if not self.active() or self.app.view is None:
            return
        self.section()
        c = self.app.canvas
        for i, p in enumerate(sec.pieces):
            V = self.piece_view(sec, p)
            if len(V) < 2:
                continue
            coords = np.vstack([V, V[:1]]).ravel().tolist()
            selected = i == self.sel
            c.create_line(*coords, fill=HIDDEN_COLOR if p.hidden else SELECTED_COLOR if selected else PIECE_COLOR,
                          width=3 if selected else 2, dash=(6, 4) if p.hidden else None, tags="overlay")
            if selected:
                x, y = self.pivot_view(sec, p)
                c.create_line(x - 7, y, x + 7, y, fill=SELECTED_COLOR, tags="overlay")
                c.create_line(x, y - 7, x, y + 7, fill=SELECTED_COLOR, tags="overlay")
        if self.poly:
            V = self.src_to_view(sec, self.poly)
            pts = V.ravel().tolist()
            if self.pointer is not None:
                pts += list(self.pointer)
            if len(pts) >= 4:
                c.create_line(*pts, fill=DRAW_COLOR, width=2, tags="overlay")
            x, y = V[0]
            c.create_oval(x - 5, y - 5, x + 5, y + 5, outline=DRAW_COLOR, width=2, tags="overlay")

    def cursor(self):
        if self.tool == "blob":
            return "crosshair"
        if self.tool == "polygon":
            return "pencil"
        if self.app.mod_shift and self.piece() is not None:
            return "exchange"
        return "hand2" if getattr(self, "over", False) else "hand1"

    def hint(self):
        if self.tool == "blob":
            return "Click a separate piece of tissue to make it a piece (Esc: stop)"
        if self.tool == "polygon":
            return ("Click points around the piece; click the first point, double-click or Enter to close it"
                    if len(self.poly) < 3 else "Click the first point, double-click or Enter to close it; Backspace: last point off")
        if getattr(self, "over", False):
            return "Drag to move this piece; Shift- or right-drag to turn it"
        s = self.section()
        if s is not None and self.pointer is not None and self.rest_at(s, *self.pointer):
            return "Click this part to select it, then drag to move it, Shift-drag to turn it; drag now to pan"
        return "Pieces: drag a piece to move it, Shift-drag to turn it; drag elsewhere to pan (Pick or Draw to make one)"

    # ---- the mouse ---------------------------------------------------------------------------------------------------
    def on_hover(self, event):
        sec = self.section()
        if sec is None or self.app.view is None:
            return
        self.pointer = (event.x, event.y)
        over = self.tool == "move" and self.piece_at(sec, event.x, event.y) is not None
        changed = over != getattr(self, "over", False)
        self.over = over
        if self.tool == "polygon" and self.poly:
            self.app.draw_overlay()
        elif changed:
            self.app.refresh_canvas_cursor()

    def on_press(self, event, right=False):
        app = self.app
        app.canvas.focus_set()
        sec = self.section()
        if sec is None or app.view is None:
            return "break"
        if event.state & 0x4 and not right:                       # (Ctrl: pan, as always)
            return app.press(event, "pan")
        if not self.usable(sec):
            app.var_status.set(self.why_not(sec))
            return app.press(event, "pan")
        if self.tool == "polygon" and not right:
            if len(self.poly) >= 3:
                x0, y0 = self.src_to_view(sec, self.poly[:1])[0]
                if math.hypot(event.x - x0, event.y - y0) <= CLOSE_PX:
                    self.finish_polygon(sec)
                    return "break"
            self.poly.append(self.view_to_src(sec, event.x, event.y))
            app.draw_overlay()
            return "break"
        if self.tool == "blob" and not right:
            self.pick_blob(sec, event.x, event.y)
            return "break"
        hit = self.piece_at(sec, event.x, event.y)
        rotate = right or bool(event.state & 0x1)
        i = hit if hit is not None else (self.sel if rotate else None)
        if i is None:                                            # (off the pieces: nothing selected, the view pans)
            if self.sel is not None:
                self.sel = None
                self.update_box()
                app.draw_overlay()
            app.press(event, "pan")
            if self.rest_at(sec, event.x, event.y):
                app.drag["part"] = (event.x, event.y)           # (a click, not a drag: rest_clicked)
            return "break"
        self.sel = i
        p = sec.pieces[i]
        self.drag = {"kind": "rotate" if rotate else "move", "x": event.x, "y": event.y, "i": i, "moved": False,
                     "p0": p.copy(), "before": [q.copy() for q in sec.pieces]}
        if rotate:
            cx, cy = self.pivot_view(sec, p)
            self.drag.update(pivot=(cx, cy), a0=math.atan2(-(event.y - cy), event.x - cx))
        self.update_box()
        app.draw_overlay()
        return "break"

    def on_motion(self, event):
        d = self.drag
        sec = self.section()
        if d is None or sec is None:
            return False
        if not d["moved"] and math.hypot(event.x - d["x"], event.y - d["y"]) < 3:
            return True
        if not d["moved"]:
            d["moved"] = True
            self.app.undo.append(("pieces", sec.frame, d["before"]))
        p, p0 = sec.pieces[d["i"]], d["p0"]
        if d["kind"] == "move":
            k = self.app.stack.pixel_um / self.app.view[0]
            p.dx_um, p.dy_um = p0.dx_um + (event.x - d["x"]) * k, p0.dy_um - (event.y - d["y"]) * k
        else:
            cx, cy = d["pivot"]
            a = math.atan2(-(event.y - cy), event.x - cx)
            p.rotation_deg = p0.rotation_deg + math.degrees(a - d["a0"])
        p.changed_at = time.time()
        self.update_box()
        self.app.request_redraw()
        return True

    def on_release(self, event):
        d, self.drag = self.drag, None
        if d is None:
            return False
        sec = self.section()
        if d["moved"] and sec is not None:
            self.changed(sec)
        return True

    def on_double(self, event):
        sec = self.section()
        if self.tool == "polygon" and sec is not None:
            if len(self.poly) >= 3:
                self.finish_polygon(sec)
            return "break"
        return self.on_press(event)

    # ---- the keys ----------------------------------------------------------------------------------------------------
    def on_key(self, event):
        """A key while Edit pieces is on: "break" if it was a pieces key (the section's own keys don't move it meanwhile)."""
        k = event.keysym
        sec = self.section()
        if sec is None:
            return None
        if k == "Escape":
            if self.poly or self.tool != "move":
                self.tool, self.poly = "move", []
                self.app.var_status.set("")
            else:
                self.sel = None
            self.update_box()
            self.app.refresh_canvas_cursor()
            self.app.draw_overlay()
            return "break"
        if self.tool == "polygon":
            if k == "Return" and len(self.poly) >= 3:
                self.finish_polygon(sec)
                return "break"
            if k == "BackSpace" and self.poly:
                self.poly.pop()
                self.app.draw_overlay()
                return "break"
        if event.widget is not self.app.canvas:
            return None
        p = self.piece()
        shift = bool(event.state & 0x1)
        if k in ("Left", "Right", "Up", "Down", "bracketleft", "braceleft", "bracketright", "braceright", "f", "F"):
            if p is None or not self.usable(sec):
                return "break"                                   # (not the section: Edit pieces is on)
            self.push_undo(sec)
            step = NUDGE_BIG_UM if shift else NUDGE_UM
            if k == "Left":
                p.dx_um -= step
            elif k == "Right":
                p.dx_um += step
            elif k == "Up":
                p.dy_um += step
            elif k == "Down":
                p.dy_um -= step
            elif k in ("bracketleft", "braceleft"):
                p.rotation_deg += ROT_BIG_STEP if shift else ROT_STEP
            elif k in ("bracketright", "braceright"):
                p.rotation_deg -= ROT_BIG_STEP if shift else ROT_STEP
            else:
                self.app.undo.pop()                              # (no flipping a piece)
                return "break"
            self.changed(sec, p)
            return "break"
        if k in ("h", "H") and p is not None:
            self.toggle_hidden()
            return "break"
        if k == "Delete" and p is not None:
            if not p.hidden:
                self.toggle_hidden()
            return "break"
        return None

    # ---- making and changing pieces ------------------------------------------------------------------------------------
    # ---- the parts of a split outline, with Edit pieces off --------------------------------------------------------------
    # A split is lasting: its parts are pieces (saved with the project, one Undo step), unmoved until they are moved, which changes
    # nothing in the picture. Edit pieces only says what the mouse does: on, it moves and turns them; off, it moves the section, and
    # each part is drawn where it is, selected with a click, its points edited (Aligner.edited_points), split again, or taken out of
    # the outline. (It was a view only at first, dropped by one thing or another: the parts "rejoined"; user, 2026-12-30.)
    # case_points stays the section's one outline: its parts, joined (outline_split.join).
    def cover(self, sec):
        """{"inside": for each piece, whether it is part of the outline; "rest": the outline without those, (0, 2) if they are all of it}."""
        key = (sec.case_points.tobytes(), tuple(p.points.tobytes() for p in sec.pieces))
        if self.covered is None or self.covered[0] is not sec or self.covered[1] != key:
            size = lambda q: abs(outline_split.area(q)) if len(q) >= 3 else 0.0
            inside = [size(ns.outline_overlap(sec.case_points, p.points)) > 0.5 * size(p.points) for p in sec.pieces]
            gone = [p.points for p, i in zip(sec.pieces, inside) if i]
            rest = ns.outline_minus(sec.case_points, gone) if gone and len(sec.case_points) >= 3 else sec.case_points
            if size(rest) < 0.003 * size(sec.case_points):
                rest = np.zeros((0, 2))
            self.covered = (sec, key, {"inside": inside, "rest": rest})
        return self.covered[2]

    def parts(self):
        """{"sec", "keys": the parts (each the index of its piece, or REST for the outline outside the pieces), "sel": the one selected or
        None} for the section shown, if its outline is in parts and Edit pieces is off; else None."""
        if self.var_on.get():
            return None
        sec = self.section()
        if sec is None or not sec.pieces:
            return None
        c = self.cover(sec)
        keys = [i for i, p in enumerate(sec.pieces) if not p.hidden and len(p.points) >= 3 and (c["inside"][i] or p.placed)]
        if not keys:
            return None
        if len(c["rest"]):
            keys.insert(0, REST)
        if self.part not in keys:
            self.part = None
        return {"sec": sec, "keys": keys, "sel": self.part}

    def part_points(self, sec, key):
        return self.cover(sec)["rest"] if key == REST else sec.pieces[key].points

    def part_base(self, sec, key):
        """(R, t) of a part, source um -> stack um: where the section, and its own move, put it."""
        return self.base(sec) if key is None or key == REST else sec.piece_effective(sec.pieces[key], self.base(sec))

    def part_view(self, sec, key):
        R, t = self.part_base(sec, key)
        return self.to_view((R @ np.asarray(self.part_points(sec, key), float).reshape(-1, 2).T).T + t)

    def edit_base(self, sec):
        """part_base of the part selected (of the section itself, if its outline is not in parts)."""
        d = self.parts()
        return self.part_base(sec, d["sel"] if d is not None and d["sec"] is sec else None)

    def selected_part(self, sec):
        """The points of the part selected, if this section's outline is in parts (none, (0, 2), if no part is), else None."""
        d = self.parts()
        if d is None or d["sec"] is not sec:
            return None
        return np.zeros((0, 2)) if d["sel"] is None else self.part_points(sec, d["sel"])

    def joined(self, sec, c):
        """The section's one outline of its parts."""
        polys = [p.points for p, i in zip(sec.pieces, c["inside"]) if i and len(p.points) >= 3]
        polys += [c["rest"]] if len(c["rest"]) >= 3 else []
        return outline_split.join(polys) if polys else np.zeros((0, 2))

    def set_selected_part(self, sec, pts):
        """The part selected edited: its points now `pts`, and the section's outline all the parts, joined."""
        k, c = self.parts()["sel"], dict(self.cover(sec))
        if k == REST:
            c["rest"] = np.asarray(pts, float)
        else:
            p = sec.pieces[k]
            p.points, p.changed_at = np.asarray(pts, float), time.time()
        if k == REST or c["inside"][k]:
            sec.case_points = self.joined(sec, c)
        sec.pieces_changed_at = time.time()
        # (kept, not found again: a drag comes here with every motion)
        self.covered = (sec, (sec.case_points.tobytes(), tuple(p.points.tobytes() for p in sec.pieces)), c)
        if k != REST and sec.pieces[k].placed:
            self.app.request_redraw()                    # (its tissue is drawn by its outline)

    def part_clicked(self, x, y):
        """A click on the picture while the outline is in parts: the part there selected; off them all, none."""
        if self.active():
            self.rest_clicked(x, y)
            return
        d, app = self.parts(), self.app
        if d is None:
            return
        off = [cv2.pointPolygonTest(self.part_view(d["sec"], k).astype(np.float32).reshape(-1, 1, 2), (float(x), float(y)), True)
               for k in d["keys"]]
        n = int(np.argmax(off))
        self.part = d["keys"][n] if off[n] >= -app.HIT_PX else None
        app.sel_outline, app.sel_vertices, app.hover = False, set(), None
        self.update_box()
        app.draw_overlay()

    def in_parts(self, x, y):
        """Whether canvas pixel (x, y) is in a part, where it is now (None: the outline is not in parts)."""
        d = self.parts()
        return None if d is None else any(
            cv2.pointPolygonTest(self.part_view(d["sec"], k).astype(np.float32).reshape(-1, 1, 2), (float(x), float(y)), False) >= 0
            for k in d["keys"])

    def deselect_part(self):
        self.part = None
        self.update_box()
        self.app.draw_overlay()

    def parts_changed(self, sec, text):
        app = self.app
        app.sel_outline, app.sel_vertices, app.odrag, app.hover = False, set(), None, None
        app.canvas.focus_set()
        self.changed(sec)
        app.var_status.set(text)

    def remove_part(self):
        """The selected part taken out of the outline (one Undo step); the picture stays as it is."""
        d, app = self.parts(), self.app
        if d is None:
            return
        k, sec = d["sel"], d["sec"]
        if k is None:
            app.var_status.set("Click the part to remove first.")
            return
        if len(d["keys"]) < 2:
            app.var_status.set("Not removed: it is the only part of the outline.")
            return
        if k != REST and sec.pieces[k].placed:
            app.var_status.set("Not removed: this part was moved. To delete it with its tissue, turn on Edit pieces, then Delete tissue; "
                               "to put it back where it was, Reset there.")
            return
        c = self.cover(sec)
        c = {"inside": list(c["inside"]), "rest": c["rest"]}
        self.push_undo(sec)
        if k == REST:
            c["rest"] = np.zeros((0, 2))
        else:
            del sec.pieces[k], c["inside"][k]
        sec.case_points = self.joined(sec, c)
        inside = [i for i, on in enumerate(c["inside"]) if on]
        if len(inside) == 1 and not len(c["rest"]) and not sec.pieces[inside[0]].placed:
            del sec.pieces[inside[0]]                    # (one part left, not moved: it is the outline)
        self.part = None
        self.parts_changed(sec, "Removed that part from the outline. The image is not changed. Undo brings it back.")

    def join_parts(self):
        """Unsplit with Edit pieces off: the parts that were not moved are one again."""
        d, app = self.parts(), self.app
        if d is None:
            return
        sec = d["sec"]
        c = self.cover(sec)
        keep = [p for p, i in zip(sec.pieces, c["inside"]) if p.placed or not i]
        if len(keep) == len(sec.pieces):
            app.var_status.set("Not joined: the parts were moved. Turn on Edit pieces, click a part, and Reset puts it back first.")
            return
        self.push_undo(sec)
        sec.pieces, self.part = keep, None
        self.parts_changed(sec, "Joined the parts again" + (" (but not those that were moved)." if any(p.placed for p in keep) else "."))

    def delete_pressed(self):
        if self.parts() is not None:
            self.remove_part()
        else:
            self.toggle_hidden()

    def unsplit_pressed(self):
        if self.parts() is not None:
            self.join_parts()
        else:
            self.remove_piece()

    def draw_parts(self, sec, color):
        """The outline drawn as its parts, each where it is, the selected one red (instead of the whole one: Aligner.draw_outline); while
        its points are edited it has the outline's own color (what is selected of it is red), and the others are dashed."""
        d, editing = self.parts(), self.app.sel_outline
        for k in sorted(d["keys"], key=lambda k: k == d["sel"]):               # (the selected one on top, along the cut)
            V, on = self.part_view(sec, k), k == d["sel"]
            if len(V) >= 2:
                self.app.canvas.create_line(*np.vstack([V, V[:1]]).ravel().tolist(), tags="overlay",
                                            fill="red" if on and not editing else color, width=3 if on and not editing else 2,
                                            dash=(5, 3) if editing and not on else None)

    def split_outline(self):
        """The Split outline button. What is selected is split: a part, or (Edit pieces on) a piece; with neither, the outline (what of it
        is not a piece). It is cut in two, through the two lines of it selected or else at its narrowest point, the smaller part selected.
        Both are pieces then, with Edit pieces on or off (on, only the smaller one was: the other couldn't be moved; user, 2026-12-30)."""
        app, sec = self.app, self.section()
        if sec is None or len(sec.case_points) < 4:
            return
        on, d, lines = self.var_on.get(), self.parts(), app.cut_lines()
        if app.stack.read_only or on and not self.usable(sec):
            app.var_status.set(self.why_not(sec))
            return
        key = REST
        if d is not None:
            key = d["sel"] if d["sel"] is not None else d["keys"][0] if len(d["keys"]) == 1 else None
            if key is None:
                app.var_status.set("Click the part to split first.")
                return
        elif on and lines is None and self.piece() is not None:
            key = self.sel
        c = self.cover(sec)
        had = [p.points for p, i in zip(sec.pieces, c["inside"]) if i]
        whole = lines is not None and d is None           # (the lines are of the whole outline)
        P = sec.case_points if whole else self.part_points(sec, key)
        if len(P) < 4:
            app.var_status.set("Not split: all of the outline is pieces already. Click the piece to split first.")
            return
        two = outline_split.through(P, *lines) if lines is not None else outline_split.narrowest(P)
        if two is None:
            app.var_status.set(
                "Not split: a straight cut between those two lines would leave the outline. Select two lines that face each other."
                if lines is not None else
                "Not split: the selected piece has no narrow point. To split the rest of the outline, click off the pieces first."
                if on and key != REST else
                "Not split: the selected part has no narrow point. Click another part to split that one, or select two lines of this one "
                "to cut through." if d is not None else
                "Not split: the outline has no narrow point. To choose where: click the outline, click one line of it, Shift-click "
                "another, then Split outline.")
            return
        size = lambda q: abs(outline_split.area(q)) if len(q) >= 3 else 0.0
        if whole and had:
            two = [ns.outline_minus(q, had) for q in two]
        two = sorted((ns.simple_polygon(q) for q in two), key=size, reverse=True)
        if size(two[1]) < 1e-4 * size(sec.case_points):
            app.var_status.set("Not split: that part is a piece already.")
            return
        now = time.time()
        self.push_undo(sec)
        if key != REST:
            p, i = sec.pieces[key], key
            R, _t = self.base(sec)
            sec.pieces[i:i + 1] = [self.part_of(p, q, R) for q in two]
            chosen = i + 1
        else:
            sec.pieces = sec.pieces + [ns.Piece(q, changed_at=now) for q in two]
            chosen = len(sec.pieces) - 1
        self.sel, self.part = (chosen, None) if on else (None, chosen)
        self.tool, self.poly = "move", []
        self.parts_changed(sec, ("Split through the two lines" if lines is not None else "Split at the narrowest point") + (
            ": drag either part to move it, Shift-drag to turn it. Delete tissue takes out the selected one (the smaller)." if on else
            ": the smaller part is selected (red). Click its outline to edit its points; Delete takes it out of the outline; turn on "
            "Edit pieces to move it. Click another part to select that one."))

    def part_of(self, p, points, R):
        """A piece with these points of piece p, where p has them, turning about its own centre from now on. R: the section's."""
        n = ns.Piece(points, p.rotation_deg, p.dx_um, p.dy_um, p.hidden, changed_at=time.time())
        dx, dy = (np.eye(2) - ns.rot(p.rotation_deg)) @ R @ (p.pivot_src - n.pivot_src)
        n.dx_um, n.dy_um = n.dx_um + float(dx), n.dy_um + float(dy)
        return n

    def add_piece(self, sec, points_src):
        """A new piece of these points (source um, as the section's placement has them). Drawn on a piece that was moved: of that one's
        tissue. What it covers of other pieces is no longer theirs (it would be drawn twice once they are moved)."""
        P = ns.simple_polygon(np.asarray(points_src, float).reshape(-1, 2))
        if len(P) < 3:
            return
        size = lambda q: abs(outline_split.area(q)) if len(q) >= 3 else 0.0
        base = self.base(sec)
        on_canvas = (base[0] @ P.T).T + base[1]
        host = next((q for q in reversed(sec.pieces) if q.placed and not q.hidden and len(q.points) >= 3
                     and size(ns.outline_overlap(on_canvas, sec.piece_points(q, base))) > 0.5 * size(on_canvas)), None)
        self.push_undo(sec)
        if host is not None:
            R, t = sec.piece_effective(host, base)
            P = np.linalg.solve(R, (on_canvas - t).T).T
        p = ns.Piece(P, changed_at=time.time()) if host is None else self.part_of(host, P, base[0])
        kept = []
        for q in sec.pieces:
            if not q.hidden and len(q.points) >= 3 and (q is host or not q.placed):
                left = ns.outline_minus(q.points, [P], holes=True)
                if size(left) < 0.003 * size(q.points):
                    continue
                q.points = left                          # (its pivot stays: so does its place)
            kept.append(q)
        sec.pieces = kept + [p]
        self.sel, self.tool, self.poly = len(sec.pieces) - 1, "move", []
        self.app.var_status.set("Piece made: drag it to move it, Shift-drag to turn it (or Delete tissue, Reset, Unsplit in the Pieces box).")
        self.app.refresh_canvas_cursor()
        self.changed(sec)

    def finish_polygon(self, sec):
        pts, self.poly = self.poly, []
        if len(pts) >= 3:
            self.add_piece(sec, np.array(pts))
        else:
            self.tool = "move"
            self.app.draw_overlay()

    def pick_blob(self, sec, x, y):
        app = self.app
        if self.piece_at(sec, x, y) is not None:                 # (one there already: select it)
            self.sel, self.tool = self.piece_at(sec, x, y), "move"
            self.update_box()
            app.refresh_canvas_cursor()
            app.draw_overlay()
            return
        lum = app.display_layer(sec, "lum")
        T = app.preview_to_view(sec)
        if lum is None or T is None:
            return
        q = T @ np.array([x, y, 1.0])                            # (view px -> preview px)
        poly = blob_outline(lum, q[0], q[1])
        if poly is None:
            app.var_status.set("No tissue there: click on the piece itself (or use Draw).")
            return
        _img, kx, ky = app.previews[sec.frame]
        off = ns.section_source_offset(sec, app.stack)
        col = (poly[:, 0] + 0.5) * kx - 0.5 - off[0]             # (preview px -> source px)
        row = (poly[:, 1] + 0.5) * ky - 0.5 - off[1]
        px = app.stack.pixel_um
        P = np.column_stack([col * px, -row * px])
        if len(sec.case_points) >= 3:                            # (most of the section's own tissue: not a piece)
            area = lambda Q: abs(float((Q[:, 0] * np.roll(Q[:, 1], -1) - np.roll(Q[:, 0], -1) * Q[:, 1]).sum())) / 2
            if area(P) > 0.6 * area(sec.case_points):
                app.var_status.set("That is most of the section, not a piece apart: use Draw to outline a piece that "
                                   "still touches the rest.")
                return
        self.add_piece(sec, P)

    def toggle_hidden(self):
        sec, p = self.section(), self.piece()
        if p is None or not self.usable(sec):
            return
        self.push_undo(sec)
        p.hidden = not p.hidden
        self.changed(sec, p)

    def reset_piece(self):
        sec, p = self.section(), self.piece()
        if p is None or not self.usable(sec) or not p.placed:
            return
        self.push_undo(sec)
        p.rotation_deg = p.dx_um = p.dy_um = 0.0
        p.hidden = False
        self.changed(sec, p)

    def remove_piece(self):
        sec, p = self.section(), self.piece()
        if p is None or not self.usable(sec):
            return
        c = self.cover(sec)
        self.push_undo(sec)
        del sec.pieces[self.sel]
        left = [q for q, i in zip(sec.pieces, (i for n, i in enumerate(c["inside"]) if n != self.sel)) if i]
        if c["inside"][self.sel] and not len(c["rest"]) and len(left) == 1 and not left[0].placed:
            sec.pieces = [q for q in sec.pieces if q is not left[0]]      # (a split in two undone: one outline again)
        self.sel = None
        self.changed(sec)

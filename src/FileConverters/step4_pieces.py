"""
step4_pieces.py

Step 4 (jpx_aligner): pieces of a section's tissue moved or hidden on their own, for tissue that broke and was mounted with a
part in the wrong place (a cortex flap, the cerebellum), or debris and folds to hide. A piece (neuroinfo_stack.Piece) is an
outline on the section's source image with its own move and turn, after the section's; Step 4's view and the export draw it
from the source (ns.place_pieces), so nothing is resampled twice.

The Pieces box (right of the picture): "Edit pieces" on, the image's mouse works on pieces instead of the section:
  Split outline     two things in one outline: cut in two, the smaller part a piece. At the outline's narrowest point, or, with two
                    lines of the outline selected, through those (Edit pieces off: click the outline, click a line, Shift-click the
                    other; or drag a box over the neck) (outline_split.py). With Edit pieces off it makes no piece and the picture is
                    left alone: click one of the parts, and Remove part (or Delete) takes it out of the outline (user, 2026-12-30).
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


class PiecesTool:
    """The Pieces box and the image's mouse and keys while "Edit pieces" is on. `app` is the jpx_aligner.Aligner."""

    def __init__(self, app):
        self.app = app
        self.var_on = tk.BooleanVar(app.root, False)
        self.var_info = tk.StringVar(app.root, "")
        self.tool = "move"           # move | blob | polygon
        self.split = None            # the outline split with Edit pieces off: see parts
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
        Tooltip(self.b_split, "Two different things in one outline (debris, a detached hemisphere or cortex): cut it in two at its "
                              "narrowest point.\n\nEdit pieces off: click either part; Remove part (or the Delete key) takes it out "
                              "of the outline, and clicking its red outline lets you edit its points. Turn Edit pieces on to move them. The image is not changed (but the export of a .czi or brightfield section is, as always, "
                              "blank outside its outline).\n\nEdit pieces on: the smaller part becomes a piece, whose tissue "
                              "you can move or delete.\n\nTo choose the place, first select two lines of the outline (Edit pieces off): "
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
        Tooltip(self.b_remove, "No longer a piece: its tissue goes back with the section, as it was.")
        ttk.Label(f, textvariable=self.var_info, foreground="gray30", justify=tk.LEFT,
                  wraplength=round(250 * self.app.root.winfo_fpixels("1i") / 96)).pack(anchor="w", pady=(4, 0))
        self.update_box()

    def toggled(self):
        self.tool, self.poly, self.drag = "move", [], None
        if not self.var_on.get():
            self.sel = None
        elif not self.parts_to_pieces():
            return
        self.app.canvas.focus_set()
        self.app.refresh_canvas_cursor()
        self.update_box()
        self.app.redraw()

    def set_tool(self, tool):
        if not self.var_on.get():
            self.var_on.set(True)
            if not self.parts_to_pieces():
                return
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
            info = (f"Outline split in {len(self.parts()['polys'])}. " + (
                "Click a part to select it." if self.parts()["sel"] is None else "The red part is selected; click another to select it instead."))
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
            self.frame, self.sel, self.poly, self.drag = s.frame, None, [], None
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
        for i in range(len(sec.pieces) - 1, -1, -1):       # (the topmost: drawn last)
            V = self.piece_view(sec, sec.pieces[i]).astype(np.float32)
            if len(V) >= 3 and cv2.pointPolygonTest(V.reshape(-1, 1, 2), (float(x), float(y)), False) >= 0:
                return i
        return None

    def pivot_view(self, sec, p):
        R, t = self.base(sec)
        c = R @ p.pivot_src + t + [p.dx_um, p.dy_um]
        return self.to_view(c[None])[0]

    def push_undo(self, sec):
        app = self.app
        app.undo.append(("pieces", sec.frame, [p.copy() for p in sec.pieces]))
        if len(app.undo) > 500:
            app.undo.pop(0)

    def undo_step(self, step):
        """Undo of a pieces change: the section's pieces as they were, and that section shown."""
        _tag, frame, pieces = step
        app = self.app
        sec = app.by_frame(frame)
        if sec is None:
            return
        sec.pieces = pieces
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
            return app.press(event, "pan")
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
    # ---- the outline split with Edit pieces off: parts to choose from, to take out of it or split again -------------------------
    # Nothing is changed (or saved) until a part is removed or its points edited (the aligner's own outline editing, on the part
    # selected: Aligner.edited_points). The split is only shown, and is over when another section is shown (Edit pieces turned
    # on makes the parts pieces: parts_to_pieces): the section has one outline all along, the parts joined (outline_split.join).
    def parts(self):
        """The outline's parts while it is split so: {"sec", "points" (the outline cut), "polys", "sel" (or None), "back" (what was
        shown before this split, for Undo), "at" (the last Undo step then), "away" (what pieces moved or hidden cover of the outline: not in
        the parts, but in it), "pieces" (their key)}, else None."""
        d, app = self.split, self.app
        if d is not None and (self.var_on.get() or not app.stack or not app.stack.sections
                              or app.stack.sections[app.cur] is not d["sec"] or d["sec"].case_points is not d["points"]
                              or ns.pieces_key(d["sec"].pieces) != d["pieces"]):
            d = self.split = None
        return d

    def selected_part(self, sec):
        """The points of the part selected, while this section's outline is split (none, (0, 2), if no part is), else None."""
        d = self.parts()
        if d is None or d["sec"] is not sec:
            return None
        return np.zeros((0, 2)) if d["sel"] is None else d["polys"][d["sel"]]

    def set_selected_part(self, sec, pts):
        """The part selected edited: its points now `pts`, and the section's outline all the parts, joined."""
        d = self.parts()
        polys = list(d["polys"])
        polys[d["sel"]] = np.asarray(pts, float)
        sec.case_points = outline_split.join([q for q in polys if len(q) >= 3] + d["away"])
        self.split = dict(d, polys=polys, points=sec.case_points)      # (not changed in place: the Undo step has the one before)

    def show_split(self, split, points):
        """Undo of an outline edit: the split that was shown when it was made (None: none), of the outline put back."""
        self.split = None if split is None else dict(split, points=points)
        self.update_box()

    def end_split(self, text="Split ended: the section has one outline."):
        self.split = None
        self.app.sel_outline, self.app.sel_vertices, self.app.hover = False, set(), None
        self.app.var_status.set(text)
        self.update_box()
        self.app.draw_overlay()

    def undo_split(self):
        """Undo while the outline is split: the last split taken back. False if something was done since (a part removed or edited, the
        section moved): that is what Undo undoes then."""
        d, app = self.parts(), self.app
        if d is None or (app.undo[-1] if app.undo else None) is not d["at"]:
            return False
        if d["back"] is None:
            self.end_split()
            return True
        self.split = dict(d["back"], points=d["points"])
        app.sel_outline, app.sel_vertices, app.hover = False, set(), None
        self.update_box()
        app.draw_overlay()
        app.var_status.set("Undid the last split.")
        return True

    def part_clicked(self, x, y, end=True):
        """A click on the picture while the outline is split: the part there selected; off them all, the split is over (unless `end` is
        off: a click that only ends the editing of a part)."""
        d = self.parts()
        if d is None:
            return
        off = [cv2.pointPolygonTest(self.src_to_view(d["sec"], q).astype(np.float32).reshape(-1, 1, 2), (float(x), float(y)), True)
               for q in d["polys"]]
        k = int(np.argmax(off))
        if off[k] < -self.app.HIT_PX:
            if end:
                self.end_split()
            return
        d["sel"] = k
        self.update_box()
        self.app.draw_overlay()

    def remove_part(self):
        """The selected part taken out of the outline (one Undo step); the picture, and any pieces, stay as they are."""
        d, app = self.parts(), self.app
        if d is None:
            return
        if d["sel"] is None:
            app.var_status.set("Click the part to remove first.")
            return
        sec, others = d["sec"], [q for k, q in enumerate(d["polys"]) if k != d["sel"]]
        # (the parts are of what is left of the outline without its pieces moved or hidden: theirs stay in it, for when they are put back)
        away = d["away"]
        gone, size = d["polys"][d["sel"]], lambda q: abs(outline_split.area(q))
        kept = ns.outline_minus(d["points"], [gone]) if away else None
        if kept is None or abs(size(kept) + size(gone) - size(d["points"])) > 0.01 * size(d["points"]):    # (left in parts by it: joined)
            kept = outline_split.join(others + away)
        app.push_outline_undo(sec)
        sec.case_points = np.array(kept, float)
        self.split = None if len(others) < 2 else dict(d, points=sec.case_points, polys=others, sel=None)
        app.sel_outline, app.sel_vertices, app.odrag, app.hover = False, set(), None, None
        app.refresh_list_item(sec.index)
        self.update_box()
        app.draw_overlay()
        app.var_status.set("Removed that part from the outline. The image is not changed. Undo brings it back."
                           + (" Click another part to edit, remove or split it; Esc when done." if self.split else ""))

    def parts_to_pieces(self):
        """Edit pieces turned on: the parts of an outline that is split become pieces, to be moved, turned or deleted, the part that was
        selected still so (one Undo step). They used to be joined again (user, 2026-12-30). False if they can't be pieces (yet): Edit
        pieces is off again then, and the split still shown."""
        self.var_on.set(False)
        d, app = self.parts(), self.app                  # (looked for with it off: it is of that state)
        if d is not None and not self.usable(d["sec"]):
            app.var_status.set(self.why_not(d["sec"]))
            self.update_box()
            return False
        self.var_on.set(True)
        if d is None:
            return True
        sec, now = d["sec"], time.time()
        size = lambda q: abs(outline_split.area(q)) if len(q) >= 3 else 0.0
        polys = [ns.simple_polygon(q) for q in d["polys"]]
        # (pieces that were never moved and are one of these parts, or several: replaced by them)
        old = [p for p in sec.pieces if p.placed or not any(size(ns.outline_overlap(p.points, q)) > 0.9 * size(q) for q in polys)]
        self.push_undo(sec)
        sec.pieces = [ns.Piece(q, changed_at=now) for q in polys] + old
        self.section()                                   # (first: it clears the selection if the section shown is new to it)
        self.split, self.sel = None, d["sel"]
        app.sel_outline, app.sel_vertices, app.odrag, app.hover = False, set(), None, None
        self.changed(sec)
        app.var_status.set(f"The {len(polys)} parts are pieces now: drag one to move it, Shift-drag to turn it, or Delete tissue.")
        return True

    def delete_pressed(self):
        if self.parts() is not None:
            self.remove_part()
        else:
            self.toggle_hidden()

    def unsplit_pressed(self):
        if self.parts() is not None:
            self.end_split()
        else:
            self.remove_piece()

    def draw_parts(self, sec, color):
        """The outline drawn as its parts, the selected one red (instead of the whole one: Aligner.draw_outline); while its points are
        edited it has the outline's own color (what is selected of it is red), and the others are dashed."""
        d, editing = self.parts(), self.app.sel_outline
        for k in sorted(range(len(d["polys"])), key=lambda k: k == d["sel"]):               # (the selected one on top, along the cut)
            V = self.src_to_view(sec, d["polys"][k])
            self.app.canvas.create_line(*np.vstack([V, V[:1]]).ravel().tolist(), tags="overlay",
                                        fill="red" if k == d["sel"] and not editing else color, width=3 if k == d["sel"] and not editing else 2,
                                        dash=(5, 3) if editing and k != d["sel"] else None)

    def split_outline(self):
        """The Split outline button. What is selected is split: a part of an outline split already, or a piece; with neither, the outline.
        It is cut in two, through the two lines of it selected or else at its narrowest point; the
        smaller part becomes a piece, selected. The parts that are pieces already are not cut again. With Edit pieces off no piece is
        made: the two parts are shown, for one to be taken out of the outline (remove_part)."""
        app, sec = self.app, self.section()
        if sec is None or len(sec.case_points) < 4:
            return
        on = self.var_on.get()
        if on and not self.usable(sec):
            app.var_status.set(self.why_not(sec))
            return
        if self.parts() is not None:
            self.split_part()
            return
        lines = app.cut_lines()
        if on and lines is None and self.piece() is not None:
            self.split_piece(sec, self.piece())
            return
        had = [p.points for p in sec.pieces if len(p.points) >= 3 and (on or p.placed)]
        if lines is not None:
            parts = outline_split.through(sec.case_points, *lines)
            if parts is None:
                app.var_status.set("Not split: a straight cut between those two lines would leave the outline. Select two lines that face "
                                   "each other.")
                return
            parts = [ns.outline_minus(q, had) if had else q for q in parts]
        else:
            rest = ns.outline_minus(sec.case_points, had) if had else sec.case_points
            parts = outline_split.narrowest(rest) if len(rest) >= 4 else None
            if parts is None and had and (len(rest) < 4 or abs(outline_split.area(rest)) < 0.01 * abs(outline_split.area(sec.case_points))):
                app.var_status.set("Not split: all of the outline is pieces already. Click the piece to split first.")
                return
            if parts is None:
                app.var_status.set("Not split: the outline has no narrow point. To choose where: click the outline, click one line of "
                                   "it, Shift-click another, then Split outline.")
                return
        size = [abs(outline_split.area(q)) for q in parts]
        if min(size) < 1e-4 * abs(outline_split.area(sec.case_points)):
            app.var_status.set("Not split: that part is a piece already.")
            return
        app.sel_outline, app.sel_vertices, app.odrag = False, set(), None
        if not on:
            app.hover = None
            self.split = {"sec": sec, "points": sec.case_points, "polys": list(parts), "sel": int(np.argmin(size)), "back": None,
                          "at": app.undo[-1] if app.undo else None, "pieces": ns.pieces_key(sec.pieces),
                          "away": [q for q in (ns.outline_overlap(sec.case_points, p) for p in had) if len(q)]}
            app.canvas.focus_set()
            self.update_box()
            app.draw_overlay()
            app.var_status.set(("Split through the two lines" if lines is not None else "Split at the narrowest point")
                               + ": Delete takes the red part out of the outline (the image is not changed). Click the red outline to edit its "
                               "points, or the other part to select it instead; Split outline again splits the selected one; Esc cancels.")
            return
        self.add_piece(sec, parts[int(np.argmin(size))])
        app.var_status.set(("Split through the two lines" if lines is not None else "Split at the narrowest point")
                           + ": drag the smaller part to move it, or Delete tissue to take it out."
                           + ("" if lines is not None else " Wrong place? Undo, select two lines of the outline, and split again."))

    def split_part(self):
        """Split outline with the outline split already: the part selected cut in two, through the two lines of it selected or else at its
        narrowest point."""
        d, app = self.parts(), self.app
        if d["sel"] is None:
            app.var_status.set("Click the part to split first.")
            return
        lines, part = app.cut_lines(), d["polys"][d["sel"]]
        two = outline_split.through(part, *lines) if lines is not None else outline_split.narrowest(part)
        if two is None and lines is not None:
            app.var_status.set("Not split: a straight cut between those two lines would leave the outline. Select two lines that face "
                               "each other.")
            return
        if two is None:
            app.var_status.set("Not split: the selected part has no narrow point. Click another part to split that one instead.")
            return
        two = sorted(two, key=lambda q: abs(outline_split.area(q)))
        k = d["sel"]
        self.split = dict(d, polys=d["polys"][:k] + two + d["polys"][k + 1:], back=d,
                          at=app.undo[-1] if app.undo else None)
        app.sel_outline, app.sel_vertices, app.odrag, app.hover = False, set(), None, None
        self.update_box()                                # (the smaller one is selected: it has the place of the one split)
        app.draw_overlay()
        app.var_status.set(f"Split the selected part {'through the two lines' if lines is not None else 'at its narrowest point'} ({len(self.split['polys'])} parts now): Delete takes the red one "
                           "out of the outline. Undo takes back this split; Esc cancels them all.")

    def split_piece(self, sec, p):
        """Split outline with a piece selected (Edit pieces on): it becomes two, both where it was; the smaller one selected."""
        app = self.app
        two = outline_split.narrowest(p.points)
        if two is None:
            app.var_status.set("Not split: the selected piece has no narrow point. To split the rest of the outline, click off the pieces "
                               "first.")
            return
        two = sorted(two, key=lambda q: -abs(outline_split.area(q)))
        R, _t = sec.effective()
        E, now, new = ns.rot(p.rotation_deg), time.time(), []
        for q in two:
            c = ns.Piece(q, p.rotation_deg, p.dx_um, p.dy_um, p.hidden, changed_at=now)
            dx, dy = (np.eye(2) - E) @ R @ (p.pivot_src - c.pivot_src)      # (each turns about its own centre from now on)
            c.dx_um, c.dy_um = c.dx_um + float(dx), c.dy_um + float(dy)
            new.append(c)
        self.push_undo(sec)
        i = self.sel
        sec.pieces[i:i + 1] = new
        self.sel = i + 1
        self.changed(sec)
        app.var_status.set("Split the selected piece in two at its narrowest point: the smaller one is selected.")

    def add_piece(self, sec, points_src):
        P = ns.simple_polygon(np.asarray(points_src, float).reshape(-1, 2))
        if len(P) < 3:
            return
        self.push_undo(sec)
        p = ns.Piece(P, changed_at=time.time())
        sec.pieces.append(p)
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
        self.push_undo(sec)
        del sec.pieces[self.sel]
        self.sel = None
        self.changed(sec)

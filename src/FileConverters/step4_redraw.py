"""Step 4's "Redraw outline...": one section's outline found again from the brightness of its tissue, as step 2 finds them, without going
back there (a threshold there is the whole slide's, and replaces the outlines of every section on it; user, 2026-12-31).

    Picture(gray, geo, sec, stack, preview)   what the outline is traced on, without the neighbours' tissue: step 2's picture of the slide
                                       (section_project.overview) round the section, or, with the aligner's preview of the section, that:
                                       its pixels are several times smaller, and it is given the slide picture's brightness, so that the
                                       threshold numbers are the same (user, 2026-12-31: outlines too blocky at tight angles)
    Picture.regions(threshold, ...)    the regions found there, as step 2 finds them (detect_mask, mask_to_polygons), in the section's um
    chosen(regions, now, clicks)       which of them the new outline takes in: those on the outline it has now, then what was clicked
    RedrawWindow(app)                  the floating window: sliders; the regions are drawn on the aligner's picture, a click on one takes
                                       it in or leaves it out; Apply is one Undo step

Only the outline changes (and, asked first, the section's pieces, which were cut from the old one): not its placement, nor the other
sections."""
import queue
import threading
import tkinter as tk
from tkinter import messagebox, ttk

import cv2
import numpy as np

import neuroinfo_stack as ns
import section_project as sp
from tooltip import Tooltip

IN_COLOR, OUT_COLOR = "#40ff60", "#9a9a9a"
DEFAULTS = {"smooth": 8, "pad": 2, "min_mm2": 0.25, "points": 200}      # (as step 2's, but points: 80 there, as NeuroInfo has)
FINER = 4.0                          # (at most this many of the traced picture's pixels across one of step 2's)


def _filled(shape, *polys):
    m = np.zeros(shape, np.uint8)
    for q in polys:
        if len(q) >= 3:
            one = np.zeros(shape, np.uint8)
            cv2.fillPoly(one, [np.round(q).astype(np.int32)], 1)
            m |= one
    return m


class Picture:
    def __init__(self, gray, geo, sec, stack, preview=None):
        self.x0, self.y0, self.k = geo
        self.origin = sec.czi_origin if sec.source_path.lower().endswith(".czi") else None      # (None: the image's own pixels)
        self.px = stack.pixel_um
        h, w = gray.shape[:2]
        box = None                                       # (an image: all of it, as an outline that was too small says little)
        if self.origin is not None:                      # (a scan: the section's scene, all that is read for it)
            bx, by, bw, bh = ns.czi_scenes(sec.source_path)[ns.czi_scene_of(sec, stack)]
            box = np.array([[bx, by], [bx + bw, by + bh]], float)
            box = (box - [self.x0, self.y0]) / self.k
        c0, r0, c1, r1 = (0, 0, w, h) if box is None else (max(int(np.floor(box[0, 0])), 0), max(int(np.floor(box[0, 1])), 0),
                                                           min(int(np.ceil(box[1, 0])), w), min(int(np.ceil(box[1, 1])), h))
        if c1 - c0 < 4 or r1 - r0 < 4:
            raise ValueError("this section is outside its slide's picture")
        self.gray = gray[r0:r1, c0:c1].copy()
        # (pixel j of self.gray is at j * scale + shift in the section's source pixels)
        o = np.array(self.origin if self.origin is not None else (0.0, 0.0))
        self.scale = np.array([self.k, self.k], float)
        self.shift = np.array([c0, r0]) * self.k + [self.x0, self.y0] - o
        self.finer = 1.0                                 # (how many of its pixels across one of the slide picture's)
        if preview is not None:
            self.sharpen(preview, ns.section_source_offset(sec, stack))
        near = [s for s in stack.sections if s is not sec and not s.placeholder and s.source_path == sec.source_path
                and len(s.case_points) >= 3 and (self.origin is None or s.czi_origin is not None)]
        self.others = _filled(self.gray.shape, *[
            self.to_picture(s.case_points, None if self.origin is None else np.subtract(s.czi_origin, self.origin)) for s in near])
        self.gray[self.others > 0] = 0
        self.mm2 = (self.k * self.px / 1000) ** 2         # (of one of the slide picture's pixels: step 2's unit)

    def sharpen(self, preview, offset):
        """The aligner's preview (img, kx, ky; source px + offset = its px, enlarged) in place of the slide picture, in the same grays: the slide
        picture's gray is (a * mean + b) ** 0.6, whatever its stretch (section_project.compose, or a brightfield picture's turned round), so a and b are found
        where the two overlap. Left as it is if they don't agree, or the preview isn't sharper."""
        img, kx, ky = preview
        mean = np.asarray(img, np.float32)
        mean = mean.mean(axis=2) if mean.ndim == 3 else mean
        f = self.k / FINER / max(kx, ky)
        if f > 1:
            h, w = mean.shape
            mean = cv2.resize(mean, (max(int(round(w / f)), 1), max(int(round(h / f)), 1)), interpolation=cv2.INTER_AREA)
            kx, ky = kx * w / mean.shape[1], ky * h / mean.shape[0]
        finer = self.k / max(kx, ky)
        if finer < 1.3:
            return
        scale, shift = np.array([kx, ky], float), np.array([0.5 * kx - 0.5, 0.5 * ky - 0.5]) - offset
        h, w = self.gray.shape
        # (the slide picture's pixel j covers j .. j + 1 of its own size)
        X = (np.arange(w) * self.k + self.shift[0] + self.k / 2 - 0.5 - shift[0]) / scale[0]
        Y = (np.arange(h) * self.k + self.shift[1] + self.k / 2 - 0.5 - shift[1]) / scale[1]
        soft = cv2.GaussianBlur(mean, (0, 0), 0.6 * finer)
        m = cv2.remap(soft, np.tile(X.astype(np.float32), (h, 1)), np.tile(Y.astype(np.float32)[:, None], (1, w)), cv2.INTER_LINEAR,
                      borderMode=cv2.BORDER_CONSTANT, borderValue=-1)
        v = (cv2.GaussianBlur(self.gray, (0, 0), 0.6).astype(np.float32) / 255) ** (1 / 0.6)
        ok = (v > 0.01) & (v < 0.95) & (m > 0)
        if ok.sum() < 200:
            return
        x, y = m[ok].astype(float), v[ok].astype(float)
        for _ in range(4):
            if len(x) < 200 or np.ptp(x) == 0:
                return
            a, b = np.polyfit(x, y, 1)
            off = np.abs(a * x + b - y)
            keep = off <= max(3 * float(np.median(off)), 1e-6)
            x, y = x[keep], y[keep]
        if np.median(np.abs(a * m[ok] + b - v[ok])) > 0.03 or np.corrcoef(x, y)[0, 1] ** 2 < 0.9:      # (of all, not only those kept)
            return
        fine = (np.clip(a * mean + b, 0, 1) ** 0.6 * 255).astype(np.uint8)
        if a < 0:                                        # (brightfield: where nothing was scanned)
            fine[mean <= 0] = 0
        self.gray, self.scale, self.shift, self.finer = fine, scale, shift, finer

    def to_picture(self, P, moved=None):
        """Source um (of a section whose place on the scan differs from this one's by `moved` px) -> self.gray's pixels."""
        P = np.asarray(P, float).reshape(-1, 2)
        return (np.column_stack([P[:, 0], -P[:, 1]]) / self.px + (0.0 if moved is None else moved) - self.shift) / self.scale

    def to_source(self, q):
        """self.gray's pixels -> source um."""
        X = np.asarray(q, float) * self.scale + self.shift
        return np.column_stack([X[:, 0] * self.px, -X[:, 1] * self.px])

    def regions(self, threshold, min_mm2, smooth, pad, points=sp.MAX_VERTICES):
        """smooth, pad: in the slide picture's pixels, as in step 2 (whatever the picture traced)."""
        n = self.finer
        mask = sp.detect_mask(self.gray, threshold, max(int(round(min_mm2 / self.mm2 * n * n)), 1), int(round(smooth * n)), int(round(pad * n)))
        mask[self.others > 0] = 0                        # (smoothing and padding don't reach into a neighbour either)
        return [self.to_source(q) for q in sp.mask_to_polygons(mask, int(points))]


def chosen(regions, now, clicks=()):
    """[whether each region is in the new outline]. now: the outline the section has. clicks: [((x, y) in source um, in or out)]."""
    if not regions:
        return []
    size = [abs(sp.signed_area(q)) for q in regions]
    if len(now) >= 3:
        old = abs(sp.signed_area(np.asarray(now)))
        both = [abs(sp.signed_area(o)) if len(o) >= 3 else 0.0 for o in (ns.outline_overlap(now, q, 400) for q in regions)]
        out = [b >= 0.5 * s or b >= 0.2 * old for b, s in zip(both, size)]
        if not any(out) and any(both):
            out[int(np.argmax(both))] = True
    else:
        out = [False] * len(regions)
    if not any(out):
        out[int(np.argmax(size))] = True
    for (x, y), on in clicks:
        i = region_at(regions, x, y)
        if i is not None:
            out[i] = on
    return out


def region_at(regions, x, y):
    for i, q in enumerate(regions):
        c = q.mean(0)                                    # (float32: near 0, for the digits)
        if cv2.pointPolygonTest((q - c).astype(np.float32).reshape(-1, 1, 2), (float(x - c[0]), float(y - c[1])), False) >= 0:
            return i
    return None


def outline_of(regions, on):
    """One outline of the regions chosen (joined as step 2's Merge does), or None."""
    take = [q for q, o in zip(regions, on) if o]
    return None if not take else take[0] if len(take) == 1 else sp.merge_group(take)


def why_not(app):
    st = app.stack
    if st is None or not st.sections:
        return "Open a project first."
    s = st.sections[app.cur]
    if st.read_only:
        return "This JPX is open read-only: its outlines can't be changed."
    if s.placeholder or not s.renderable:
        return "This section has no source image to find the outline in."
    if st.source_reduction > 1:
        return "This stack is at a reduced resolution: redraw the outline in the full one."
    if s.source_path.lower().endswith(".czi") and s.czi_origin is None:
        return "This section is still being located on its scan: try again in a moment."
    return ""


class RedrawWindow:
    """One per aligner (app.redraw_window). It works on the current section: on another one, it starts afresh there."""

    def __init__(self, app):
        self.app, self.stack = app, app.stack
        self.sec = self.picture = None
        self.list, self.on, self.clicks = [], [], []
        self.closed, self.job, self.filling = False, None, False
        self.msgs = queue.Queue()
        w = self.win = tk.Toplevel(app.root)
        w.withdraw()
        w.title("Step 4: redraw outline")
        w.transient(app.root)
        w.resizable(False, False)
        w.protocol("WM_DELETE_WINDOW", self.close)
        w.bind("<Escape>", lambda e: self.close())
        f = ttk.Frame(w, padding=10)
        f.pack(fill=tk.BOTH, expand=True)
        self.var_name = tk.StringVar(w, "")
        ttk.Label(f, textvariable=self.var_name, font=("Segoe UI", 10, "bold"), wraplength=340).pack(anchor="w")
        ttk.Label(f, text="Finds this section's outline again from its brightness. Green on the picture: the new outline. Gray: found, "
                          "but left out. Click one to change that. Dashed yellow: the outline now.",
                  wraplength=340, foreground="gray30", justify=tk.LEFT).pack(anchor="w", pady=(2, 8))
        ttk.Label(f, text="For tight corners: more Detail, and little or no smoothing.", wraplength=340, foreground="gray30").pack(anchor="w", pady=(0, 8))
        self.scales, self.texts = {}, {}
        for key, top in (("threshold", 255), ("min_mm2", 3), ("smooth", 20), ("pad", 10), ("points", 600)):
            self.texts[key] = tk.StringVar(w, "")
            row = ttk.Frame(f)
            row.pack(fill=tk.X)
            ttk.Label(row, textvariable=self.texts[key]).pack(side=tk.LEFT)
            if key == "threshold":
                self.b_auto = ttk.Button(row, text="Auto", width=6, command=self.auto)
                self.b_auto.pack(side=tk.RIGHT)
                Tooltip(self.b_auto, "A threshold worked out from this section alone.")
            sc = self.scales[key] = ttk.Scale(f, from_=20 if key == "points" else 0, to=top, length=340, command=lambda _v: self.moved())
            sc.pack(fill=tk.X, pady=(0, 8))
        self.var_found = tk.StringVar(w, "")
        ttk.Label(f, textvariable=self.var_found, foreground="gray30", wraplength=340, justify=tk.LEFT).pack(anchor="w")
        row = ttk.Frame(f)
        row.pack(fill=tk.X, pady=(10, 0))
        ttk.Button(row, text="Cancel", command=self.close).pack(side=tk.RIGHT)
        self.b_apply = ttk.Button(row, text="Apply", command=self.apply)
        self.b_apply.pack(side=tk.RIGHT, padx=6)
        try:
            from open_file_dialog import place_on_parent_monitor
            place_on_parent_monitor(w, app.root)
        except Exception:
            pass
        w.deiconify()
        self.start()
        self.poll()

    # ---- the section -----------------------------------------------------------------------------------------------------
    def start(self):
        """Begin on the current section: its slide's picture is fetched by a thread (kept on disk since step 2: quick, as a rule)."""
        app = self.app
        self.sec = sec = app.stack.sections[app.cur]
        self.picture, self.list, self.on, self.clicks = None, [], [], []
        app.sel_outline, app.sel_vertices, app.odrag, app.hover = False, set(), None, None
        self.var_name.set(f"Section {sec.index + 1}: {sec.name}")
        self.enable(False)
        why = why_not(app)
        self.var_found.set(why or "Getting the slide's picture...")
        app.request_redraw()
        if why:
            return
        project, project_path, path = app.project_obj, app.project_path, sec.source_path
        stack, preview = self.stack, None if sec.frame in app.frame_previews else app.previews.get(sec.frame)

        def work():
            try:
                gray, geo = sp.overview(path)[:2]
                slide = None
                try:
                    same = lambda p: ns.os.path.normcase(ns.os.path.abspath(p))
                    proj = project or (sp.Project.load(project_path) if project_path else None)
                    slide = next((s for s in proj.slides if same(s.path) == same(path)), None) if proj is not None else None
                except Exception:
                    pass                                 # (its settings only start the sliders)
                self.msgs.put((sec, Picture(gray, geo, sec, stack, preview), sp.auto_threshold(gray), slide))
            except Exception as e:
                self.msgs.put((sec, None, f"{type(e).__name__}: {e}", None))
        threading.Thread(target=work, daemon=True, name="redraw-outline").start()

    def poll(self):
        if self.closed:
            return
        app = self.app
        if app.stack is not self.stack or not app.stack.sections:
            self.close()
            return
        if app.stack.sections[min(app.cur, len(app.stack.sections) - 1)] is not self.sec:
            self.start()
        try:
            while True:
                sec, picture, threshold, slide = self.msgs.get_nowait()
                if sec is self.sec:
                    self.got(picture, threshold, slide)
        except queue.Empty:
            pass
        self.win.after(100, self.poll)

    def got(self, picture, threshold, slide):
        if picture is None:
            self.var_found.set(f"Can't get this section's part of the slide's picture ({threshold}).")
            return
        self.picture = picture
        start = dict(DEFAULTS, threshold=threshold)
        if slide is not None:                            # (as step 2 has them for this slide)
            start.update(smooth=slide.smooth, pad=slide.pad)
            if slide.threshold >= 0:
                start["threshold"] = slide.threshold
            if slide.min_area > 0:
                start["min_mm2"] = slide.min_area * self.picture.mm2
        start.update(self.app.redraw_settings.get(self.sec.frame, {}))      # (this section's, if redrawn before)
        self.enable(True)                                # (first: a disabled ttk.Scale takes no value)
        self.fill(start)
        self.find()

    def fill(self, values):
        self.filling = True
        for key, v in values.items():
            self.scales[key].set(v)
        self.filling = False
        self.label()

    def enable(self, on):
        for b in (*self.scales.values(), self.b_auto, self.b_apply):
            b.state(["!disabled"] if on else ["disabled"])

    # ---- the settings ------------------------------------------------------------------------------------------------------
    def values(self):
        v = {key: float(sc.get()) for key, sc in self.scales.items()}
        part = 4 if self.picture is not None and self.picture.finer > 1 else 1      # (steps of a quarter of step 2's pixel, or whole ones)
        return dict(threshold=int(round(v["threshold"])), min_mm2=v["min_mm2"], smooth=round(v["smooth"] * part) / part,
                    pad=round(v["pad"] * part) / part, points=int(round(v["points"])))

    def label(self):
        v = self.values()
        um = self.picture.k * self.picture.px if self.picture is not None else 0
        self.texts["threshold"].set(f"Brightness threshold: {v['threshold']}")
        self.texts["min_mm2"].set(f"Ignore regions smaller than {v['min_mm2']:.2f} mm²")
        self.texts["smooth"].set(f"Smoothing: {v['smooth'] * um:.0f} µm, outward" if v["smooth"] else "Smoothing: none")
        self.texts["pad"].set(f"Padding: {v['pad'] * um:.0f} µm" if v["pad"] else "Padding: none")
        self.texts["points"].set(f"Detail: up to {v['points']} points")

    def moved(self):
        if self.filling or self.picture is None:
            return
        self.label()
        if self.job is not None:
            self.win.after_cancel(self.job)
        self.job = self.win.after(25, self.find)

    def auto(self):
        if self.picture is not None:
            g = self.picture.gray[self.picture.others == 0]
            self.fill({"threshold": sp.auto_threshold(g.reshape(1, -1)) if g.size else 0})
            self.find()

    def find(self):
        if self.job is not None:
            self.win.after_cancel(self.job)
            self.job = None
        if self.closed or self.picture is None:
            return
        self.list = self.picture.regions(**self.values())
        self.choose()

    def choose(self):
        self.on = chosen(self.list, self.sec.case_points, self.clicks)
        n, took = len(self.list), sum(self.on)
        self.var_found.set("Nothing found: lower the threshold." if not n else "Every region is left out: click one on the picture." if not took else
                           f"{n} region{'s' if n != 1 else ''} found, {took} in the outline" + (", joined into one." if took > 1 else "."))
        self.b_apply.state(["!disabled"] if took else ["disabled"])
        self.app.draw_overlay()

    # ---- on the aligner's picture ----------------------------------------------------------------------------------------------
    def active(self):
        """Whether the picture shows this window's work (the current section is the one it is on)."""
        st = self.app.stack
        return (not self.closed and st is self.stack and self.sec is not None and self.app.cur < len(st.sections)
                and st.sections[self.app.cur] is self.sec)

    def clicked(self, x, y):
        if not self.active() or self.picture is None:
            return
        p = self.app.pieces.view_to_src(self.sec, x, y)
        i = region_at(self.list, *p)
        if i is None:
            self.app.var_status.set("No region there: lower the threshold (or the smallest size) until it is found.")
            return
        self.clicks.append(((float(p[0]), float(p[1])), not self.on[i]))
        self.choose()

    def draw(self, color):
        """The section's outline now, dashed, and the regions found."""
        to_view, c = self.app.pieces.src_to_view, self.app.canvas
        lines = [(self.sec.case_points, color, 1, (3, 4))]
        lines += [(q, IN_COLOR if on else OUT_COLOR, 2, None if on else (5, 3)) for on, q in sorted(zip(self.on, self.list), key=lambda e: e[0])]
        for q, col, width, dash in lines:
            if len(q) >= 3:
                V = to_view(self.sec, q)
                c.create_line(*np.vstack([V, V[:1]]).ravel().tolist(), fill=col, width=width, dash=dash, tags="overlay")

    # ---- the end ----------------------------------------------------------------------------------------------------------------
    def apply(self):
        app, sec = self.app, self.sec
        if self.job is not None:                         # (a slider moved just now)
            self.find()
        P = outline_of(self.list, self.on)
        if P is None or not self.active():
            return
        if app.busy:
            messagebox.showinfo("Redraw outline", "An export is running: apply this when it is done.", parent=self.win)
            return
        if sec.pieces:
            n = len(sec.pieces)
            placed = any(p.placed for p in sec.pieces)
            if not messagebox.askyesno(
                    "Replace the parts too?",
                    f"This section's outline is in parts, or has pieces ({n}), made from the outline it has now. The new outline replaces "
                    f"{'them' if n > 1 else 'it'}" + (": tissue that was moved goes back where it was, and tissue that was deleted comes back."
                                                      if placed else ".") + "\n\nReplace the outline and the parts? (Undo brings them back.)",
                    parent=self.win):
                return
            app.pieces.push_undo(sec)
        else:
            app.push_outline_undo(sec)
        app.redraw_settings[sec.frame] = self.values()
        had, sec.pieces, sec.case_points = bool(sec.pieces), [], P
        app.pieces.sel = app.pieces.part = None
        self.close()
        if had:
            app.pieces.changed(sec)
        else:
            app.refresh_list_item(sec.index)
            app.pieces.update_box()
            app.redraw()
        app.var_status.set(f"Section {sec.index + 1} has its new outline. Undo brings the old one back.")

    def close(self):
        if self.closed:
            return
        self.closed = True
        try:
            self.win.destroy()
        except tk.TclError:
            pass
        if self.app.redraw_window is self:
            self.app.redraw_window = None
        if self.app.stack is self.stack and self.stack is not None and self.stack.sections:
            self.app.request_redraw()


def open_redraw_window(app):
    """The "Redraw outline..." button: the window (brought up again if it is open)."""
    w = app.redraw_window
    if w is not None and not w.closed and w.stack is app.stack:
        w.win.deiconify()
        w.win.lift()
        return
    why = why_not(app)
    if why:
        app.var_status.set(why)
        return
    app.redraw_window = RedrawWindow(app)

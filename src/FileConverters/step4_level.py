"""Step 4's "Level the sections": Step 6's leveling (section_symmetry) in the aligner, on the sections themselves.

Step 6 levels each section in the atlas-aligned 2D view, about the atlas's midline, and changes the registration. Here the frame
is the stack's own canvas (u = x um, v = -y um: down on the screen, as Step 6's v is ventral) and the midline is the canvas's
vertical middle line; a correction changes the section's own Edit (its rotation and shift), so what the JPX export writes.

    level_items(stack, previews, frame_previews)   what section_symmetry.level_stack needs, from the aligner's previews
    corrected_edit(sec, row)                       the section's Edit with a row's correction on top of it
    merge(before, new, params)                     a new estimate of some corrections put into the one there was
    LevelWindow(app)                               the floating window: Estimate (started by itself on opening), the three
                                                   strip charts, Preview, Apply

Sections the aligner can't place again (no source image: their JPX frame is shown as it is) are held where they are, as Step 6
holds anchors: their neighbours chain to them. A correction is turn first, about the point the section turns about (its
outline centre moved by its shift), then move: so it goes on top of whatever edit the section has, and edits made after the
estimate don't void it (as in Step 6)."""
import copy
import queue
import threading
import tkinter as tk
from tkinter import ttk

import numpy as np

import neuroinfo_stack as ns

PARAMS = ("deg", "du", "dv")
CHARTS = (("deg", "Turn (°, clockwise)"), ("du", "Left-right (µm, + right)"), ("dv", "Up-down (µm, + down)"))
BIG_DEG, BIG_UM = 1.0, 50.0            # (a correction this large or more is counted in the summary, as Step 6 does)


def level_items(stack, previews, frame_previews):
    """(items, frames, fixed): items for section_symmetry.level_stack, [(number, img, mask, st_to_uv, pivot_uv, midline_u)] in stack
    order (number = the section's position + 1); frames {number: frame}; fixed: the numbers of sections held where they are.
    Each is measured as repaired: its pieces where they were moved, without those deleted (user, 2026-12-30)."""
    import atlas_view3d as v3
    import cv2
    px = stack.pixel_um
    S = np.diag([px, px, 1.0])                                    # (canvas px -> frame um)
    midline = stack.canvas_w * px / 2
    items, frames, fixed = [], {}, set()
    for sec in stack.sections:
        if sec.placeholder:
            continue
        pv = previews.get(sec.frame)
        if pv is None:
            continue
        img, kx, ky = pv
        is_frame = sec.frame in frame_previews
        moved = not is_frame and any(p.placed for p in sec.pieces)
        if moved and not v3.outline_polys(sec, False) and len(sec.case_points):
            continue                                              # (all of it deleted: nothing to measure)
        off = (0.0, 0.0) if is_frame else ns.section_source_offset(sec, stack)
        if moved:
            img, off = v3.room_for_pieces(sec, stack, img, kx, ky, off)
        ph, pw = img.shape[:2]
        if is_frame:                                              # (the JPX's own frame: already on the canvas)
            M = np.eye(3)
        else:
            R, t = sec.effective()
            M = np.vstack([ns.canvas_to_source_matrix(R, t, px), [0, 0, 1]])        # canvas px -> source px
            M[:2, 2] += off
        P = np.array([[1 / kx, 0, 0.5 / kx - 0.5], [0, 1 / ky, 0.5 / ky - 0.5], [0, 0, 1]])   # source px -> preview px
        A = S @ np.linalg.inv(P @ M) @ np.diag([pw, ph, 1.0])    # texture (s, t) -> frame um
        n = sec.index + 1
        pts = sec.rest_stack_points
        if len(pts) >= 3:
            uv = np.column_stack([pts[:, 0], -pts[:, 1], np.ones(len(pts))])
            pp = (np.diag([pw, ph, 1.0]) @ np.linalg.inv(A) @ uv.T).T[:, :2]
            mask = np.zeros((ph, pw), np.uint8)
            cv2.fillPoly(mask, [np.round(pp * 16).astype(np.int32)], 1, shift=4)
            mask = mask.astype(bool)
        elif len(sec.case_points) >= 3:                           # (all of it is in moved pieces, drawn below)
            mask = np.zeros((ph, pw), bool)
        else:
            mask = np.asarray(img).max(axis=2) > 0
        if moved:
            img, mask = v3.pieces_on_texture(sec, stack, np.array(img, np.float32), mask, kx, ky, off)     # (a copy: drawn on)
        q = sec.center + np.array([sec.edit.dx_um, sec.edit.dy_um])              # (where it turns about now)
        items.append((n, np.asarray(img, np.float32), mask, A, (float(q[0]), float(-q[1])), midline))
        frames[n] = sec.frame
        if is_frame or not sec.renderable:
            fixed.add(n)
    return items, frames, fixed


def corrected_edit(sec, row):
    """The section's Edit with the row's correction on top: turned by deg (clockwise on the screen) about the point it turns
    about, then moved by du (right) and dv (down)."""
    e = sec.edit
    return ns.Edit(e.rotation_deg - (row.get("deg") or 0.0), e.dx_um + (row.get("du") or 0.0),
                   e.dy_um - (row.get("dv") or 0.0), e.flip)


def has_correction(row):
    return not row.get("fixed") and any(abs(row.get(p) or 0.0) > 1e-9 for p in PARAMS)


def merge(before, new, params):
    """A new estimate of some corrections (params) put into the one there was (rows by frame): the others stay as they were."""
    sym = "deg" in params or "du" in params
    old = {r["frame"]: r for r in before or []}
    out = []
    for r in new:
        b = old.get(r["frame"])
        row = dict(r) if b is None else dict(b, n=r["n"], fixed=r["fixed"])
        for p in PARAMS:
            if b is None or p in params:
                row[p] = r.get(p) or 0.0
        if sym or b is None:
            row.update(own_deg=r["own_deg"], own_du=r["own_du"], conf=r["conf"], flag=r["flag"])
        out.append(row)
    return out


class LevelWindow:
    """The floating window. One per aligner (app.level_window); it follows the aligner's stack, and closes when another is opened."""

    def __init__(self, app):
        self.app = app
        self.stack = app.stack
        self.result = None               # [{"frame", "n", "deg", "du", "dv", "own_deg", "own_du", "conf", "flag", "fixed"}]
        self.running = False
        self.stop = False
        self.msgs = queue.Queue()
        self.params = PARAMS
        self.closed = False
        root = app.root
        w = self.win = tk.Toplevel(root)
        w.withdraw()
        w.title("Step 4: level the sections")
        w.transient(root)
        w.protocol("WM_DELETE_WINDOW", self.close)
        w.bind("<Escape>", lambda e: self.close())
        f = ttk.Frame(w, padding=8)
        f.pack(fill=tk.BOTH, expand=True)
        top = ttk.Frame(f)
        top.pack(fill=tk.X)
        self.est_button = ttk.Button(top, text="Estimate all", command=lambda: self.estimate(PARAMS))
        self.est_button.pack(side=tk.LEFT)
        self.stop_button = ttk.Button(top, text="Stop", command=self.ask_stop)
        self.progress = ttk.Progressbar(top, length=160, mode="determinate")
        self.var_status = tk.StringVar(w, "Estimate turns each section upright and centres it on the canvas's middle line "
                                          "(by its mirror symmetry), and evens out up-down between neighbours. Nothing changes "
                                          "until Apply.")
        ttk.Label(f, textvariable=self.var_status, foreground="gray25", wraplength=820, justify=tk.LEFT).pack(fill=tk.X, pady=(6, 4))
        self.top = top
        self.charts = {}
        for key, title in CHARTS:
            row = ttk.Frame(f)
            row.pack(fill=tk.BOTH, expand=True, pady=2)
            side = ttk.Frame(row)
            side.pack(side=tk.RIGHT, fill=tk.Y, padx=(6, 0))
            ttk.Label(side, text=title).pack(anchor="w")
            b = ttk.Button(side, text="Estimate", command=lambda k=key: self.estimate((k,)))
            b.pack(anchor="w", pady=(4, 0))
            c = tk.Canvas(row, height=110, background="#14171d", highlightthickness=0, cursor="hand2")
            c.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
            c.bind("<Configure>", lambda e: self.draw())
            c.bind("<Button-1>", lambda e, k=key: self.on_click(k, e))
            c.bind("<Motion>", lambda e, k=key: self.on_hover(k, e))
            c.bind("<Leave>", lambda e: self.var_hover.set(""))
            self.charts[key] = (c, b)
        self.var_hover = tk.StringVar(w, "")
        ttk.Label(f, textvariable=self.var_hover, foreground="gray30").pack(anchor="w")
        bottom = ttk.Frame(f)
        bottom.pack(fill=tk.X, pady=(6, 0))
        ttk.Label(bottom, text="Dots: each section's own estimate (darker: less sure; red ring: not followed). Line: what Apply "
                               "does. Grey: held where it is (no source image). Blue: the current section; click to go to one.",
                  foreground="gray30", wraplength=560, justify=tk.LEFT).pack(side=tk.LEFT)
        ttk.Button(bottom, text="Close", command=self.close).pack(side=tk.RIGHT)
        self.apply_button = ttk.Button(bottom, text="Apply", command=self.apply_and_close)
        self.apply_button.pack(side=tk.RIGHT, padx=6)
        self.var_preview = tk.BooleanVar(w, True)
        ttk.Checkbutton(bottom, text="Preview in the aligner", variable=self.var_preview,
                        command=self.preview_changed).pack(side=tk.RIGHT, padx=6)
        w.geometry("900x520")
        try:
            from open_file_dialog import place_on_parent_monitor
            place_on_parent_monitor(w, root, dy=root.winfo_height() - 560)
        except Exception:
            pass
        w.deiconify()
        self.update_buttons()
        self.shown_cur = None
        self.poll()
        self.auto_estimate()

    def auto_estimate(self):
        """Opened with no estimate: Estimate all starts by itself (once the sections' pictures are all in)."""
        if self.closed or self.running or self.result is not None or self.app.stack is not self.stack:
            return
        if self.app.loading_previews:
            self.var_status.set("The estimate starts once the sections' pictures are all in...")
            self.win.after(500, self.auto_estimate)
            return
        self.estimate(PARAMS)

    # ---- estimating (a worker thread; its news comes back through self.msgs) -----------------------------------------------
    def estimate(self, params):
        app = self.app
        if self.running or app.stack is not self.stack:
            return
        if app.loading_previews:
            self.var_status.set("The sections' pictures are still loading: estimate once they are all in.")
            return
        items, frames, fixed = level_items(self.stack, app.previews, app.frame_previews)
        if len(items) < 2:
            self.var_status.set("Not enough sections with pictures to level.")
            return
        self.params = tuple(params)
        self.running, self.stop = True, False
        self.progress.config(maximum=2 * len(items), value=0)
        self.update_buttons()
        self.var_status.set("Starting...")

        def work():
            import section_symmetry as sy
            try:
                rows = sy.level_stack(items, lambda d, t: self.msgs.put(("progress", (d, t))), stop=lambda: self.stop,
                                      fixed=fixed, params=self.params)
                if rows is not None:
                    for r in rows:
                        r["frame"] = frames[r["n"]]
                        r["fixed"] = r.pop("anchor", False)
                self.msgs.put(("done", rows))
            except Exception as e:
                self.msgs.put(("error", f"{type(e).__name__}: {e}"))
        threading.Thread(target=work, daemon=True, name="step4-level").start()

    def ask_stop(self):
        self.stop = True

    def poll(self):
        if self.closed:
            return
        if self.app.stack is not self.stack:          # (another stack was opened, or this one closed)
            self.close(ask=False)
            return
        try:
            while True:
                kind, data = self.msgs.get_nowait()
                if kind == "progress":
                    done, total = data
                    self.progress.config(value=done)
                    half = total // 2
                    self.var_status.set(f"Measuring each section: {done} of {half}" if done <= half
                                        else f"Comparing neighbours: {done - half} of {max(half - 1, 1)}")
                else:
                    self.running = False
                    if kind == "error":
                        self.var_status.set(f"Could not estimate: {data}" + (" (what there was before is kept)" if self.result else ""))
                    elif data is None:
                        self.var_status.set("Stopped." + (" (what there was before is kept)" if self.result else ""))
                    else:
                        self.result = merge(self.result, data, self.params)
                        self.var_status.set(self.summary())
                    self.update_buttons()
                    self.preview_changed()
                    self.draw()                         # (the charts: nothing else redraws them when an estimate ends)
        except queue.Empty:
            pass
        if self.app.cur != self.shown_cur:              # (the current section's marker follows the aligner)
            self.draw()
        self.win.after(150, self.poll)

    def summary(self):
        rows = [r for r in self.result if not r.get("fixed")]
        big = sum(1 for r in rows if abs(r["deg"]) >= BIG_DEG or abs(r["du"]) >= BIG_UM or abs(r["dv"]) >= BIG_UM)
        unsure = sum(1 for r in rows if r.get("flag"))
        held = len(self.result) - len(rows)
        return (f"{len(self.result)} sections: {big} would turn {BIG_DEG:g}° or more, or move {BIG_UM:g} µm or more. "
                + (f"{unsure} could not be measured well (torn, uneven, half a section): they follow their neighbours. " if unsure else "")
                + (f"{held} held where they are (no source image). " if held else "")
                + "Apply to place them so (one Undo step).")

    def update_buttons(self):
        if self.running:
            self.stop_button.pack(side=tk.LEFT, padx=6)
            self.progress.pack(side=tk.LEFT, padx=6)
        else:
            self.stop_button.pack_forget()
            self.progress.pack_forget()
        state = ["disabled"] if self.running else ["!disabled"]
        self.est_button.state(state)
        for c, b in self.charts.values():
            b.state(state)
        can = not self.running and bool(self.result) and any(has_correction(r) for r in self.result)
        self.apply_button.state(["!disabled"] if can else ["disabled"])

    # ---- the preview in the aligner, and Apply ----------------------------------------------------------------------------
    def preview_changed(self):
        on = self.var_preview.get() and bool(self.result) and not self.running
        self.app.level_preview = {r["frame"]: r for r in self.result if has_correction(r)} if on else None
        self.app.redraw()

    def apply_and_close(self):
        """The Apply button: the estimate applied, then the window closed (user, 2026-12-07); it stays open if nothing could
        be applied (the aligner busy: its status says so here)."""
        n = self.apply()
        if n:
            self.close(ask=False)
            self.app.var_status.set(f"Leveled {n} sections (Undo takes it back, all at once).")

    def apply(self):
        """The estimate applied to the sections (one Undo step). Returns how many sections it changed (0: none)."""
        app = self.app
        if not self.result or self.running or app.stack is not self.stack:
            return 0
        if app.busy or self.stack.read_only:
            self.var_status.set("The aligner is busy: try again in a moment.")
            return 0
        by_frame = {s.frame: s for s in self.stack.sections}
        step = []
        for r in self.result:
            s = by_frame.get(r["frame"])
            if s is None or not s.renderable or not has_correction(r):
                continue
            step.append((s.frame, copy.copy(s.edit)))
            s.edit = corrected_edit(s, r)
        if not step:
            return 0
        app.undo.append(step)
        self.result = None
        app.level_preview = None
        app.refresh_list()
        app.update_controls()
        app.redraw()
        self.update_buttons()
        self.draw()
        self.var_status.set(f"Applied to {len(step)} sections (Undo in the aligner takes it back, all at once).")
        return len(step)

    # ---- the charts ------------------------------------------------------------------------------------------------------
    def geometry(self, key, c):
        """(x of row i, y of value, range) for chart `key` on canvas c."""
        w, h = max(c.winfo_width(), 50), max(c.winfo_height(), 30)
        n = len(self.result)
        vals = [abs(r.get(key) or 0.0) for r in self.result]
        own = "own_deg" if key == "deg" else "own_du" if key == "du" else None
        if own:
            vals += [abs(r[own]) for r in self.result if r.get(own) is not None]
        span = max(max(vals, default=0.0), 0.5 if key == "deg" else 20.0) * 1.1
        pad = 8

        def x(i):
            return pad + (w - 2 * pad) * (i + 0.5) / max(n, 1)

        def y(v):
            return h / 2 - (h / 2 - 6) * max(-1.0, min(1.0, v / span))
        return x, y, span

    def draw(self):
        if self.closed:
            return
        self.shown_cur = self.app.cur
        cur_frame = self.stack.sections[self.app.cur].frame if self.stack.sections and self.app.cur < len(self.stack.sections) else None
        for key, (c, _b) in self.charts.items():
            c.delete("all")
            w, h = c.winfo_width(), c.winfo_height()
            c.create_line(0, h / 2, w, h / 2, fill="#3a404c")
            if not self.result:
                c.create_text(w / 2, h / 2 - 12, text="(not estimated)", fill="#6b7280")
                continue
            x, y, span = self.geometry(key, c)
            unit = "°" if key == "deg" else " µm"
            c.create_text(4, 2, anchor="nw", text=f"+{span:.3g}{unit}", fill="#6b7280", font=("Segoe UI", 8))
            c.create_text(4, h - 2, anchor="sw", text=f"-{span:.3g}{unit}", fill="#6b7280", font=("Segoe UI", 8))
            for i, r in enumerate(self.result):
                if r.get("fixed"):
                    c.create_line(x(i), 4, x(i), h - 4, fill="#3d424d")
                if r["frame"] == cur_frame:
                    c.create_line(x(i), 0, x(i), h, fill="#4f8cff", width=2)
            own = "own_deg" if key == "deg" else "own_du" if key == "du" else None
            if own:
                for i, r in enumerate(self.result):
                    v = r.get(own)
                    if v is None:
                        continue
                    g = int(70 + 150 * max(0.0, min(1.0, r.get("conf") or 0.0)))
                    col = f"#{g:02x}{g:02x}{g:02x}"
                    c.create_oval(x(i) - 2.5, y(v) - 2.5, x(i) + 2.5, y(v) + 2.5, fill=col, outline="")
                    if r.get("flag"):
                        c.create_oval(x(i) - 5, y(v) - 5, x(i) + 5, y(v) + 5, outline="#ff5c5c")
            pts = []
            for i, r in enumerate(self.result):
                pts += [x(i), y(r.get(key) or 0.0)]
            if len(pts) >= 4:
                c.create_line(*pts, fill="#ffd23f", width=1.5)

    def row_at(self, key, e):
        if not self.result:
            return None
        c = self.charts[key][0]
        w = max(c.winfo_width(), 50)
        i = int((e.x - 8) / max(w - 16, 1) * len(self.result))
        return self.result[i] if 0 <= i < len(self.result) else None

    def on_click(self, key, e):
        r = self.row_at(key, e)
        if r is None:
            return
        s = next((s for s in self.stack.sections if s.frame == r["frame"]), None)
        if s is not None:
            self.app.select(s.index)
            self.draw()

    def on_hover(self, key, e):
        r = self.row_at(key, e)
        if r is None:
            self.var_hover.set("")
            return
        s = next((s for s in self.stack.sections if s.frame == r["frame"]), None)
        name = f"Section {s.index + 1}: {s.name}" if s is not None else f"Section {r['n']}"
        if r.get("fixed"):
            self.var_hover.set(f"{name}: held where it is (no source image)")
            return
        own = r.get("own_deg") if key == "deg" else r.get("own_du") if key == "du" else None
        unit = "°" if key == "deg" else " µm"
        self.var_hover.set(f"{name}:  Apply {r.get(key) or 0:+.2f}{unit}" + (f"   (own estimate {own:+.2f}{unit}, "
                           f"sureness {r.get('conf') or 0:.0%})" if own is not None else "") + ("   not followed" if r.get("flag") else ""))

    def pending(self):
        """An estimate not applied yet (with something to apply), or one under way."""
        return self.running or (bool(self.result) and any(has_correction(r) for r in self.result))

    def close(self, ask=True):
        """Close and Escape and the window's X: an estimate not applied yet is asked about first (Apply it, close without
        applying it, or stay). Not asked when the aligner's stack changed (ask=False)."""
        if self.closed:
            return
        if ask and self.pending():
            from tkinter import messagebox
            self.win.lift()
            if self.running:
                if not messagebox.askokcancel("Level the sections", "The estimate is still running. Stop it and close?",
                                              icon="warning", parent=self.win):
                    return
            else:
                n = sum(1 for r in self.result if has_correction(r))
                answer = messagebox.askyesnocancel(
                    "Level the sections: not applied",
                    f"The estimate for {n} sections has not been applied, so closing drops it and the sections stay as they "
                    "are (edits you made by hand in the aligner are kept either way).\n\nApply it before closing?",
                    icon="warning", parent=self.win)
                if answer is None:
                    return
                if answer:
                    self.apply()
                    if self.pending():           # (not applied: the aligner was busy)
                        return
        self.closed = True
        self.stop = True
        if getattr(self.app, "level_window", None) is self:
            self.app.level_window = None
        if getattr(self.app, "level_preview", None) is not None:
            self.app.level_preview = None
            try:
                self.app.redraw()
            except Exception:
                pass
        try:
            self.win.destroy()
        except Exception:
            pass


def open_level_window(app):
    """The aligner's "Level the sections..." button: the window (brought up again if it is open)."""
    if app.stack is None or app.stack.read_only:
        return
    w = getattr(app, "level_window", None)
    if w is not None and not w.closed and w.stack is app.stack:
        w.win.deiconify()
        w.win.lift()
        return
    if w is not None:
        w.close(ask=False)
    app.level_window = LevelWindow(app)

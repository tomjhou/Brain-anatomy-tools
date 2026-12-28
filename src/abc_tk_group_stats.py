"""Group statistics: a group's most abundant genes by raw counts, in a window of its own.

Opened from the "Group statistics" button of a group's tip: in the main window's group list, and on a group's dot in the Analyze window."""

import tkinter as tk
from tkinter import ttk

import numpy as np

SAMPLE_CELLS = 50_000          # a bigger group is described from this many of its cells, picked at random (the same ones each time)
DEFAULT_TOP = 20


def group_rows(viewer, level, label):
    """The run's cells (indices) of the group `label` at `level`."""
    values = viewer.info.get(level)
    if values is None:
        return np.zeros(0, np.int64)
    return np.flatnonzero(np.asarray(values).astype(str) == str(label))


def sample(rows):
    """The cells a group is described from: all of them, or SAMPLE_CELLS of a bigger one picked at random (the same ones each time)."""
    rows = np.asarray(rows)
    if len(rows) > SAMPLE_CELLS:
        rows = np.sort(np.random.default_rng(0).choice(rows, SAMPLE_CELLS, replace=False))
    return rows


def compute_imputed(viewer, rows):
    """The group's mean imputed expression (linear: 2**v - 1 of the stored log2 values) of every imputed gene, read from the imputed file for the
    group's cells only (the file's blocks that hold them). Called in a thread; the imputed genes must be loaded."""
    from abc_tk_analyze import group_means_imputed
    import abc_core as core
    n = len(rows)
    rows = sample(rows)
    source = viewer.imputed_state["adata"]
    every = core.cell_positions(viewer.adata.obs_names, source.obs_names)
    positions = np.full(len(every), -1, np.int64)
    positions[rows] = every[rows]                      # (the other cells are not read at all)
    found = int((positions >= 0).sum())
    if not found:
        raise ValueError("none of the group's cells is in the imputed file")
    codes = np.zeros(len(every), np.int64)
    means = group_means_imputed(source.filename, positions, {"g": (codes, 1)}, lambda f: None, lambda: False)
    mean = np.asarray(means["g"][:, 0], dtype=float)
    total = mean.sum()
    return {"genes": source.var["gene_symbol"].astype(str).to_numpy(), "mean": mean, "frac": None, "share": mean / total if total > 0 else mean * 0,
            "n": n, "sampled": n > SAMPLE_CELLS, "median_total": None, "median_genes": None, "unit": "mean imputed expression (linear)",
            "missing": len(rows) - found}


def compute(viewer, rows):
    """The group's statistics: {genes, mean, frac (or None), share, n, sampled, median_total, median_genes (or None), unit}. Called in a thread.
    The atlas brains: from the raw counts of the group's cells. A dataset of the user's own: its normalized expression (no raw counts are kept)."""
    n = len(rows)
    sampled = n > SAMPLE_CELLS
    rows = sample(rows)
    own = viewer.own
    if own is not None:
        codes = np.full(viewer.n, -1, np.int64)
        codes[rows] = 0
        mean = np.asarray(own.group_means(codes, 1)[:, 0], dtype=float)
        genes = np.asarray(own.gene_names).astype(str)
        total = mean.sum()
        return {"genes": genes, "mean": mean, "frac": None, "share": mean / total if total > 0 else mean * 0, "n": n, "sampled": sampled,
                "median_total": None, "median_genes": None, "unit": "mean normalized expression"}
    import scipy.sparse as sp
    X = viewer.counts_of_rows(rows)
    X = X.tocsr() if sp.issparse(X) else sp.csr_matrix(np.asarray(X))
    m = len(rows)
    sums = np.asarray(X.sum(axis=0)).ravel().astype(float)
    detected = np.asarray((X > 0).sum(axis=0)).ravel().astype(float)
    per_cell = np.asarray(X.sum(axis=1)).ravel()
    genes_per_cell = np.diff((X > 0).tocsr().indptr)
    total = sums.sum()
    var = viewer.adata.var
    names = var["gene_symbol"] if "gene_symbol" in var.columns else var.index          # (the symbols: the index holds Ensembl ids)
    return {"genes": np.asarray(names).astype(str), "mean": sums / max(m, 1), "frac": detected / max(m, 1),
            "share": sums / total if total > 0 else sums * 0, "n": n, "sampled": sampled,
            "median_total": float(np.median(per_cell)) if m else None, "median_genes": float(np.median(genes_per_cell)) if m else None,
            "unit": "mean count per cell"}


class GroupStatsWindow:
    """The window: the group, its cells, and its top genes (as many as the box says), from the panel's genes (raw counts) or the imputed genes, with Copy."""

    def __init__(self, parent, viewer, title, rows, stats):
        self.v, self.rows, self.title_text = viewer, rows, title
        self.stats = {"panel": stats}                  # (the imputed genes' are read when first asked for)
        self.top = top = tk.Toplevel(parent)
        top.title(f"Group statistics: {title}")
        body = ttk.Frame(top, padding=10)
        body.pack(fill=tk.BOTH, expand=True)
        ttk.Label(body, text=title, font=("Segoe UI", 11, "bold"), wraplength=560, justify=tk.LEFT).pack(anchor="w")
        facts = [f"{stats['n']:,} cells" + (f" (described from {SAMPLE_CELLS:,} of them, picked at random)" if stats["sampled"] else "")]
        if stats["median_total"] is not None:
            facts.append(f"Median per cell: {stats['median_total']:,.0f} transcripts, {stats['median_genes']:,.0f} genes detected (panel genes, raw counts)")
        else:
            facts.append("This dataset keeps normalized expression, not raw counts: genes are ranked by their mean normalized expression.")
        ttk.Label(body, text="\n".join(facts), foreground="gray30", wraplength=560, justify=tk.LEFT).pack(anchor="w", pady=(2, 8))
        self.var_source = tk.StringVar(top, "panel")
        if getattr(viewer, "has_imputed", False) and viewer.own is None:
            src = ttk.Frame(body)
            src.pack(anchor="w", pady=(0, 6))
            ttk.Label(src, text="Genes:").pack(side=tk.LEFT, padx=(0, 6))
            for value, text in (("panel", "Panel genes (raw counts)"), ("imputed", "Imputed genes")):
                ttk.Radiobutton(src, text=text, value=value, variable=self.var_source, command=self.source_changed).pack(side=tk.LEFT, padx=(0, 10))
        row = ttk.Frame(body)
        row.pack(anchor="w", pady=(0, 6))
        ttk.Label(row, text="Top").pack(side=tk.LEFT)
        self.var_top = tk.StringVar(top, str(DEFAULT_TOP))
        spin = ttk.Spinbox(row, from_=5, to=500, increment=5, width=5, textvariable=self.var_top, command=self.fill)
        spin.pack(side=tk.LEFT, padx=4)
        spin.bind("<Return>", lambda e: self.fill())
        spin.bind("<FocusOut>", lambda e: self.fill())
        self.var_by = tk.StringVar(top, "")
        ttk.Label(row, textvariable=self.var_by).pack(side=tk.LEFT)
        self.var_note = tk.StringVar(top, "")
        self.note = ttk.Label(body, textvariable=self.var_note, foreground="gray30", wraplength=560, justify=tk.LEFT)
        self.note.pack(anchor="w", pady=(0, 4))
        frame = ttk.Frame(body)
        frame.pack(fill=tk.BOTH, expand=True)
        # (rows as tall as the font needs: the theme's fixed height cut off the tails of g, p, q on a scaled screen; a style of its own, so other tables
        # keep theirs)
        import tkinter.font as tkfont
        style = ttk.Style(top)
        style.configure("GroupStats.Treeview", rowheight=tkfont.nametofont("TkDefaultFont").metrics("linespace") + 10)
        self.tree = ttk.Treeview(frame, show="headings", height=DEFAULT_TOP, style="GroupStats.Treeview")
        sb = ttk.Scrollbar(frame, orient=tk.VERTICAL, command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        sb.pack(side=tk.RIGHT, fill=tk.Y)
        self.tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        buttons = ttk.Frame(body)
        buttons.pack(anchor="e", pady=(8, 0))
        self.copy_button = ttk.Button(buttons, text="Copy table", command=self.copy)
        self.copy_button.pack(side=tk.LEFT)
        ttk.Button(buttons, text="Close", command=top.destroy).pack(side=tk.LEFT, padx=(6, 0))
        top.bind("<Escape>", lambda e: top.destroy())
        self.shown = None
        self.show_source("panel")

    def current(self):
        return self.stats.get(self.shown)

    def show_source(self, source):
        """Show the table of `source` ("panel" or "imputed"), whose statistics are known: its columns, and the genes."""
        self.shown = source
        s = self.stats[source]
        counts = s["frac"] is not None
        self.var_by.set("genes by " + ("raw counts" if counts else "mean imputed expression" if source == "imputed" else "normalized expression"))
        self.columns = [("rank", "#", 40, "e"), ("gene", "Gene", 100, "w"), ("mean", s["unit"][:1].upper() + s["unit"][1:], 120, "e")]
        if counts:
            self.columns.append(("frac", "% cells with ≥ 1 count", 140, "e"))
        self.columns.append(("share", "% of group's " + ("transcripts" if counts else "expression"), 150, "e"))
        self.tree.configure(columns=[c[0] for c in self.columns])
        import tkinter.font as tkfont
        head = tkfont.nametofont("TkHeadingFont")
        for key, text, width, anchor in self.columns:            # (each column as wide as its heading: the whole of it is read; and they can be dragged)
            self.tree.heading(key, text=text)
            self.tree.column(key, width=max(width, head.measure(text) + 24), minwidth=40, anchor=anchor, stretch=key != "rank")
        note = ""
        if source == "imputed":
            note = ("Imputed values: log2 of 10x counts per million (≈ CPM + 1) of similar 10x cells, made linear (2^v − 1) and averaged over the group's cells; "
                    "the shares are of their sum over all 8,460 imputed genes.")
            if s.get("missing"):
                note += f" {s['missing']:,} of the cells are not in the imputed file."
        self.var_note.set(note)
        self.fill()
        self.top.geometry("")                         # (the window takes the size of the new columns: none is cut off at its right edge)

    def source_changed(self):
        """Panel genes / Imputed genes: the imputed ones are read the first time (the imputed genes are loaded first if they are not)."""
        source = self.var_source.get()
        if source in self.stats:
            self.show_source(source)
            return
        v = self.v
        if v.imputed_state.get("adata") is None:
            ok = bool(v.ensure_imputed(v.imputed_state, v.abc_cache)) if getattr(v, "ensure_imputed", None) else False
            if not ok:
                self.var_source.set(self.shown)
                return

        def done(res):
            if not self.top.winfo_exists():
                return
            self.top.config(cursor="")
            if isinstance(res, BaseException):
                self.var_note.set(f"Could not read the imputed genes: {res}")
                self.var_source.set(self.shown)
                return
            self.stats["imputed"] = res
            if self.var_source.get() == "imputed":
                self.show_source("imputed")

        self.top.config(cursor="watch")
        self.var_note.set("Reading the imputed genes of these cells (all 8,460 genes, from the parts of the imputed file that hold them: "
                          "some seconds to a few minutes)...")
        if not v.job(f"Reading the imputed genes of {self.title_text}...", lambda: compute_imputed(v, self.rows), done):
            self.top.config(cursor="")
            self.var_note.set("The viewer is busy reading something: try again in a moment.")
            self.var_source.set(self.shown)

    def top_n(self):
        try:
            return max(1, min(int(self.var_top.get()), len(self.current()["genes"])))
        except ValueError:
            return DEFAULT_TOP

    def table(self):
        """The rows shown: (rank, gene, mean, fraction or None, share), the most abundant first."""
        s = self.current()
        order = np.argsort(-s["mean"], kind="stable")[:self.top_n()]
        return [(k + 1, s["genes"][i], s["mean"][i], None if s["frac"] is None else s["frac"][i], s["share"][i]) for k, i in enumerate(order)]

    def fill(self):
        self.tree.delete(*self.tree.get_children())
        for rank, gene, mean, frac, share in self.table():
            values = [rank, gene, f"{mean:,.2f}"] + ([f"{100 * frac:.1f}%"] if frac is not None else []) + [f"{100 * share:.2f}%"]
            self.tree.insert("", tk.END, values=values)
        self.tree.configure(height=min(self.top_n(), 30))

    def copy(self):
        """The table with a tab between its columns (pasted into a spreadsheet, they stay columns)."""
        lines = ["\t".join(c[1] for c in self.columns)]
        for rank, gene, mean, frac, share in self.table():
            lines.append("\t".join([str(rank), gene, f"{mean:.4g}"] + ([f"{100 * frac:.2f}"] if frac is not None else []) + [f"{100 * share:.3f}"]))
        self.top.clipboard_clear()
        self.top.clipboard_append("\n".join(lines))
        self.copy_button.configure(text="Copied")
        self.top.after(1500, lambda: self.copy_button.winfo_exists() and self.copy_button.configure(text="Copy table"))


def show(viewer, level, label, parent=None):
    """Work out the group's statistics (in the background) and open their window. Returns False if the viewer is busy with something else."""
    rows = group_rows(viewer, level, label)
    name = f"{viewer.level_names.get(level, level)} {str(label).strip()}"
    if not len(rows):
        viewer.var_status.set(f"No cell of {name} in this run.")
        return True

    def done(res):
        if isinstance(res, BaseException):
            viewer.var_status.set(f"Could not work out the statistics of {name}: {res}")
            return
        viewer.var_status.set("")
        GroupStatsWindow(parent or viewer.root, viewer, name, rows, res)

    return viewer.job(f"Working out the statistics of {name} ({len(rows):,} cells)...", lambda: compute(viewer, rows), done)

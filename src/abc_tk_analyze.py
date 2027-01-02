"""The UMAP viewer's Analyze window, with a tab for each analysis. It starts from what the viewer has (the group numbers, the genes, the level,
the gene source), and then goes its own way.

Expression: plots the second gene against the first, for the cells of some groups, per cell or per group; or the top groups of one gene, or of two
(ranked by the product), as a bar graph or violin plots.
Selectivity: one dot for each gene, at its mean in one group (x) and the ratio of that to the highest mean among the largest other groups (y)."""
import functools
from pathlib import Path
import hashlib
import re
import textwrap
import threading
import types
import time
import tkinter as tk
from tkinter import ttk

import numpy as np
import pandas as pd
from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg, NavigationToolbar2Tk
from matplotlib.figure import Figure

import ast
import abc_core as core
from abc_tk_umap import rank_color, plural_name
from abc_tk_umap_export import hexcolor
from modal_window import hold_input

MAX_LABELED_GROUPS = 2000        # a per-group plot names its points up to this many groups (a supertype plot has about 1,200; the 5,000+ clusters are left unnamed)
LARGEST_GROUP_AREA = 700.0       # a per-group plot: the marker area (points squared) of the group with the most cells; the others by the square root of
                                 # their cell count (by the count itself, one group of 100,000 cells left most of the others at the smallest size)
SMALLEST_AREA = 3.0              # (so that a tiny group is still a dot)
LABEL_DARKEN = 0.6               # the group numbers beside the dots: the circle's color times this
LABEL_FONT_SIZE = 8              # the group numbers beside the dots: the same for every group
DENSITY_BINS = 160               # the grid the density shading counts the cells on
HOVER_PX = 9                     # a per-cell plot: how close (pixels) the pointer must be to a cell
DEFAULT_OTHER_GROUPS = 5         # the slider starts on this many of the other groups (while it has not been moved)
MIN_PLOTTED_GROUP_CELLS = 10      # a Per group plot can leave out the groups with fewer cells than this
MIN_GROUP_CELLS = 20             # Selectivity ignores groups with fewer cells (their means are too noisy to be the highest of the others)
SELECTIVITY_FLOOR = 0.01         # added to a gene's mean in the group and in the other groups before the ratio, so that "none anywhere else" is finite
IMPUTED_BLOCK_GENES = 20         # the imputed file is read this many genes at a time
MARK_COLOR = "#d62728"           # the genes typed in the Selectivity tab
LABEL_RATIO = 5.0                # a Selectivity plot names every gene whose ratio (y) is above this
EXPRESSION_DOT_AREA = {False: 4.0, True: 1.5}      # the dots of a per-cell plot (marker area, points squared), for panel genes and for imputed ones
SELECTIVITY_DOT_AREA = {False: 16.0, True: 5.0}    # ... and of a Selectivity plot (500 panel genes, but 8,000 imputed ones)
DEFAULT_RADIUS_MM = 1.0          # Selectivity, "Radius from centroid": the radius the box starts with
MIN_SIDE_FRACTION = 0.1          # ... a group has a centroid on each side of the brain that holds at least this share of its cells
LISTED_GROUPS_LINES = 4          # Selectivity: the height of the box that lists the groups within the radius (it scrolls)
MAX_LEGEND_GROUPS = 15           # a per-cell plot has a legend up to this many groups
POINT_ALPHA = 0.5
HIST_BINS = 40                   # Expression, histogram curves: the bins to begin with (whole counts: bins of whole counts, at most about this many)
TOP_GROUPS = 10                  # Expression, bar graph or violin plot: how many groups (the highest) it shows, to begin with
PAIR_COLORS = ("#d62728", "#1f77b4")   # ... with two genes: each gene's bars or violins (with one, they have the groups' colors)
GROUP_TIP_WRAP_PX = 700          # a group's tip (the pointer on a group's dot, bar or violin) wraps its lines only past this width (pixels)
SIDE_WIDTH = 325                 # the width of the controls' pane (pixels; a scroll bar is added at its right when they are taller than the window)
MIN_VIOLIN_WIDTH = 0.2           # ... violin widths following the cell counts: the narrowest, as a share of the widest
VIOLIN_MAX_CELLS = 50000         # ... a violin's shape is worked out from at most this many of the group's cells (chosen at random, the same each time)


def split_entries(text):
    """The entries of a box: separated by commas. A piece made only of numbers may hold several, separated by spaces ('12 15')."""
    out = []
    for piece in re.split(r"[,;]", text or ""):
        piece = piece.strip()
        if not piece:
            continue
        out.extend(piece.split() if re.fullmatch(r"[\d\s]+", piece) else [piece])
    return out


def match_groups(entries, uniques):
    """(the indexes into `uniques` of the groups the entries name, in the order given; the entries that name none). An entry is a group's number
    ('12') or its name ('Glut', 'IT-ET Glut'), whatever the case."""
    labels = [str(u) for u in uniques]
    names = [re.sub(r"^\s*\d+\s*", "", s).casefold() for s in labels]
    ids = core.extract_leading_numeric_id(pd.Series(labels)).to_numpy()
    chosen, bad = [], []
    for e in entries:
        if e.isdigit():
            hit = np.flatnonzero(ids == float(e))
        else:
            hit = np.array([i for i, (s, n) in enumerate(zip(labels, names)) if e.casefold() in (s.casefold(), n)], dtype=int)
        if len(hit) == 0:
            bad.append(e)
        chosen.extend(int(i) for i in hit if int(i) not in chosen)
    return chosen, bad


def plural(name):
    return plural_name(name)


def darker(color, factor=LABEL_DARKEN):
    """The circle's color, darkened so that the number beside it can be read (a pale circle would give a pale number)."""
    from matplotlib.colors import to_hex, to_rgb
    return to_hex(tuple(v * factor for v in to_rgb(color)))


def jittered(values, imputed, scale, rng):
    """Counts are whole numbers, so cells with the same count are on top of each other in a plot. Each is spread over the stretch of the axis its
    count stands for: a count c over c - 0.5 to c + 0.5 (from 0 for none), on the plotted scale. Imputed values are continuous: left as they are."""
    if imputed or not len(values):
        return values
    c = np.rint(np.exp2(values) - 1.0 if scale == "log" else values)
    low, high = np.maximum(c - 0.5, 0.0), c + 0.5
    if scale == "log":
        low, high = core.log2p1(low), core.log2p1(high)
    return low + (high - low) * rng.random(len(values))


def clamp_limits(lim, home, scale):
    """`lim` (low, high) held inside `home`: no wider than it, and moved back in if it has gone out. None if it already is. On a log axis the
    comparison is of the logarithms."""
    flip = lim[0] > lim[1]
    a, b = (lim[1], lim[0]) if flip else (lim[0], lim[1])
    ha, hb = (home[1], home[0]) if home[0] > home[1] else (home[0], home[1])
    if scale == "log":
        if min(a, ha) <= 0:
            return None
        a, b, ha, hb = np.log10(a), np.log10(b), np.log10(ha), np.log10(hb)
    tolerance = 1e-9 * max(hb - ha, 1e-12)
    span = min(b - a, hb - ha)
    na = min(max(a, ha), hb - span)
    nb = na + span
    if abs(na - a) <= tolerance and abs(nb - b) <= tolerance:
        return None
    if scale == "log":
        na, nb = 10 ** na, 10 ** nb
    return (nb, na) if flip else (na, nb)


def both_scales(value, scale):
    """A plotted value in both units, as text: 'linear 3, log2(1 + x) 2'. `scale` is the one it is plotted in ('log' values are log2(1 + x))."""
    if scale == "log":
        log, linear = float(value), float(np.exp2(value) - 1.0)
    else:
        linear, log = float(value), float(np.log2(1.0 + value))
    text = f"{round(linear):d}" if abs(linear - round(linear)) < 1e-6 and abs(linear) < 1e6 else f"{linear:.3g}"
    return f"linear {text}, log2(1 + x) {log:.3g}"


def local_density(x, y, bins=DENSITY_BINS):
    """For each point, how many points share its cell of a bins x bins grid over the points."""
    h, xe, ye = np.histogram2d(x, y, bins=bins)
    ix = np.clip(np.searchsorted(xe, x, side="right") - 1, 0, bins - 1)
    iy = np.clip(np.searchsorted(ye, y, side="right") - 1, 0, bins - 1)
    return h[ix, iy]


def group_value(values, scale, average):
    """One group's value from its cells' `values` (in `scale`: 'log' values are log2(1 + x)), in the same scale. average "mean": the mean
    of the linear values; "logmean": the mean of log2(1 + x), turned back (2**m - 1). Either way the scale only stretches the axis."""
    lin = np.exp2(values) - 1.0 if scale == "log" else np.asarray(values, dtype=float)
    m = float(np.mean(lin)) if average == "mean" else float(np.exp2(np.mean(core.log2p1(lin))) - 1.0)
    return float(core.log2p1(m)) if scale == "log" else m


def units(imputed, scale, own=None):
    """An axis's units. The imputed genes are stored as about log2(1 + CPM) (counts per million of the cell's transcripts, as sequenced: 10,000 CPM is 1% of
    them), so on the linear scale they are about CPM; the panel genes are the cell's puncta (raw counts)."""
    if imputed:
        return "imputed, log2(1 + CPM)" if scale == "log" else "imputed, ≈CPM"
    if own is not None and not (own.kind == "counts" and own.normalization == "none"):
        return "log2(1 + normalized)" if scale == "log" else "normalized expression"
    return "log2(1 + counts)" if scale == "log" else "counts"


def other_groups_used(slider, n_others):
    """How many of the other groups Selectivity compares with, from the slider (0 to 100): the middle (50) is the largest half of them, the left end
    only the largest, the right end all of them."""
    half = max(int(round(n_others / 2)), 1)
    if slider <= 50:
        k = 1 + (slider / 50.0) * (half - 1)
    else:
        k = half + ((slider - 50.0) / 50.0) * (n_others - half)
    return int(min(max(int(round(k)), 1), n_others))


def slider_for_groups(k, n_others):
    """The slider position (0 to 100) at which other_groups_used gives `k` (or the most there are) of `n_others` groups."""
    k = min(max(int(k), 1), max(n_others, 1))
    half = max(int(round(n_others / 2)), 1)
    if k <= half:
        position = 0.0 if half <= 1 else (k - 1) / (half - 1) * 50.0
    else:
        position = 50.0 + (k - half) / max(n_others - half, 1) * 50.0
    for nudge in (0.0, 0.01, -0.01, 0.1, -0.1, 0.5, -0.5):                     # (rounding: the nearest position that really gives k)
        if other_groups_used(position + nudge, n_others) == k:
            return min(max(position + nudge, 0.0), 100.0)
    return min(max(position, 0.0), 100.0)


def shows_working(method):
    """For a method of the window that reads or draws a plot (Analyze, Log / Linear, a box ticked): the Working... note is on the graph from the
    start until nothing is being read or drawn any more (check_working)."""
    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        self.show_working()
        try:
            return method(self, *args, **kwargs)
        finally:
            self.top.after(50, self.check_working)
    return wrapper


def in_view(tab):
    """For a method that draws one tab's plot: it draws in that tab's graph (see AnalyzeWindow.make_view), also while another tab shows."""
    def decorate(method):
        @functools.wraps(method)
        def wrapper(self, *args, **kwargs):
            if getattr(self, "view_tab", tab) == tab:
                return method(self, *args, **kwargs)
            shown = self.view_tab
            self.save_view()
            self.load_view(tab)
            try:
                return method(self, *args, **kwargs)
            finally:
                self.save_view()
                self.load_view(shown)
        return wrapper
    return decorate


# ---- arithmetic on genes (the In vs out tab's box): "Sox2, Sox14, Sox2*Sox14"

EXPR_FUNCS = {"log2": np.log2, "log10": np.log10, "log": np.log, "ln": np.log, "exp": np.exp, "sqrt": np.sqrt, "abs": np.abs,
              "min": np.minimum, "max": np.maximum}
EXPR_OPS = {ast.Add: np.add, ast.Sub: np.subtract, ast.Mult: np.multiply, ast.Div: np.divide, ast.Pow: np.power}
_EXPR_TOKEN = re.compile(r'"[^"]*"|\'[^\']*\'|(?<![\w.])[A-Za-z_][\w.]*')


def split_entries(text):
    """The comma-separated entries of a gene box, stripped (a comma inside parentheses or quotes, as in max(Sox2, Sox14), does not split)."""
    entries, depth, quote, start = [], 0, None, 0
    text = text or ""
    for i, ch in enumerate(text):
        if quote:
            quote = None if ch == quote else quote
        elif ch in "\"'":
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(depth - 1, 0)
        elif ch == "," and depth == 0:
            entries.append(text[start:i])
            start = i + 1
    entries.append(text[start:])
    return [e.strip() for e in entries if e.strip()]


def is_plain_gene(entry):
    """An entry that may be one gene's name as it is (H2-K1, 4930xxx), with no operator but maybe a hyphen."""
    return re.fullmatch(r"[^\s+*/()^,\"\']+", entry) is not None and re.fullmatch(r"[\d.]+(e[-+]?\d+)?", entry, re.I) is None


def parse_expression(entry):
    """An entry of arithmetic on genes: + - * / ** (or ^), numbers, parentheses and log2 log10 ln exp sqrt abs min max. Names are genes (in
    quotes for a name with a hyphen or that starts with a digit: "H2-K1" * Sox2). Returns (the gene names as typed, evaluate): evaluate(get) is
    the result in each cell, get(name) a gene's values. ValueError: not arithmetic this understands."""
    names = []

    def name_of(m):
        tok = m.group(0)
        if tok[0] in "\"'":
            tok = tok[1:-1].strip()
        elif tok in EXPR_FUNCS and entry[m.end():].lstrip().startswith("("):
            return tok
        if not tok:
            raise ValueError("an empty name in quotes")
        if tok not in names:
            names.append(tok)
        return f"_g{names.index(tok)}"

    code = _EXPR_TOKEN.sub(name_of, entry).replace("^", "**")
    try:
        tree = ast.parse(code, mode="eval").body
    except SyntaxError:
        raise ValueError("not arithmetic on genes (put a name with a hyphen in quotes, or spaces around a minus)") from None

    def check(node):
        if isinstance(node, ast.BinOp) and type(node.op) in EXPR_OPS:
            check(node.left), check(node.right)
        elif isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
            check(node.operand)
        elif isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
            pass
        elif isinstance(node, ast.Name) and re.fullmatch(r"_g\d+", node.id):
            pass
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in EXPR_FUNCS and not node.keywords and node.args:
            if node.func.id in ("min", "max"):
                if len(node.args) < 2:
                    raise ValueError(f"{node.func.id}( ) needs two or more values")
            elif len(node.args) != 1:
                raise ValueError(f"{node.func.id}( ) takes one value")
            for a in node.args:
                check(a)
        else:
            raise ValueError("only + - * / ** (or ^), numbers, parentheses and " + " ".join(EXPR_FUNCS) + " can be used")

    check(tree)

    def evaluate(get):
        def ev(node):
            if isinstance(node, ast.BinOp):
                return EXPR_OPS[type(node.op)](ev(node.left), ev(node.right))
            if isinstance(node, ast.UnaryOp):
                return -ev(node.operand) if isinstance(node.op, ast.USub) else ev(node.operand)
            if isinstance(node, ast.Constant):
                return float(node.value)
            if isinstance(node, ast.Name):
                return np.asarray(get(names[int(node.id[2:])]), dtype=float)
            args = [ev(a) for a in node.args]
            if node.func.id in ("min", "max"):
                return functools.reduce(EXPR_FUNCS[node.func.id], args)
            return EXPR_FUNCS[node.func.id](args[0])
        with np.errstate(all="ignore"):
            out = np.asarray(ev(tree), dtype=float)
        return np.where(np.isfinite(out), out, np.nan)

    return names, evaluate


def target_list(target):
    """The group (or groups, combined) Selectivity looks at, as a list of indexes: `target` may be one index, a list of them, or None."""
    if target is None:
        return []
    return [int(t) for t in np.atleast_1d(target)]


def other_groups(counts, target, min_cells=MIN_GROUP_CELLS):
    """The groups (indexes) other than `target` (one group or several) that have at least `min_cells` cells, largest first (the order Selectivity takes them in)."""
    own = set(target_list(target))
    return [int(g) for g in np.argsort(-counts, kind="stable") if int(g) not in own and counts[g] >= min_cells]


def other_group_sizes(counts, target, min_cells=MIN_GROUP_CELLS):
    """The cell counts of other_groups, in the same order."""
    return [int(counts[g]) for g in other_groups(counts, target, min_cells)]


def group_number(name):
    """The number a group's name begins with ('123 Name' -> '123'), or the whole name where it has none."""
    name = str(name).strip()
    m = re.match(r"\d+", name)
    return m[0] if m else name


def groups_note(numbers, k):
    """The list of the groups within the radius, largest first: the `k` compared with, then the rest."""
    parts = (("Used", numbers[:k]), ("Not used", numbers[k:]))
    return "\n".join(f"{title}: {', '.join(part)}" for title, part in parts if part)


def selectivity_values(means, counts, target, k, floor=SELECTIVITY_FLOOR, min_cells=MIN_GROUP_CELLS):
    """(x, y, how many other groups were used) for every gene: x is the gene's mean in the `target` group, y the ratio of that to the highest
    mean among the `k` largest other groups with at least `min_cells` cells (`floor` is added to both, so that a gene the others do not express at
    all has a large ratio, not an infinite one). `means`: genes x groups; `counts`: the cells of each group."""
    own = target_list(target)
    others = other_groups(counts, own, min_cells)[:k]
    if len(own) == 1:
        x = means[:, own[0]].astype(float)
    else:                                                     # several groups, combined: the mean of all their cells (each group's mean weighted by its cells)
        weights = counts[own].astype(float)
        x = (means[:, own].astype(float) * weights).sum(axis=1) / max(weights.sum(), 1.0)
    top = means[:, others].max(axis=1).astype(float) if others else np.zeros(len(x))
    return x, (x + floor) / (top + floor), len(others)


def radius_scope(xyz, in_target, radius, midline=None, min_side=MIN_SIDE_FRACTION):
    """The cells Selectivity's "Radius from centroid" compares: (which cells: those of the group, and every other cell within `radius` of
    the group's centroid; the centroids), or (None, []) if no cell of the group has a position. `xyz`: cells x 3 (mm; x is left to right);
    `in_target`: which cells are the group's. With a `midline` (the x of the middle of the brain) a group on both sides has a centroid on
    each side, not one between them, where the group is not: a side counts if it holds at least `min_side` of the group's cells."""
    known = np.isfinite(xyz).all(axis=1)
    own = in_target & known
    if not own.any():
        return None, []
    sides = [own]
    if midline is not None:
        left = own & (xyz[:, 0] < midline)
        halves = [h for h in (left, own & ~left) if h.sum() >= max(min_side * own.sum(), 1)]
        if len(halves) == 2:
            sides = halves
    centroids = [xyz[h].mean(axis=0) for h in sides]
    near = np.zeros(len(xyz), dtype=bool)
    for c in centroids:
        near[known] |= np.linalg.norm(xyz[known] - c, axis=1) <= radius
    return in_target | near, centroids


def group_means_panel(counts_matrix, codes, n_groups):
    """The mean raw count of every gene in every group, as a genes x groups array, from the run's cells x genes counts."""
    import scipy.sparse as sp
    ok = np.flatnonzero(codes >= 0)
    indicator = sp.csr_matrix((np.ones(len(ok)), (ok, codes[ok])), shape=(len(codes), n_groups))
    sums = indicator.T @ counts_matrix                        # groups x genes
    sums = sums.toarray() if hasattr(sums, "toarray") else np.asarray(sums)
    n = np.bincount(codes[ok], minlength=n_groups).astype(float)
    return (sums / np.maximum(n, 1.0)[:, None]).T.astype(np.float32)


def group_means_imputed(path, positions, level_codes, progress, cancelled, block_genes=IMPUTED_BLOCK_GENES, gene_limit=None, workers=None):
    """The mean linear expression (2**v - 1 of the stored log2 values) of every gene of the imputed file in every group, at every group type
    at once: {level: genes x groups}, or None if cancelled. `positions`: each run cell's row in the file (-1: not in it); `level_codes`:
    {level: (the group of each run cell, how many groups)}.
    The file is stored in blocks of 50,000 cells by 5 genes, and reading (decompressing) is what takes the time, so only the blocks that hold run cells are
    read, a block of genes at a time, once for all the group types. Done by several helper processes when it can be (see group_means_parallel: a read of every
    cell of the atlas takes many minutes on one core), else here. `gene_limit`: only the first genes (for tests); `workers`: how many helpers (1: none)."""
    import imputed_means_worker as reader
    levels = list(level_codes)
    codes_list = [level_codes[k][0] for k in levels]
    n_groups_list = [level_codes[k][1] for k in levels]
    n_workers = workers if workers is not None else parallel_workers()
    sums = False                                                 # (False: not read yet, or the helpers failed; None: cancelled)
    if n_workers > 1:
        try:
            sums = group_sums_parallel(path, positions, codes_list, n_groups_list, progress, cancelled, block_genes, gene_limit, n_workers)
        except Exception as e:
            print(f"The parallel read of the imputed genes failed ({e}); reading them in this process instead.", flush=True)
            sums = False
        if sums is None:
            return None                                          # (cancelled)
    if sums is False:                                            # (one process: this one)
        import h5py
        with h5py.File(path, "r") as f:
            n_genes = f["X"].shape[1] if gene_limit is None else min(gene_limit, f["X"].shape[1])
        prepared = reader.prepare(positions, codes_list, n_groups_list)
        sums = np.zeros((prepared[4], n_genes), np.float32)

        def sink(g0, g1, acc):
            sums[:, g0:g1] = acc

        if not reader.read_blocks(path, prepared, reader.gene_block_list(n_genes, block_genes), sink, lambda done, of: progress(done / of), cancelled):
            return None
    valid = np.flatnonzero(positions >= 0)
    n_cells = np.concatenate([np.bincount(c[valid][c[valid] >= 0], minlength=n) for c, n in zip(codes_list, n_groups_list)]).astype(np.float32)
    means = (sums / np.maximum(n_cells, 1.0)[:, None]).T.astype(np.float32)           # genes x all the groups
    out, at = {}, 0
    for k, n in zip(levels, n_groups_list):
        out[k] = np.ascontiguousarray(means[:, at:at + n])
        at += n
    return out


def parallel_workers():
    """How many helper processes the read of the imputed file uses: a few fewer than the cores (the window and the rest of the PC keep some), at most 8 (the disk is
    shared); 1 (none) when this is a packaged program (it cannot run a script as a helper) or the helper script is missing."""
    import os
    import sys
    if getattr(sys, "frozen", False) or not Path(__file__).with_name("imputed_means_worker.py").exists():
        return 1
    return max(1, min(8, (os.cpu_count() or 2) - 2))


def group_sums_parallel(path, positions, codes_list, n_groups_list, progress, cancelled, block_genes, gene_limit, n_workers):
    """The sums of the linear expression of each gene in each group (groups x genes), read by `n_workers` helper processes (imputed_means_worker.py), each doing
    every Nth block of genes and writing its sums into one shared file; progress(fraction) as they go. None if cancelled; raises if a helper fails (the caller
    then reads in this process)."""
    import shutil
    import subprocess
    import sys
    import tempfile
    import h5py
    with h5py.File(path, "r") as f:
        n_genes = f["X"].shape[1] if gene_limit is None else min(gene_limit, f["X"].shape[1])
    n_blocks = len(range(0, n_genes, block_genes))
    n_workers = max(1, min(n_workers, n_blocks))
    total = int(sum(n_groups_list))
    folder = Path(tempfile.mkdtemp(prefix="abc_imputed_means_"))
    processes = []
    try:
        job = {"path": np.asarray(str(path)), "n_groups": np.asarray(n_groups_list, np.int64), "positions": np.asarray(positions, np.int64),
               "block_genes": np.asarray(block_genes)}
        for i, codes in enumerate(codes_list):
            job[f"codes_{i}"] = np.asarray(codes, np.int32)
        np.savez(folder / "job.npz", **job)
        sums_path = folder / "sums.npy"
        mm = np.lib.format.open_memmap(sums_path, mode="w+", dtype=np.float32, shape=(total, n_genes))
        del mm
        flags = 0x08000000 | 0x00004000 if sys.platform == "win32" else 0         # (no console window, and below normal priority: the window stays responsive)
        script = str(Path(__file__).with_name("imputed_means_worker.py"))
        for k in range(n_workers):
            err = open(folder / f"err_{k}.txt", "w")
            processes.append((subprocess.Popen([sys.executable, script, str(folder / "job.npz"), str(sums_path), str(k), str(n_workers), str(folder / f"progress_{k}.txt")],
                                               stdout=subprocess.DEVNULL, stderr=err, creationflags=flags), err))
        while True:
            if cancelled():
                return None
            done = 0
            for k in range(n_workers):
                try:
                    done += int((folder / f"progress_{k}.txt").read_text() or 0)
                except (OSError, ValueError):
                    pass
            progress(min(done / n_blocks, 0.999))
            codes = [p.poll() for p, _e in processes]
            if any(c not in (None, 0) for c in codes):
                for _p, e in processes:
                    e.flush()
                message = next((t for t in ((folder / f"err_{k}.txt").read_text().strip() for k in range(n_workers)) if t), "a helper process stopped")
                raise RuntimeError(message.splitlines()[-1][:200])
            if all(c == 0 for c in codes):
                break
            time.sleep(0.3)
        progress(1.0)
        return np.array(np.load(sums_path, mmap_mode="r"))
    finally:
        for p, e in processes:
            if p.poll() is None:
                p.kill()
            p.wait()
            e.close()
        for _ in range(25):                                      # (a killed helper lets go of its files a moment later)
            shutil.rmtree(folder, ignore_errors=True)
            if not folder.exists():
                break
            time.sleep(0.2)


def save_means(path, data):
    """Keep the means of every gene in every group (at every group type) for the next time this run is analyzed."""
    arrays = {"names": np.asarray(data["names"], dtype=str)}
    for level, d in data["levels"].items():
        arrays[f"means__{level}"] = d["means"]
        arrays[f"uniques__{level}"] = np.asarray(d["uniques"], dtype=str)
        arrays[f"counts__{level}"] = np.asarray(d["counts"])
    try:
        np.savez(path, **arrays)
    except Exception as e:
        print(f"Could not save the group means ({e}).", flush=True)


def load_saved_means(path, uniques_of):
    """The means saved by save_means, if there are some and they are for these groups, else None."""
    if not path.exists():
        return None
    try:
        with np.load(path, allow_pickle=False) as z:
            levels = {}
            for level, uniques in uniques_of.items():
                if not np.array_equal(z[f"uniques__{level}"], uniques):
                    return None
                levels[level] = {"means": z[f"means__{level}"], "uniques": uniques, "counts": z[f"counts__{level}"]}
            return {"names": z["names"], "levels": levels}
    except Exception as e:
        print(f"The saved group means could not be read ({e}); they are read again.", flush=True)
        return None


class AnalyzeWindow:
    def __init__(self, viewer):
        self.v = viewer
        self.top = top = tk.Toplevel(viewer.root)
        top.title("Analyze")
        top.protocol("WM_DELETE_WINDOW", self.hide)         # (closed, it is only hidden: opened again, it has its settings and graph as they were)
        height = min(1020, top.winfo_screenheight() - 90)
        width = min(height - 61 + 316, top.winfo_screenwidth() - 40)      # (the graph's pane, right of the 300 px of controls and under the toolbar, is a square)
        top.geometry(f"{width}x{height}")
        top.minsize(900, 600)
        body = ttk.Frame(top, padding=8)
        body.pack(fill=tk.BOTH, expand=True)
        # the controls, in a pane that scrolls when they are taller than the window (a scroll bar then shows at its right)
        holder = ttk.Frame(body)
        holder.pack(side=tk.LEFT, fill=tk.Y, padx=(0, 10))
        self.side_canvas = tk.Canvas(holder, width=SIDE_WIDTH, highlightthickness=0, bd=0,
                                     background=ttk.Style(top).lookup("TFrame", "background") or top.cget("background"))
        self.side_scroll = ttk.Scrollbar(holder, orient=tk.VERTICAL, command=self.side_canvas.yview)
        self.side_canvas.configure(yscrollcommand=self.side_scroll.set)
        self.side_canvas.pack(side=tk.LEFT, fill=tk.Y)
        side = ttk.Frame(self.side_canvas)
        self.side = side
        self.side_canvas.create_window((0, 0), window=side, anchor="nw", width=SIDE_WIDTH)
        side.bind("<Configure>", lambda ev: self.side_fit(), add="+")
        self.side_canvas.bind("<Configure>", lambda ev: self.side_fit(), add="+")

        # what both tabs use: the group type, the kind of plot, and where the genes come from
        box = ttk.LabelFrame(side, text="Group type", padding=6)
        box.pack(fill=tk.X)
        self.level_keys = [k for k in viewer.level_names if k in viewer.levels]
        self.var_level = tk.StringVar(top, self.v.level_names[viewer.level] if viewer.level in self.level_keys else self.v.level_names[self.level_keys[0]])
        combo = ttk.Combobox(box, textvariable=self.var_level, values=[self.v.level_names[k] for k in self.level_keys], state="readonly")
        combo.pack(fill=tk.X)
        combo.bind("<<ComboboxSelected>>", lambda ev: self.level_changed())

        self.var_per = tk.StringVar(top, "group")                 # (the Expression tab's plot: "cell", "group" (scatters), "bar" or "violin")
        self.var_exclude_small = tk.BooleanVar(top, True)
        self.var_jitter = tk.BooleanVar(top, True)
        self.var_density = tk.BooleanVar(top, False)
        self.var_average = tk.StringVar(top, "mean")               # (Per group: "mean" of the cells' values, or "logmean", the mean of their log2(1 + x))

        # where each tab's genes come from: Expression starts as the viewer's colouring is, Selectivity on the imputed genes (a dataset of the user's own
        # has none)
        can_impute = viewer.has_imputed
        self.var_source = {"expression": tk.StringVar(top, "imputed" if can_impute and viewer.imputed_now() else "panel"),
                           "selectivity": tk.StringVar(top, "imputed" if can_impute else "panel")}
        self.source_shown = {tab: var.get() for tab, var in self.var_source.items()}

        self.var_scale = tk.StringVar(top, "linear")                       # (always linear to begin with; changing it here leaves the viewer's alone)

        # the two analyses, a tab each (the tab control is as tall as the taller of them, so nothing below it moves)
        outline = tk.Frame(side, highlightthickness=1, highlightbackground="#7f7f7f", highlightcolor="#7f7f7f", bd=0)      # (a line round the tab control, to see where it is)
        outline.pack(fill=tk.X, pady=(8, 0))
        style = ttk.Style(top)
        style.layout("TwoRows.TNotebook.Tab", [])                    # (the notebook's own tabs are not drawn: the buttons above stand for them, in two rows)
        style.configure("TwoRows.TNotebook", tabmargins=0)
        style.configure("Tab.Toolbutton", anchor="center", padding=(4, 3))
        self.tab_bar = ttk.Frame(outline)
        self.tab_bar.pack(fill=tk.X, padx=3, pady=(3, 0))
        self.tab_bar.columnconfigure((0, 1), weight=1, uniform="tabs")
        self.var_tab = tk.IntVar(top, 0)
        self.tab_buttons = []
        self.tabs = ttk.Notebook(outline, style="TwoRows.TNotebook")
        self.tabs.pack(fill=tk.X, padx=1, pady=1)
        self.tabs.bind("<<NotebookTabChanged>>", lambda ev: self.var_tab.set(max(self.tab_index(), 0)), add="+")
        page = ttk.Frame(self.tabs, padding=6)
        self.tabs.add(page, text="Expression")
        self.add_tab_button(len(self.tab_buttons), "Expression")
        self.source_radios(page, "expression")
        ttk.Label(page, text="Genes, separated by commas: the first is plotted along x, the second up y. One gene: its top groups.", foreground="gray30", wraplength=285).pack(anchor="w")
        self.var_genes = tk.StringVar(top, viewer.var_gene.get())
        self.genes_entry = ttk.Entry(page, textvariable=self.var_genes)
        self.genes_entry.pack(fill=tk.X, pady=(2, 0))
        self.var_genes_hint = tk.StringVar(top, "")
        self.genes_hint = ttk.Label(page, textvariable=self.var_genes_hint, foreground="#b3261e", wraplength=285, justify=tk.LEFT)     # (under the box, where it is seen; the status is at the foot of the window)
        self.var_main_only = tk.BooleanVar(top, False)
        self.chk_main_only = ttk.Checkbutton(page, text="Only the groups in the"+chr(10)+"main window", variable=self.var_main_only, command=self.update_labels)
        self.chk_main_only.pack(anchor="w", pady=(8, 0))
        self.var_cells_of = tk.StringVar(top, "")
        self.cells_of_label = ttk.Label(page, textvariable=self.var_cells_of, foreground="gray30", wraplength=285, justify=tk.LEFT)
        self.cells_of_label.pack(anchor="w")
        # (the scale, and the two boxes about the dots of the Expression plot: Selectivity has no use for them)
        scale_row = ttk.Frame(page)
        scale_row.pack(anchor="w", pady=(10, 0))
        ttk.Label(scale_row, text="Scale:", foreground="gray30").pack(side=tk.LEFT, padx=(0, 8))
        for value, text in (("linear", "Linear"), ("log", "Log")):
            ttk.Radiobutton(scale_row, text=text, value=value, variable=self.var_scale, command=self.scale_changed).pack(side=tk.LEFT, padx=(0, 12))
        plot_box = ttk.LabelFrame(page, text="Plot", padding=(6, 2))
        plot_box.pack(fill=tk.X, pady=(8, 0))
        self.per_before = None                             # (the scatter chosen before one gene was typed: it comes back with a second gene)
        self.per_radios = [ttk.Radiobutton(plot_box, text=text, value=value, variable=self.var_per, command=self.per_clicked)
                           for value, text in (("cell", "Scatter, per cell"), ("group", "Scatter, per group"))]
        self.rank_radios = [ttk.Radiobutton(plot_box, text=text, value=value, variable=self.var_per, command=self.per_clicked)
                            for value, text in (("bar", "Bar graph of the top groups"), ("violin", "Violin plot of the top groups"),
                                                ("hist", "Histogram curves of the top groups"))]
        for r in self.per_radios + self.rank_radios:
            r.pack(anchor="w")
        # (bars and violins: how many groups, and the violins' widths)
        self.rank_row = ttk.Frame(plot_box)
        top_row = ttk.Frame(self.rank_row)
        top_row.pack(anchor="w")
        ttk.Label(top_row, text="The top").pack(side=tk.LEFT)
        self.var_top_n = tk.StringVar(top, str(TOP_GROUPS))
        self.top_n_entry = ttk.Entry(top_row, textvariable=self.var_top_n, width=4)
        self.top_n_entry.pack(side=tk.LEFT, padx=(4, 4))
        ttk.Label(top_row, text="groups, highest first").pack(side=tk.LEFT)
        self.top_n_entry.bind("<Return>", lambda ev: self.entry_redraw(self.var_top_n, force=True))
        self.top_n_entry.bind("<FocusOut>", lambda ev: self.entry_redraw(self.var_top_n))
        self.var_violin_cells = tk.BooleanVar(top, True)
        self.chk_violin_cells = ttk.Checkbutton(self.rank_row, text="Violin width by number of cells", variable=self.var_violin_cells, command=self.redraw)
        self.chk_violin_cells.pack(anchor="w")
        self.var_horizontal = tk.BooleanVar(top, True)
        self.chk_horizontal = ttk.Checkbutton(self.rank_row, text="Horizontal (the group names read across)", variable=self.var_horizontal, command=self.redraw)
        self.chk_horizontal.pack(anchor="w")
        bins_row = ttk.Frame(self.rank_row)
        bins_row.pack(anchor="w")
        ttk.Label(bins_row, text="Histogram bins:").pack(side=tk.LEFT)
        self.var_hist_bins = tk.StringVar(top, str(HIST_BINS))
        self.hist_bins_entry = ttk.Entry(bins_row, textvariable=self.var_hist_bins, width=5)
        self.hist_bins_entry.pack(side=tk.LEFT, padx=(4, 0))
        self.hist_bins_entry.bind("<Return>", lambda ev: self.entry_redraw(self.var_hist_bins, force=True))
        self.hist_bins_entry.bind("<FocusOut>", lambda ev: self.entry_redraw(self.var_hist_bins))
        weight_row = ttk.Frame(self.rank_row)
        weight_row.pack(anchor="w")
        ttk.Label(weight_row, text="Height:").pack(side=tk.LEFT)
        self.var_hist_weight = tk.StringVar(top, "cells")
        self.hist_weight_radios = [ttk.Radiobutton(weight_row, text=text, value=value, variable=self.var_hist_weight, command=self.redraw)
                                   for value, text in (("cells", "Cells"), ("puncta", "Puncta (cells × count)"))]
        for r in self.hist_weight_radios:
            r.pack(side=tk.LEFT, padx=(6, 0))
        from abc_tk_umap import HoverTip as _Tip
        _Tip(self.hist_weight_radios[1], lambda: "Each bin's height is the puncta its cells have between them (the number of cells times their count), not the "
                                                 "number of cells: where the group's signal comes from. Cells with none add nothing, and a few bright cells count for a "
                                                 "lot. Imputed genes are not puncta but about CPM (counts per million of the cell's transcripts: 10,000 CPM "
                                                 "is 1%), so the height is the bin's total CPM; with a dataset's normalized genes, its total expression.")
        self.var_hist_logy = tk.BooleanVar(top, False)
        self.chk_hist_logy = ttk.Checkbutton(self.rank_row, text="Histogram height on a log scale", variable=self.var_hist_logy, command=self.redraw)
        self.chk_hist_logy.pack(anchor="w")
        from abc_tk_umap import HoverTip as _Tip
        _Tip(self.chk_hist_logy, lambda: "The number of cells in each bin on a log scale (1, 10, 100, ...), with 0 still at the foot: the curves of small "
                                             "groups, and the thin ends of the large ones, are no longer flat along the bottom.")
        ttk.Label(self.rank_row, text="Top groups by:").pack(anchor="w", pady=(4, 0))
        self.var_rank_key = tk.StringVar(top, "value")
        rank_key_radios = [ttk.Radiobutton(self.rank_row, text=text, value=value, variable=self.var_rank_key, command=self.redraw)
                           for value, text in (("value", "Each group's value (mean, or mean of log)"), ("total", "Total (cells × mean: the area under the puncta curve)"))]
        for r in rank_key_radios:
            r.pack(anchor="w", padx=(21, 0))
        _Tip(rank_key_radios[1], lambda: "The groups with the most puncta between all their cells (imputed genes: the most CPM added up; normalized genes: the most total expression), "
                                         "whatever their size: a large group with an ordinary mean can come first, and a small bright one drop out.")
        ttk.Label(self.rank_row, text="With two genes:").pack(anchor="w", pady=(4, 0))
        self.var_rank_by = tk.StringVar(top, "cluster")
        self.rank_by_radios = [ttk.Radiobutton(self.rank_row, text=text, value=value, variable=self.var_rank_by, command=self.redraw)
                               for value, text in (("cluster", "Pairs by group (ranked by the product)"), ("gene", "By gene (a top list for each)"))]
        for r in self.rank_by_radios:
            r.pack(anchor="w", padx=(21, 0))
        self.exclude_row = ttk.Frame(plot_box)
        self.chk_exclude = ttk.Checkbutton(self.exclude_row, text="Exclude groups with", variable=self.var_exclude_small, command=self.redraw)
        self.chk_exclude.pack(anchor="w")
        fewer = ttk.Frame(self.exclude_row)            # (a line of its own, under the box's words: on one line it ran off the side panel's edge)
        fewer.pack(anchor="w", padx=(21, 0))
        ttk.Label(fewer, text="fewer than").pack(side=tk.LEFT)
        self.var_min_cells = tk.StringVar(top, str(MIN_PLOTTED_GROUP_CELLS))       # (not remembered: it is the default again in the next window)
        self.min_cells_entry = ttk.Entry(fewer, textvariable=self.var_min_cells, width=5)
        self.min_cells_entry.pack(side=tk.LEFT, padx=(4, 4))
        ttk.Label(fewer, text="cells").pack(side=tk.LEFT)
        self.min_cells_entry.bind("<Return>", lambda ev: self.entry_redraw(self.var_min_cells, force=True))
        self.min_cells_entry.bind("<FocusOut>", lambda ev: self.entry_redraw(self.var_min_cells))
        # which average stands for a group: separate from the scale, which only stretches the axes
        ttk.Label(self.exclude_row, text="Each group's value:").pack(anchor="w", pady=(4, 0))
        avg_mean = ttk.Radiobutton(self.exclude_row, text="Mean", value="mean", variable=self.var_average, command=self.redraw)
        avg_mean.pack(anchor="w", padx=(21, 0))
        avg_log = ttk.Radiobutton(self.exclude_row, text="Mean of log (typical cell)", value="logmean", variable=self.var_average, command=self.redraw)
        avg_log.pack(anchor="w", padx=(21, 0))
        from abc_tk_umap import HoverTip as _Tip
        _Tip(avg_mean, lambda: "The plain average of the group's cells. A few strongly expressing cells can pull it up a lot.")
        _Tip(avg_log, lambda: "The average of log2(1 + x) over the group's cells, turned back into expression: close to what a typical cell "
                              "shows; a few very bright cells barely move it. A group far apart in the two has uneven expression.")
        self.chk_jitter = ttk.Checkbutton(page, text="Jitter counts", variable=self.var_jitter, command=self.redraw)
        self.chk_jitter.pack(anchor="w", pady=(6, 0))
        from abc_tk_umap import HoverTip                  # (the viewer's own tip; imported here, as that module imports this one)
        HoverTip(self.chk_jitter, lambda: "Cells with the same count would sit on top of each other: each is spread over the stretch of the axis its count stands for.")
        self.chk_density = ttk.Checkbutton(page, text="Shade per-cell dots by density", variable=self.var_density, command=self.redraw)
        self.chk_density.pack(anchor="w")
        for r in self.rank_radios:
            HoverTip(r, lambda: "The groups with the highest value of the gene (the mean, or the mean of log: Each group's value), highest first; with two "
                                "genes, of the product of their two values, each group with a pair (one for each gene). A violin shows how the group's cells "
                                "spread, with a line at their median and a diamond at the group's value.")
        HoverTip(self.chk_violin_cells, lambda: "Each violin as wide as the square root of its group's cell count allows (the largest group's the widest), "
                                                f"but at least {MIN_VIOLIN_WIDTH:.0%} of that; unticked, all the same width.")
        self.per_changed()                                 # (the boxes follow the plot chosen to begin with)
        self.entry_drawn = {str(var): var.get().strip() for var in (self.var_min_cells, self.var_top_n, self.var_hist_bins)}    # (each number box's number as last drawn: see entry_redraw)

        page = ttk.Frame(self.tabs, padding=6)
        self.tabs.add(page, text="Selectivity")
        self.add_tab_button(len(self.tab_buttons), "Selectivity")
        self.source_radios(page, "selectivity")
        ttk.Label(page, text="Group number or name (several are combined):", foreground="gray30", wraplength=285).pack(anchor="w")
        self.var_groups = tk.StringVar(top, viewer.var_ids.get())
        self.groups_entry = ttk.Entry(page, textvariable=self.var_groups)
        self.groups_entry.pack(fill=tk.X, pady=(2, 0))
        self.var_groups_hint = tk.StringVar(top, "")
        self.groups_hint = ttk.Label(page, textvariable=self.var_groups_hint, foreground="#b3261e", wraplength=285, justify=tk.LEFT)     # (under the box: why it is red)
        self.mark_label = ttk.Label(page, text="Genes to mark in red, separated by commas:", foreground="gray30", wraplength=285, justify=tk.LEFT)
        self.mark_label.pack(anchor="w", pady=(8, 0))
        self.var_sel_genes = tk.StringVar(top, viewer.var_gene.get())
        self.sel_genes_entry = ttk.Entry(page, textvariable=self.var_sel_genes)
        self.sel_genes_entry.pack(fill=tk.X, pady=(2, 0))
        # which cells the group is compared with: every cell of the project, or only those near the group (which needs the cells' positions)
        self.xyz = None
        self.scope_kept = None                  # the last scope worked out (see scope_for): the labels ask for it at every keystroke
        scope_box = ttk.LabelFrame(page, text="Compare with", padding=(6, 2))
        scope_box.pack(fill=tk.X, pady=(8, 0))
        has_positions = self.cell_xyz() is not None
        self.var_scope = tk.StringVar(top, "radius" if has_positions else "all")
        ttk.Radiobutton(scope_box, text="All project cells", value="all", variable=self.var_scope, command=self.scope_changed).pack(anchor="w")
        radius_row = ttk.Frame(scope_box)
        radius_row.pack(anchor="w")
        self.radio_radius = ttk.Radiobutton(radius_row, text="Radius from centroid:", value="radius", variable=self.var_scope, command=self.scope_changed)
        self.radio_radius.pack(side=tk.LEFT)
        self.var_radius = tk.StringVar(top, f"{DEFAULT_RADIUS_MM:g}")
        self.radius_entry = ttk.Entry(radius_row, textvariable=self.var_radius, width=4)
        self.radius_entry.pack(side=tk.LEFT, padx=(2, 1))
        ttk.Label(radius_row, text="mm").pack(side=tk.LEFT)
        if not has_positions:
            self.radio_radius.state(["disabled"])
            self.radius_entry.state(["disabled"])
        from abc_tk_umap import HoverTip
        for w in (self.radio_radius, self.radius_entry):
            HoverTip(w, lambda: "The group against the other cells of the project within this distance, in millimeters (1 mm = 1000 microns), of the group's centroid "
                                "(in three dimensions; a group on both sides of the brain has a centroid on each side)."
                                if has_positions else "The positions of the cells are not known for this dataset.")
        self.var_radius.trace_add("write", lambda *a: (self.radius_entry.configure(foreground=""), self.scope_changed()))
        self.radius_entry.bind("<Return>", lambda ev: self.analyze())
        ttk.Label(page, text="Largest other groups to use:", foreground="gray30", wraplength=285, justify=tk.LEFT).pack(anchor="w", pady=(8, 0))
        self.var_slider = tk.DoubleVar(top, 50.0)
        self.slider_touched = False             # (until it is moved, the slider keeps to DEFAULT_OTHER_GROUPS whatever the group type and group)
        slider = ttk.Scale(page, from_=0, to=100, variable=self.var_slider, orient=tk.HORIZONTAL, command=lambda v: self.slider_moved())
        slider.pack(fill=tk.X)
        self.var_others = tk.StringVar(top, "")
        ttk.Label(page, textvariable=self.var_others, foreground="gray30", wraplength=285, justify=tk.LEFT).pack(anchor="w")
        # the groups within the radius, by number (a box that scrolls: there can be a hundred, and the buttons below must stay in the window)
        self.others_box = ttk.Frame(page)
        self.others_list = tk.Text(self.others_box, height=LISTED_GROUPS_LINES, width=1, wrap="word", font="TkDefaultFont", foreground="gray30",
                                   relief="flat", borderwidth=0, highlightthickness=0, padx=3, pady=1, state="disabled")
        others_scroll = ttk.Scrollbar(self.others_box, orient=tk.VERTICAL, command=self.others_list.yview)
        self.others_list.configure(yscrollcommand=others_scroll.set)
        others_scroll.pack(side=tk.RIGHT, fill=tk.Y)
        self.others_list.pack(side=tk.LEFT, fill=tk.X, expand=True)
        for var, entry in ((self.var_groups, self.groups_entry), (self.var_genes, self.genes_entry), (self.var_sel_genes, self.sel_genes_entry)):
            var.trace_add("write", lambda *a, e=entry: (e.configure(foreground=""), self.update_labels()))
            entry.bind("<Return>", lambda ev: self.analyze())
        self.sel = None                         # the Selectivity data on the screen (the means of every gene in every group), so the slider only redraws
        self.means_cache = {}
        self.job = None                         # a read of many genes in the background (see start_means)
        self.slider_job = None

        self.build_properties_tab()
        self.build_inout_tab()

        self.btn_analyze = ttk.Button(side, text="Analyze", command=self.analyze)
        self.btn_analyze.pack(fill=tk.X, pady=(10, 0))
        row = ttk.Frame(side)                   # (side by side: the room is needed for the text below them)
        row.pack(fill=tk.X, pady=(6, 0))
        ttk.Button(row, text="Save graph", command=self.save_graph).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 3))
        ttk.Button(row, text="Export CSV", command=self.export_csv).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(3, 0))
        self.var_square = tk.BooleanVar(top, True)          # (the graph a square, or as wide and tall as the pane: every tab's graph)
        ttk.Checkbutton(side, text="Keep the graph square", variable=self.var_square, command=self.square_changed).pack(anchor="w", pady=(6, 0))
        self.var_status = tk.StringVar(top, "")
        ttk.Label(side, textvariable=self.var_status, foreground="gray30", wraplength=305, justify=tk.LEFT).pack(anchor="w", pady=(10, 0))

        right = ttk.Frame(body)
        right.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        self.graph_area = right
        self.last_motion = 0.0
        self.saving = False                     # while a file is being saved (see fit_figure)
        self.fit_job = None
        top.bind("<Map>", self.fit_figure_soon, add="+")              # (the window appears, moves to another screen, or is resized: the figure is the pane's size)
        top.bind("<Configure>", self.fit_figure_soon, add="+")
        top.after(400, self.fit_figure_soon)
        self.prop_values = {}                   # the properties read so far: {key: each run cell's value (NaN: not known)}
        self.last_plot = None                   # the arguments of the Expression plot (a checkbox draws it again)
        self.group_tip = None                   # the tip of a group's dot, with its Group statistics button (see group_tip_at)
        self.fixed_limits = {}                  # ranges set by hand (double-click an axis): {plot kind: {"x" or "y": (from, to)}}, kept for later plots
        self.clamping = False
        # each tab has a graph of its own (see make_view): the one of the tab showing is in the pane, and its figure, axes and what was plotted in it
        # are this window's (self.fig, self.ax, self.table, ...: see VIEW_ATTRS), so that an analysis on one tab leaves the others' results as they were
        self.views = [self.make_view(i) for i in range(len(self.tabs.tabs()))]
        self.view_tab = 0
        self.load_view(0)
        self.view_frame.pack(fill=tk.BOTH, expand=True)
        self.working = tk.Label(right, text="Working...", font=("Segoe UI", 20), foreground="#555555", background="white")      # (covers the graph while an analysis is going)
        self.tabs.bind("<<NotebookTabChanged>>", lambda ev: self.tab_changed(), add="+")
        self.side_wheel(side)
        self.update_labels()
        self.main_mode_changed()               # (Mixed in the main window: the In vs out tab, showing)
        self.canvas.draw()

    # ---- the controls' pane, which scrolls

    def side_fit(self):
        """The controls were laid out again, or the window resized: the scroll region is theirs, and the scroll bar shows only when they do not fit."""
        c = self.side_canvas
        need = self.side.winfo_reqheight()
        c.configure(scrollregion=(0, 0, SIDE_WIDTH, need))
        if need > c.winfo_height() + 1:
            if not self.side_scroll.winfo_ismapped():
                self.side_scroll.pack(side=tk.LEFT, fill=tk.Y)
        else:
            if self.side_scroll.winfo_ismapped():
                self.side_scroll.pack_forget()
            c.yview_moveto(0)

    def side_wheel(self, widget):
        """The mouse wheel scrolls the controls anywhere over them (not over a drop-down list or the box listing groups: those scroll themselves)."""
        tag = f"SideWheel{id(self)}"
        if widget.winfo_class() not in ("TCombobox", "Text", "Listbox", "TScale"):
            widget.bindtags((tag,) + tuple(t for t in widget.bindtags() if t != tag))
        for child in widget.winfo_children():
            self.side_wheel(child)
        if widget is self.side:
            self.top.bind_class(tag, "<MouseWheel>", self.side_scrolled)

    def side_scrolled(self, ev):
        if self.side_scroll.winfo_ismapped():
            self.side_canvas.yview_scroll(int(-ev.delta / 120) or (-1 if ev.delta > 0 else 1), "units")

    # ---- a graph for each tab

    VIEW_ATTRS = ("fig", "ax", "canvas", "toolbar", "view_frame", "placeholder", "hover", "background", "hover_group", "hover_count", "pluses", "tip", "table",
                  "plot_genes", "plot_level", "plot_scale", "plot_source", "plot_property", "plot_groups", "cax", "legend_room", "pan_start", "home_view",
                  "auto_view", "plot_key", "status_text", "ax2")
    PLACEHOLDERS = ("Choose groups and genes, then click Analyze.", "Enter a group, then click Analyze.", "Choose what to plot, then click Analyze.",
                    "Click Analyze: the Mixed view's gene in and out of its circled groups.")

    def make_view(self, i):
        """Tab i's graph: a figure, its canvas and toolbar, in a frame of the pane (packed while the tab shows); {attribute: value}, see VIEW_ATTRS."""
        frame = ttk.Frame(self.graph_area)
        fig = Figure(figsize=(9.0, 8.4), dpi=100)
        ax = fig.add_subplot(111)
        ax.set_axis_off()
        text = self.PLACEHOLDERS[i] if i < len(self.PLACEHOLDERS) else "Click Analyze."
        placeholder = fig.text(0.5, 0.5, text, ha="center", va="center", color="gray")      # (of the figure, not the axes: they are a square with margins, off the center)
        canvas = FigureCanvasTkAgg(fig, master=frame)
        canvas.mpl_connect("resize_event", lambda ev: self.place_axes())
        canvas.mpl_connect("draw_event", self.on_draw)
        canvas.mpl_connect("motion_notify_event", self.on_motion)
        canvas.mpl_connect("figure_leave_event", lambda ev: self.hide_hover())
        canvas.mpl_connect("scroll_event", self.on_scroll)
        canvas.mpl_connect("button_press_event", self.on_press)
        canvas.mpl_connect("button_release_event", self.on_release)
        bar = ttk.Frame(frame)
        bar.pack(side=tk.BOTTOM, fill=tk.X)
        toolbar = NavigationToolbar2Tk(canvas, bar)
        toolbar.update()
        canvas.get_tk_widget().pack(fill=tk.BOTH, expand=True)
        view = dict.fromkeys(self.VIEW_ATTRS)
        view.update(fig=fig, ax=ax, canvas=canvas, toolbar=toolbar, view_frame=frame, placeholder=placeholder, legend_room=False, status_text="", hover_count=0)
        return view

    def save_view(self):
        view = self.views[self.view_tab]
        for name in self.VIEW_ATTRS:
            view[name] = self.var_status.get() if name == "status_text" else getattr(self, name, None)

    def load_view(self, i):
        self.view_tab = i
        for name, value in self.views[i].items():
            if name == "status_text":
                self.var_status.set(value or "")
            else:
                setattr(self, name, value)

    def tab_changed(self):
        """Another tab: its own graph goes in the pane, as it was left (plot, zoom, the numbers Export CSV saves, the status line)."""
        i = self.tab_index()
        if i < 0 or i == self.view_tab or not hasattr(self, "views"):
            return
        self.hide_hover()
        self.save_view()
        self.view_frame.pack_forget()
        self.load_view(i)
        self.view_frame.pack(fill=tk.BOTH, expand=True)
        self.fit_figure_soon()

    def file_stem(self):
        """'analysis_graph', with the genes of an expression plot, or the groups of a selectivity plot, after it, joined with underscores
        (analysis_graph_subclass_Gad1_Slc17a7_panel_genes, analysis_graph_subclass_123_45): the group type comes first, and an expression plot's ends with
        imputed_genes or panel_genes and then log or linear (the scale of the axes)."""
        names = [re.sub(r"[^\w.+-]+", "-", str(g)).strip("-") for g in (self.plot_genes or self.plot_groups or ([self.plot_property] if self.plot_property else []))]
        tail = ([self.plot_source] if self.plot_source else []) + ([self.plot_scale] if self.plot_scale else []) if self.plot_genes else []
        level = re.sub(r"[^\w.+-]+", "-", str(self.plot_level or "")).strip("-").lower()
        return "_".join(["analysis_graph"] + ([level] if level else []) + [n for n in names if n] + tail)

    def export_csv(self):
        """Save the numbers of the graph on the screen as a CSV file: per cell, one row for each cell plotted (its group and the two values, and the
        jittered positions it was drawn at); per group, one row for each group (the cells and the two means); Selectivity, one row for each gene."""
        v = self.v
        if self.table is None:
            self.var_status.set("Click Analyze first: there is no graph to export.")
            return
        proposed = v.host["unique_export_paths"](v.target_dir(), self.file_stem(), (".csv",))[".csv"].name
        path = v.ask_save_path("Export the graph's data", proposed, ".csv", "CSV file", parent=self.top)
        if path is None:
            self.var_status.set("Export CSV cancelled.")
            return
        try:
            self.table.to_csv(path, index=False)
            self.var_status.set(f"Saved {len(self.table):,} rows to {Path(path).name} in {Path(path).parent}.")
        except Exception as e:
            self.var_status.set(f"Could not export the data: {e}")
            print(f"Could not export the data: {e}", flush=True)

    def save_graph(self):
        """Save the graph on the screen as a PNG, JPG and/or SVG (asked as for the viewer's other saves: each format ticked is saved)."""
        v = self.v
        if self.table is None:
            self.var_status.set("Click Analyze first: there is no graph to save.")
            return
        fmts = v.ask_image_format("Save the graph", "", parent=self.top)
        if not fmts:
            self.var_status.set("Save graph cancelled.")
            return
        paths = v.ask_export_paths(fmts, self.file_stem(), "Save the graph", parent=self.top)
        if paths is None:
            self.var_status.set("Save graph cancelled.")
            return
        self.top.config(cursor="watch")
        self.var_status.set("Saving the graph...")
        self.top.update()
        self.saving = True
        try:
            from abc_tk_umap_export import JPG_ARGS
            self.hide_hover()
            for fmt, path in paths.items():
                self.fig.savefig(path, bbox_inches="tight", dpi=300 if fmt != "svg" else None, **({"pil_kwargs": JPG_ARGS} if fmt == "jpg" else {}))
            folder = next(iter(paths.values())).parent
            self.var_status.set(f"Saved {', '.join(p.name for p in paths.values())} to {folder}.")
        except Exception as e:
            self.var_status.set(f"Could not save the graph: {e}")
            print(f"Could not save the graph: {e}", flush=True)
        self.saving = False
        self.top.config(cursor="")

    # ---- the boxes and the choices above the tabs

    def source_radios(self, page, tab):
        """Panel gene / Imputed gene, at the top of a tab's page (not for a dataset of the user's own: it has no imputed genes)."""
        if not self.v.has_imputed:
            return
        ttk.Label(page, text="Genes from:", foreground="gray30").pack(anchor="w")          # (above the two, which would not fit beside it)
        row = ttk.Frame(page)
        row.pack(anchor="w", pady=(0, 6))
        for value, text in (("panel", "Panel gene"), ("imputed", "Imputed gene")):                  # (one above the other: side by side the second was cut off)
            ttk.Radiobutton(row, text=text, value=value, variable=self.var_source[tab], command=lambda t=tab: self.source_changed(t)).pack(anchor="w")

    def imputed(self, tab):
        return self.var_source[tab].get() == "imputed"

    def ensure_source(self, tab):
        """True once the tab's genes can be read: for imputed genes the imputed dataset is loaded first, if it is not (as when the viewer's own
        Imputed Gene is chosen). If that is declined or fails the tab goes back to the genes it had."""
        v = self.v
        if self.imputed(tab) and v.imputed_state["adata"] is None:
            ok = bool(v.ensure_imputed(v.imputed_state, v.abc_cache)) if v.ensure_imputed else False
            if not ok:
                self.var_source[tab].set(self.source_shown[tab] if self.source_shown[tab] != "imputed" else "panel")
                return False
        self.source_shown[tab] = self.var_source[tab].get()
        return True

    def source_changed(self, tab):
        """Panel gene / Imputed gene was clicked on a tab."""
        if not self.ensure_source(tab):
            return
        if tab == "selectivity":
            self.sel = None
        self.var_status.set("")

    def one_gene(self):
        """Whether the Expression tab's box has just one gene (a plot of its top groups)."""
        return len(core.parse_gene_names(self.var_genes.get())) == 1

    def per_clicked(self):
        """A plot was chosen by hand: it stays, whatever the genes (see per_changed)."""
        self.per_before = None
        self.per_changed()
        if self.last_plot is not None:                     # (the genes read last, drawn the new way: nothing is read again)
            self.redraw()

    def per_changed(self):
        """The plot chosen, or the genes typed: the boxes that apply. The jitter and density boxes are about the dots of single cells; the boxes about
        groups (small ones, each group's value) are for every plot of groups. A scatter needs two genes: with one, the bar graph is chosen (and the
        scatter comes back with a second gene)."""
        one = self.one_gene()
        if one and self.var_per.get() in ("cell", "group"):
            self.per_before = self.var_per.get()
            self.var_per.set("bar")
        elif not one and self.per_before is not None and len(core.parse_gene_names(self.var_genes.get())) >= 2:
            self.var_per.set(self.per_before)
            self.per_before = None
        per = self.var_per.get()
        state = "normal" if per == "cell" else "disabled"
        self.chk_jitter.configure(state=state)
        self.chk_density.configure(state=state)
        for r in self.per_radios:
            r.configure(state="disabled" if one else "normal")
        self.chk_violin_cells.configure(state="normal" if per == "violin" else "disabled")
        self.chk_horizontal.configure(state="normal" if per in ("bar", "violin") else "disabled")
        self.hist_bins_entry.configure(state="normal" if per == "hist" else "disabled")
        self.chk_hist_logy.configure(state="normal" if per == "hist" else "disabled")
        for r in self.hist_weight_radios:
            r.configure(state="normal" if per == "hist" else "disabled")
        for r in self.rank_by_radios:
            r.configure(state="disabled" if one else "normal")
        if per != "cell":                                  # (under the radio buttons: the boxes about groups, and those about bars and violins)
            self.exclude_row.pack(anchor="w", padx=(20, 0))
        else:
            self.exclude_row.pack_forget()
        if per in ("bar", "violin", "hist"):
            self.rank_row.pack(anchor="w", padx=(20, 0), pady=(4, 0))
        else:
            self.rank_row.pack_forget()

    def entry_redraw(self, var, force=False, redraw=None):
        """Enter in a number box, or the box left: the graph drawn again, but on leaving the box only if its number was changed (the focus also
        leaves it when a tip comes up over the graph, and a redraw then moved the plot from under the pointer and took the tip away)."""
        text = var.get().strip()
        if not force and self.entry_drawn.get(str(var)) == text:
            return
        self.entry_drawn[str(var)] = text
        (redraw or self.redraw)()

    def top_n(self):
        """The number in the one-gene box ('The top _ groups'; the default where it is not a whole number above 0)."""
        try:
            n = int(self.var_top_n.get().strip())
        except ValueError:
            return TOP_GROUPS
        return n if n > 0 else TOP_GROUPS

    def cell_xyz(self):
        """The position of each cell of the project (mm: across the section, down it, and the section's place along the brain), or None
        where they are not known (a dataset of the user's own, a project without sections)."""
        v = self.v
        parts = [getattr(v, name, None) for name in ("cx", "cy", "cz")]
        if any(p is None for p in parts):
            return None
        if self.xyz is None:
            self.xyz = np.column_stack([np.asarray(p, dtype=float) for p in parts])
        return self.xyz

    def radius_mm(self):
        """The radius in the box (mm), or None if it is not a number above 0."""
        try:
            r = float(self.var_radius.get().strip())
        except ValueError:
            return None
        return r if np.isfinite(r) and r > 0 else None

    def scope_for(self, level, codes, target):
        """None for "All project cells" (or no group, radius or positions); else, for "Radius from centroid", a dict: mask (the cells
        compared: the group's, and the others within the radius of its centroid), radius, sides (how many centroids), near (how many
        other cells are within the radius)."""
        target = target_list(target)
        radius = self.radius_mm()
        xyz = self.cell_xyz()
        if self.var_scope.get() != "radius" or not target or radius is None or xyz is None:
            return None
        key = (level, tuple(target), radius)
        if self.scope_kept is not None and self.scope_kept[0] == key:
            return self.scope_kept[1]
        in_target = np.isin(codes, target)
        midline = core.section_midline()
        mask, centroids = radius_scope(xyz, in_target, radius, midline)
        scope = None if mask is None else {"mask": mask, "radius": radius, "sides": len(centroids), "near": int((mask & ~in_target).sum())}
        self.scope_kept = (key, scope)
        return scope

    def scope_changed(self):
        """All project cells / Radius from centroid, or the radius: the plot on the screen is of other cells, so the slider no longer redraws it."""
        self.sel = None
        self.update_labels()

    def level_changed(self):
        self.sel = None                         # (the means are kept for every group type: the next Analyze plots the new one from them)
        self.update_labels()

    def show_genes_hint(self, text):
        """The note under the genes box (nothing hides it)."""
        self.var_genes_hint.set(text)
        if text:
            self.genes_hint.pack(anchor="w", pady=(4, 0), before=self.chk_main_only)
        else:
            self.genes_hint.pack_forget()

    def show_others_list(self, text):
        """The box listing the groups within the radius (nothing hides it)."""
        if text != self.others_list.get("1.0", "end-1c"):
            self.others_list.configure(state="normal")
            self.others_list.delete("1.0", tk.END)
            self.others_list.insert("1.0", text)
            self.others_list.configure(state="disabled")
        if text:
            self.others_box.pack(fill=tk.X, pady=(4, 0))
        else:
            self.others_box.pack_forget()

    def show_groups_hint(self, text):
        """The note under the Selectivity group box, saying why it is red (cleared when the box is edited)."""
        self.var_groups_hint.set(text)
        if text:
            self.groups_hint.pack(anchor="w", pady=(4, 0), before=self.mark_label)
        else:
            self.groups_hint.pack_forget()

    def min_plotted_cells(self):
        """The number in the box under 'Exclude groups with' ('fewer than _ cells'; the default where it is not a whole number)."""
        try:
            return max(0, int(self.var_min_cells.get().strip()))
        except ValueError:
            return MIN_PLOTTED_GROUP_CELLS

    def scale_changed(self):
        """Log / Linear: the plot on the screen is read and drawn again on the new scale."""
        if self.last_plot is not None:
            self.expression()

    def update_labels(self):
        """The small texts that follow the boxes: which groups the Expression tab plots, and how many other groups the slider compares with."""
        n_genes = len(core.parse_gene_names(self.var_genes.get()))
        if self.var_groups_hint.get() and self.groups_entry.cget("foreground") != "red":
            self.show_groups_hint("")
        self.show_genes_hint("")
        if hasattr(self, "rank_radios"):
            self.per_changed()                             # (one gene or two: the boxes that apply)
        entries = split_entries(self.var_groups.get())
        self.var_cells_of.set("Cells of the groups colored in the main window." if self.var_main_only.get() else "Cells of every group.")
        try:
            codes, uniques = self.v.category_codes(self.level())
        except Exception:
            return
        counts = np.bincount(codes[codes >= 0], minlength=len(uniques))
        chosen = match_groups(entries, uniques)[0] if entries else []
        scope = self.scope_for(self.level(), codes, chosen)
        if scope is not None:                      # (only the cells near the group: the other groups are counted among those)
            counts = np.bincount(codes[(codes >= 0) & scope["mask"]], minlength=len(uniques))
        sizes = other_group_sizes(counts, chosen)
        n_others = max(len(sizes), 1)
        if not self.slider_touched:
            self.var_slider.set(slider_for_groups(DEFAULT_OTHER_GROUPS, n_others))
        k = other_groups_used(self.var_slider.get(), n_others)
        smallest = sizes[k - 1] if sizes else 0
        # (the groups near this one are listed; the whole project's would be too many)
        self.show_others_list(groups_note([group_number(uniques[g]) for g in other_groups(counts, chosen)], k) if scope is not None else "")
        if scope is not None and not sizes:
            self.var_others.set(f"No other group has {MIN_GROUP_CELLS} cells within {scope['radius']:g} mm ({scope['near']:,} other cells there): use a larger radius.")
            return
        where = f" within {scope['radius']:g} mm ({scope['near']:,} other cells)" if scope is not None else ""
        self.var_others.set(f"Largest {k} of {n_others} other groups{where} used, each with at least {smallest:,} cells (groups under {MIN_GROUP_CELLS} cells are ignored).")

    def slider_moved(self):
        self.slider_touched = True
        self.update_labels()
        if self.sel is not None and self.slider_job is None:
            self.slider_job = self.top.after(60, self.slider_redraw)

    def slider_redraw(self):
        self.slider_job = None
        if self.sel is not None and self.tabs.index(self.tabs.select()) == 1:
            self.plot_selectivity()

    def analyze(self):
        """The Analyze button: the analysis of the tab that is showing (while a long read is going, the same button cancels it)."""
        if self.job is not None:
            self.job["cancel"] = True
            self.var_status.set("Cancelling...")
            return
        tab = self.tabs.index(self.tabs.select())
        if tab == 0:
            self.expression()
        elif tab == 1:
            self.selectivity()
        elif tab == 2:
            self.properties()
        else:
            self.inout()

    def show_working(self):
        """Cover the graph with the Working... note (painted now: reading and drawing a big plot holds the window up)."""
        self.working.place(in_=self.graph_area, relx=0, rely=0, relwidth=1, relheight=1)
        self.top.update()

    def check_working(self):
        """Take the Working... note off the graph once nothing is being read or drawn any more (the reads run in the background and draw when done)."""
        if self.v.busy or self.job is not None:
            self.top.after(150, self.check_working)
        else:
            self.working.place_forget()

    # ---- what the boxes ask for

    def level(self):
        names = {self.v.level_names[k]: k for k in self.level_keys}
        return names[self.var_level.get()]

    def level_for(self, main_only):
        """The group type to plot: the Group type box's, or with "Only the groups in the main window" ticked, the main window's own (whatever the box
        says: those groups are of that type), which the box is then set to, so that it shows what is plotted."""
        v = self.v
        if main_only and v.mode in ("all", "single") and v.level in self.level_keys and v.level != self.level():
            self.var_level.set(v.level_names[v.level])
            self.update_labels()
            return v.level
        return self.level()

    def groups(self, level, main_only=None):
        """(codes of each run cell at the level, the groups' indexes in `uniques`, uniques, whether they are only some of the groups) or None (the status
        says why). Every group with cells, or with the box ticked, those colored in the main window."""
        codes, uniques = self.v.category_codes(level)
        counts = np.bincount(codes[codes >= 0], minlength=len(uniques))
        everyone = [int(i) for i in np.argsort(-counts, kind="stable") if counts[i] > 0]
        if not (self.var_main_only.get() if main_only is None else main_only):
            return codes, everyone, uniques, False
        chosen = self.main_window_groups(level, uniques, counts, everyone)
        if chosen is None:
            return None
        return codes, chosen, uniques, True

    def main_window_groups(self, level, uniques, counts, everyone):
        """The indexes (in `uniques`) of the groups the main window colors now: those of Specific group(s) that are not grayed, or of All groups the
        colored ones (not grayed by a click in the list). None, with the status saying why, when the
        window shows genes, or another group type than this one."""
        v = self.v
        if v.mode not in ("all", "single"):
            self.var_status.set("The main window is showing genes, not groups: untick the box to use every group.")
            return None
        if level != v.level:
            self.var_status.set(f"The main window shows {plural(v.level_names[v.level].lower())}: set Group type to {v.level_names[v.level]}, or untick the box.")
            return None
        if v.mode == "single":
            ids, _bad = v.typed_groups(level, uniques)
            uid = v.group_keys(level, uniques)
            chosen = [int(i) for t in ids if t not in v.off_groups for m in (t if isinstance(t, tuple) else (t,)) for i in np.flatnonzero(uid == m)[:1]]
        else:
            chosen = [i for i in everyone if str(uniques[i]) not in v.off_groups]
        if not chosen:
            self.var_status.set("No group is colored in the main window.")
            return None
        return chosen

    def genes(self):
        """The genes to plot (two, or one for its top groups), as spelled in the dataset, or None (the status says why)."""
        v = self.v
        names = core.parse_gene_names(self.var_genes.get())
        if not names:
            self.genes_entry.configure(foreground="red")
            self.show_genes_hint("Enter a gene (its top groups), or two separated by a comma (one against the other).")
            self.var_status.set("Enter one or two genes on the Expression tab.")
            return None
        if not self.ensure_source("expression"):
            self.var_status.set("The imputed genes are not available: Panel gene is used.")
        imputed = self.imputed("expression")
        if not imputed and not v.has_counts:
            self.var_status.set("No raw counts on this dataset (layers['counts'] missing).")
            return None
        source = v.imputed_state["adata"] if imputed else v.adata
        _cols, resolved, missing = core.resolve_gene_names(source, names)
        if missing:
            self.genes_entry.configure(foreground="red")
            self.show_genes_hint(f"Not found in the {'imputed' if imputed else 'standard'} dataset: {', '.join(missing)}.")
            return None
        return resolved

    # ---- Expression

    @shows_working
    def expression(self):
        v = self.v
        if v.busy:
            self.var_status.set("The viewer is busy reading something: try again in a moment.")
            return
        level = self.level_for(self.var_main_only.get())
        picked = self.groups(level)
        if picked is None:
            return
        genes = self.genes()
        if genes is None:
            return
        codes, chosen, uniques, typed = picked
        imputed, scale, per = self.imputed("expression"), self.var_scale.get(), self.var_per.get()
        use = genes[:2]
        extra = f" (only the first two of {len(genes)} are plotted)" if len(genes) > 2 else ""

        def work():
            return [v.read_run_gene(g, imputed, scale) for g in use]

        def done(res):
            if isinstance(res, BaseException):
                self.var_status.set(f"Could not read {', '.join(use)}: {res}")
                return
            self.last_plot = (level, codes, chosen, uniques, typed, use, res, imputed, scale)
            self.plot_expression(*self.last_plot, per)
            self.var_status.set(self.var_status.get() + extra)

        self.var_status.set(f"Reading {', '.join(use)}...")
        if not v.job(f"Reading {', '.join(use)}...", work, done):
            self.var_status.set("The viewer is busy reading something: try again in a moment.")

    @shows_working
    def redraw(self):
        """A box was ticked or cleared: the same genes and groups drawn again (nothing is read again)."""
        if self.last_plot is not None:
            self.plot_expression(*self.last_plot, self.var_per.get())

    @in_view(0)
    def plot_expression(self, level, codes, chosen, uniques, typed, genes, values, imputed, scale, per):
        if per == "hist":
            return self.plot_top_hist(level, codes, chosen, uniques, genes, values, imputed, scale)
        if len(genes) == 1 or per in ("bar", "violin"):
            return self.plot_top_groups(level, codes, chosen, uniques, genes, values, imputed, scale, "violin" if per == "violin" else "bar")
        gx, gy = genes
        self.plot_property = None
        self.plot_level = self.v.level_names[level]
        self.plot_scale = "log" if scale == "log" else "linear"
        self.plot_genes = [gx, gy]                          # (the saved graph's and CSV's names say which genes, and whether they are imputed ones)
        self.plot_source = "imputed_genes" if imputed else "panel_genes" if self.v.own is None else None          # (a dataset of the user's own has just its genes)
        self.plot_groups = None
        vx, vy = values
        ok = np.isfinite(vx) & np.isfinite(vy)
        position = {g: i for i, g in enumerate(chosen)}
        palette = getattr(self.v, "group_rgb", None) if self.v.mode == "all" and level == self.v.level else None
        color_of = {g: hexcolor(palette[g] if palette is not None and g < len(palette) else rank_color(i)) for g, i in position.items()}
        in_group = np.isin(codes, chosen) & ok
        fig, ax = self.fig, self.ax
        if self.cax is not None:
            self.cax.remove()
            self.cax = None
        self.clear_placeholder()
        ax.clear()
        ax.set_axis_on()
        self.home_view = None                               # (the new plot's own limits are not held to the old plot's)
        self.plot_key = ("expression", self.plot_scale)    # (ranges set by hand are kept for plots of the same units)
        self.hover = None
        self.hover_group = None
        label_of = {g: (re.match(r"^\s*(\d+)", str(uniques[g])).group(1) if re.match(r"^\s*(\d+)", str(uniques[g])) else str(uniques[g])) for g in chosen}
        full_of = {g: str(uniques[g]).strip() for g in chosen}
        unit = units(imputed, scale, self.v.own)
        own = self.v.own
        continuous = imputed or (own is not None and not (own.kind == "counts" and own.normalization == "none"))      # (values that are not whole counts are not jittered)
        if per == "cell":
            cell_group = codes[in_group]
            px, py = vx[in_group], vy[in_group]
            note = ""
            if self.var_jitter.get():
                rng = np.random.default_rng(0)
                px, py = jittered(px, continuous, scale, rng), jittered(py, continuous, scale, rng)
                note = " These values are continuous: not jittered." if continuous else " Counts jittered within their step."
            columns = {"cell": np.asarray(self.v.adata.obs_names)[in_group], self.v.level_names[level]: [full_of[g] for g in cell_group],
                       gx: vx[in_group], gy: vy[in_group]}
            if self.var_jitter.get():
                columns[f"{gx} (plotted, jittered)"], columns[f"{gy} (plotted, jittered)"] = px, py
            self.table = pd.DataFrame(columns)
            shade = self.var_density.get() and len(px) > 0
            if shade:
                from matplotlib.colors import LogNorm
                dens = local_density(px, py)
                order = np.argsort(dens, kind="stable")                      # (the dense dots on top)
                sc = ax.scatter(px[order], py[order], c=dens[order], cmap="viridis", norm=LogNorm(vmin=1, vmax=max(float(dens.max()), 2.0)), s=EXPRESSION_DOT_AREA[imputed],
                                linewidths=0, rasterized=True)
                self.cax = ax.inset_axes([1.03, 0.0, 0.03, 1.0])
                fig.colorbar(sc, cax=self.cax, label="cells in the same small square of the graph")
            else:
                colors = np.array([color_of[g] for g in cell_group]) if len(cell_group) else []
                ax.scatter(px, py, c=colors, s=EXPRESSION_DOT_AREA[imputed], alpha=POINT_ALPHA, linewidths=0, rasterized=True)
            self.hover = {"x": px, "y": py, "group": cell_group, "full": full_of, "color": color_of,
                          "ox": vx[in_group], "oy": vy[in_group], "genes": (gx, gy), "scale": scale}          # (the cell's own values: the dots may be jittered)
            self.pluses = ax.scatter([], [], marker="+", c="black", s=40, linewidths=0.9, animated=True, zorder=5)
            self.tip = ax.annotate("", xy=(0, 0), xytext=(14, 14), textcoords="offset points", fontsize=9, animated=True, zorder=6,
                                   bbox={"boxstyle": "round,pad=0.3", "fc": "#ffffe0", "ec": "#888888"}, annotation_clip=False)
            self.tip.set_visible(False)
            if len(chosen) <= MAX_LEGEND_GROUPS and not shade:
                from matplotlib.lines import Line2D
                handles = [Line2D([], [], marker="o", linestyle="", color=color_of[g], label=f"{full_of[g]} ({int((cell_group == g).sum()):,})")
                           for g in chosen if (cell_group == g).any()]
                if handles:
                    ax.legend(handles=handles, loc="center left", bbox_to_anchor=(1.01, 0.5), fontsize=8, frameon=True, title=self.v.level_names[level])
            ax.set_xlabel(f"{gx} ({unit})")
            ax.set_ylabel(f"{gy} ({unit})")
            ax.set_title(f"{int(in_group.sum()):,} cells in {len(set(cell_group.tolist()))} {plural(self.v.level_names[level])}")
            self.var_status.set(f"{int(in_group.sum()):,} cells plotted." + note)
        else:
            xs, ys, names, cols, counts, shown_groups = [], [], [], [], [], []
            average = self.var_average.get()
            for g in chosen:
                m = in_group & (codes == g)
                if not m.any() or (self.var_exclude_small.get() and m.sum() < self.min_plotted_cells()):
                    continue
                xs.append(group_value(vx[m], scale, average))
                ys.append(group_value(vy[m], scale, average))
                names.append(label_of[g])
                shown_groups.append(g)
                cols.append(color_of[g])
                counts.append(int(m.sum()))
            what = "mean" if average == "mean" else "mean of log"
            lin = (lambda a: (np.exp2(np.asarray(a)) - 1.0).tolist()) if scale == "log" else list
            self.table = pd.DataFrame({self.v.level_names[level]: [full_of[g] for g in shown_groups], "cells": counts,
                                       f"{what} {gx}": lin(xs), f"{what} {gy}": lin(ys),
                                       f"{what} {gx}, log2(1 + x)": core.log2p1(np.asarray(lin(xs))),
                                       f"{what} {gy}, log2(1 + x)": core.log2p1(np.asarray(lin(ys)))})
            areas = np.maximum(np.sqrt(np.array(counts, dtype=float) / max(counts)) * LARGEST_GROUP_AREA, SMALLEST_AREA) if counts else []
            ax.scatter(xs, ys, c=cols, s=areas, alpha=0.85, linewidths=0.4, edgecolors="black")
            self.hover = {"kind": "groups", "x": np.array(xs), "y": np.array(ys), "areas": np.asarray(areas, dtype=float),
                          "full": [full_of[g] for g in shown_groups], "counts": counts, "genes": (gx, gy), "scale": scale,
                          "level": level, "labels": [uniques[g] for g in shown_groups]}
            self.pluses = ax.scatter([], [], marker="+", c="black", s=40, linewidths=0.9, animated=True, zorder=5)
            self.tip = ax.annotate("", xy=(0, 0), xytext=(14, 14), textcoords="offset points", fontsize=9, animated=True, zorder=6,
                                   bbox={"boxstyle": "round,pad=0.3", "fc": "#ffffe0", "ec": "#888888"}, annotation_clip=False)
            self.tip.set_visible(False)
            if len(xs) <= MAX_LABELED_GROUPS:
                for x, y, n, a, c in zip(xs, ys, names, areas, cols):
                    ax.annotate(n, (x, y), xytext=(np.sqrt(a) / 2 + 2, 0), textcoords="offset points", fontsize=LABEL_FONT_SIZE,
                                ha="left", va="center", color=darker(c))
            what = "mean" if average == "mean" else "mean of log"
            ax.set_xlabel(f"{what} {gx} ({unit})")
            ax.set_ylabel(f"{what} {gy} ({unit})")
            ax.set_title(f"{len(xs)} {plural(self.v.level_names[level])}\n(circle area: square root of the number of cells)")
            self.var_status.set(f"{len(xs)} groups plotted (the {what} of each, over {sum(counts):,} cells; the circle's area follows the square root of the cell count).")
        ax.grid(True, alpha=0.25)
        ax.margins(0.08)                                      # (room for the big dots and their numbers at the edges)
        self.legend_room = per == "cell" and len(chosen) <= MAX_LEGEND_GROUPS and not self.var_density.get()      # (a legend, not the colour bar: its room is measured)
        self.place_axes()
        self.canvas.draw()
        self.remember_view()

    def rank_rows(self, codes, chosen, values, scale, average):
        """The groups that can be ranked (every group with cells, or with Exclude groups ticked, with at least that many): ([(group, [each gene's
        value], the product of those (linear), [each gene's cells' values], [each gene's quartiles, linear])], how many were too small, the least)."""
        lin = (lambda a: np.exp2(np.asarray(a, dtype=float)) - 1.0) if scale == "log" else (lambda a: np.asarray(a, dtype=float))
        ok = np.all([np.isfinite(vals) for vals in values], axis=0)
        least = self.min_plotted_cells() if self.var_exclude_small.get() else 1
        every, small = [], 0
        for g in chosen:
            m = ok & (codes == g)
            n = int(m.sum())
            if n == 0:
                continue
            if n < least:
                small += 1
                continue
            cells = [vals[m] for vals in values]
            gv = [group_value(c, scale, average) for c in cells]
            every.append((g, gv, float(np.prod(lin(gv))), cells, [np.percentile(lin(c), [25, 50, 75]) for c in cells]))
        return every, small, least

    def rank_keys(self, every, imputed, scale):
        """How the top groups are picked (Top groups by): (score(row, gene index), the score of a pair of genes (the product), the words for it). Each
        group's value (the mean, or the mean of log); or its total, the sum of its cells' linear values (puncta, for counts)."""
        what = "mean" if self.var_average.get() == "mean" else "mean of log"
        if self.var_rank_key.get() != "total":
            return (lambda r, k: r[1][k]), (lambda r: r[2]), what
        own = self.v.own
        continuous = imputed or (own is not None and not (own.kind == "counts" and own.normalization == "none"))
        lin = (lambda a: np.exp2(np.asarray(a, dtype=float)) - 1.0) if scale == "log" else (lambda a: np.asarray(a, dtype=float))
        totals = {id(r): [float(lin(c).sum()) for c in r[3]] for r in every}
        return (lambda r, k: totals[id(r)][k]), (lambda r: float(np.prod(totals[id(r)]))), (("total CPM" if imputed else "total expression") if continuous else "total puncta")

    def hist_bins(self):
        try:
            return min(max(int(self.var_hist_bins.get().strip()), 2), 500)
        except ValueError:
            return HIST_BINS

    @in_view(0)
    def plot_top_hist(self, level, codes, chosen, uniques, genes, values, imputed, scale):
        """Histogram curves: for each gene a graph (one above the other), with a curve for each of the top groups (ranked as for the bars: by the gene's
        value, or with two genes by the product, or With two genes: By gene, each its own). The height is the number of cells in the bin, not a share,
        so a small group's curve is low. Along x the expression, on the scale chosen."""
        average, n_top = self.var_average.get(), self.top_n()
        pair = len(genes) == 2
        by_gene = pair and self.var_rank_by.get() == "gene"
        level_name = self.v.level_names[level]
        self.plot_property = None
        self.plot_level = level_name
        self.plot_scale = "log" if scale == "log" else "linear"
        self.plot_genes = list(genes) + ["top", "histograms"] + (["by_gene"] if by_gene else [])
        self.plot_source = "imputed_genes" if imputed else "panel_genes" if self.v.own is None else None
        self.plot_groups = None
        every, small, least = self.rank_rows(codes, chosen, values, scale, average)
        total = len(every)
        fig, ax = self.fig, self.ax
        if self.cax is not None:
            self.cax.remove()
            self.cax = None
        self.clear_placeholder()
        ax.clear()
        ax.set_axis_on()
        self.home_view = None
        logy = self.var_hist_logy.get()
        weighted = self.var_hist_weight.get() == "puncta"
        self.plot_key = ("expression_hist", self.plot_scale, len(genes), logy, weighted)
        if weighted:
            self.plot_genes = self.plot_genes + ["puncta"]
        self.hover = None
        self.hover_group = None
        what = "mean" if average == "mean" else "mean of log"
        if not every:
            self.table = None
            self.legend_room = False
            ax.set_axis_off()
            self.canvas.draw()
            self.var_status.set(f"No {level_name.lower()} has {least} cells with a value of {' and '.join(genes)}.")
            return
        own = self.v.own
        continuous = imputed or (own is not None and not (own.kind == "counts" and own.normalization == "none"))
        mass = ("total CPM" if imputed else "total expression") if continuous else "puncta"     # (what a weighted bin adds up: puncta for counts; imputed genes are about CPM)
        lin = (lambda a: np.exp2(np.asarray(a, dtype=float)) - 1.0) if scale == "log" else (lambda a: np.asarray(a, dtype=float))
        score, pair_score, word = self.rank_keys(every, imputed, scale)
        if by_gene or not pair:
            lists = [sorted(every, key=lambda r, k=k: -score(r, k))[:n_top] for k in range(len(genes))]
            ranked_on = [f"{word} {g}" for g in genes]
        else:
            top = sorted(every, key=lambda r: -pair_score(r))[:n_top]
            lists = [top, top]
            ranked_on = [f"{word} {genes[0]} × {word} {genes[1]}"] * 2
        if pair:
            self.ax2 = fig.add_axes(ax.get_position())
        axes = [ax, self.ax2] if pair else [ax]
        # (curves on top of each other need colors far apart, not the groups' own, which can be alike: one of a set of distinct colors for each group,
        # the same group the same color in both graphs)
        from matplotlib import colormaps
        order = list(dict.fromkeys(r[0] for rows in lists for r in rows))
        cmap = colormaps["tab10" if len(order) <= 10 else "tab20"]
        color_of = lambda g: hexcolor(np.array(cmap(order.index(g) % cmap.N)[:3]) * 255) if len(order) <= 20 else hexcolor(rank_color(order.index(g)))      # noqa: E731
        own = self.v.own
        continuous = imputed or (own is not None and not (own.kind == "counts" and own.normalization == "none"))
        unit = units(imputed, scale, own)
        mass = ("total CPM" if imputed else "total expression") if continuous else "puncta"     # (what a weighted bin adds up: puncta for counts; imputed genes are about CPM)
        lin = (lambda a: np.exp2(np.asarray(a, dtype=float)) - 1.0) if scale == "log" else (lambda a: np.asarray(a, dtype=float))
        table = {"gene": [], "rank": [], level_name: [], "cells in the group": [], "bin from": [], "bin to": [], "cells": [], mass: []}
        for k, (a, rows) in enumerate(zip(axes, lists)):
            everything = np.concatenate([r[3][k] for r in rows])
            edges = self.hist_edges(everything, not continuous, scale, self.hist_bins())
            centers = (edges[:-1] + edges[1:]) / 2
            if not continuous and scale == "log":           # (bins of whole counts: each curve's point at its counts' middle, as log2(1 + count): 0 at 0)
                centers = np.log2(1.0 + ((np.exp2(edges[:-1]) - 1.0) + (np.exp2(edges[1:]) - 1.0)) / 2)
            for rank, r in enumerate(rows, 1):
                counts, _e = np.histogram(r[3][k], bins=edges)
                sums, _e = np.histogram(r[3][k], bins=edges, weights=lin(r[3][k]))      # (each cell counts for its own linear value)
                name = str(uniques[r[0]]).strip()
                a.plot(centers, sums if weighted else counts, color=color_of(r[0]), linewidth=1.6, alpha=0.9, label=f"{textwrap.shorten(name, 40, placeholder='...')} ({len(r[3][k]):,}" + (f", {sums.sum():,.0f})" if weighted else ")"))
                for lo_, hi_, c, m in zip(edges[:-1], edges[1:], counts, sums):
                    for key, val in (("gene", genes[k]), ("rank", rank), (level_name, name), ("cells in the group", len(r[3][k])),
                                     ("bin from", lo_), ("bin to", hi_), ("cells", int(c)), (mass, float(m))):
                        table[key].append(val)
            a.set_xlabel(f"{genes[k]} ({unit})")
            a.set_ylabel(f"{mass if weighted else 'cells'} in the bin" + (" (log scale)" if logy else ""))
            if logy:                                         # (symmetric log: 0 to 1 is straight, then decades, so that an empty bin is at the foot, not off the graph)
                from matplotlib.ticker import FuncFormatter
                a.set_yscale("symlog", linthresh=1.0, linscale=0.5)
                a.yaxis.set_major_formatter(FuncFormatter(lambda y, _p: f"{y:,.0f}"))
            a.set_ylim(bottom=0)
            a.grid(True, alpha=0.25)
            n_each = len(rows)
            shown = f"top {n_each} of {total}" if total > n_each else f"all {total}"
            a.set_title(f"{genes[k]}: the {shown} {plural(level_name)} by {ranked_on[k]}" if by_gene or not pair or k == 0 else genes[k], fontsize=10)
            if by_gene or k == 0:
                a.legend(loc="upper left", bbox_to_anchor=(1.01, 1.0), fontsize=8, frameon=True, title=f"{level_name} (cells" + (f", {mass})" if weighted else ")"), title_fontsize=8)
        if pair and not by_gene:
            ax.set_title(f"{genes[0]} and {genes[1]}: the {shown} {plural(level_name)} by {ranked_on[0]}\n{genes[0]}", fontsize=10)
        self.table = pd.DataFrame(table)
        self.pluses = ax.scatter([], [], marker="+", c="black", s=40, linewidths=0.9, animated=True, zorder=5)
        self.tip = ax.annotate("", xy=(0, 0), xytext=(14, 14), textcoords="offset points", fontsize=9, animated=True, zorder=6,
                               bbox={"boxstyle": "round,pad=0.3", "fc": "#ffffe0", "ec": "#888888"}, annotation_clip=False)
        self.tip.set_visible(False)
        self.legend_room = True
        self.place_axes()
        self.canvas.draw()
        self.remember_view()
        cells = sum(len(r[3][0]) for r in {id(r): r for rows in lists for r in rows}.values())
        height = (f"the {mass} of the bin's cells (cells × their {'CPM' if imputed else 'value' if continuous else 'count'}), so the curves show where each group's signal comes from" if weighted
                  else "the number of cells, so a small group's curve is low")
        self.var_status.set(f"Histograms of the {shown} {plural(level_name)}{' for each gene' if by_gene else ''} ({cells:,} cells): the height is "
                            f"{height}." + (f" {small} with fewer than {least} cells left out." if small else ""))

    @in_view(0)
    def plot_top_groups(self, level, codes, chosen, uniques, genes, values, imputed, scale, style):
        """The groups with the highest value (the mean, or the mean of log: Each group's value) of one gene, highest first, as bars (the group's value)
        or violins (how its cells spread, a line at their median and a diamond at the group's value; as wide as the square root of the group's cell count
        allows, with Violin width by number of cells). Two genes: either a pair for each group (ranked by the product of the two values), or a top list
        for each gene, one under the other (With two genes: By gene); a color for each gene."""
        average, n_top = self.var_average.get(), self.top_n()
        pair = len(genes) == 2
        by_gene = pair and self.var_rank_by.get() == "gene"
        level_name = self.v.level_names[level]
        self.plot_property = None
        self.plot_level = level_name
        self.plot_scale = "log" if scale == "log" else "linear"
        self.plot_genes = list(genes) + ["top", style] + (["by_gene"] if by_gene else [])
        self.plot_source = "imputed_genes" if imputed else "panel_genes" if self.v.own is None else None
        self.plot_groups = None
        lin = (lambda a: np.exp2(np.asarray(a, dtype=float)) - 1.0) if scale == "log" else (lambda a: np.asarray(a, dtype=float))
        every, small, least = self.rank_rows(codes, chosen, values, scale, average)
        total = len(every)
        fig, ax = self.fig, self.ax
        if self.cax is not None:
            self.cax.remove()
            self.cax = None
        self.clear_placeholder()
        ax.clear()
        ax.set_axis_on()
        self.home_view = None
        self.plot_key = ("expression1", style, self.plot_scale, self.var_horizontal.get(), by_gene)
        self.hover = None
        self.hover_group = None
        self.legend_room = False
        what = "mean" if average == "mean" else "mean of log"
        score, pair_score, word = self.rank_keys(every, imputed, scale)
        if by_gene:
            ranked_on = word
        else:
            ranked_on = f"{word} {genes[0]} × {word} {genes[1]}" if pair else f"{word} {genes[0]}"
        if not every:
            self.table = None
            ax.set_axis_off()
            self.canvas.draw()
            self.var_status.set(f"No {level_name.lower()} has {least} cells with a value of {' and '.join(genes)}.")
            return
        horiz = self.var_horizontal.get()                   # (the groups down the side, the highest at the top, and the values across)
        position = {g: i for i, g in enumerate(chosen)}
        palette = getattr(self.v, "group_rgb", None) if self.v.mode == "all" and level == self.v.level else None
        color_of = lambda r: hexcolor(palette[r[0]] if palette is not None and r[0] < len(palette) else rank_color(position[r[0]]))      # noqa: E731
        # what is drawn: for each gene, (its rows, their places along the groups' axis, their colors, the room of each)
        draws = []
        if by_gene:                                         # (a block of rows for each gene, a row's gap between; across: a heading row above each)
            blocks = [sorted(every, key=lambda r, k=k: -score(r, k))[:n_top] for k in range(len(genes))]
            start = 0
            for k, blk in enumerate(blocks):
                first = start + (1 if horiz else 0)
                draws.append((k, blk, first + np.arange(len(blk), dtype=float), [PAIR_COLORS[k]] * len(blk), 0.8, start))
                start = first + len(blk) + (0 if horiz else 1)
            shown_rows = [r for blk in blocks for r in blk]
        else:
            rows = sorted(every, key=lambda r: -pair_score(r) if pair else -score(r, 0))[:n_top]
            x = np.arange(len(rows), dtype=float)
            for k in range(len(genes)):
                draws.append((k, rows, x + ((-0.2, 0.2)[k] if pair else 0.0), [PAIR_COLORS[k]] * len(rows) if pair else [color_of(r) for r in rows],
                              0.4 if pair else 0.8, None))
            shown_rows = rows
        most = max(len(r[3][0]) for r in shown_rows)
        unit = units(imputed, scale, self.v.own)
        rng = np.random.default_rng(0)
        pt = (lambda pos, val: (val, pos)) if horiz else (lambda pos, val: (pos, val))      # (a point: (position, value) as (x, y))

        def describe(r):
            lines = [str(uniques[r[0]]).strip(), f"{len(r[3][0]):,} cells"]
            for k, gene in enumerate(genes):
                q = r[4][k]
                lines.append(f"{what} {gene}: {both_scales(r[1][k], scale)}")
                lines.append(f"    median {q[1]:,.4g} (middle half {q[0]:,.4g} to {q[2]:,.4g}), linear")
            if pair:
                lines.append(f"product (linear): {r[2]:,.4g}")
            return "\n".join(lines)

        hx, hy, hrows = [], [], []                          # (the points the pointer finds: each bar's end or violin's diamond, and its row)
        boxes = []                                          # (... and the box round each bar or violin, (x0, x1, y0, y1): the pointer anywhere on it finds it)
        ticks, tick_names = [], []
        for k, rows_k, xs, colors, slot, _head in draws:
            dots = np.array([r[1][k] for r in rows_k])
            counts = np.array([len(r[3][k]) for r in rows_k])
            if style == "violin":
                widths = slot * np.maximum(np.sqrt(counts / most), MIN_VIOLIN_WIDTH) if self.var_violin_cells.get() else np.full(len(rows_k), slot)
                if pair and not by_gene:                    # (a pair's two violins side by side at their own width: thin ones stay together)
                    xs = np.arange(len(rows_k), dtype=float) + (-1 if k == 0 else 1) * widths / 2
                shapes = [r[3][k] if len(r[3][k]) <= VIOLIN_MAX_CELLS else rng.choice(r[3][k], VIOLIN_MAX_CELLS, replace=False) for r in rows_k]
                flat = [len(np.unique(sh)) < 2 for sh in shapes]          # (all the same value: no shape to draw, a line at it)
                drawn = [i for i, f in enumerate(flat) if not f]
                if drawn:
                    parts = ax.violinplot([shapes[i] for i in drawn], positions=xs[drawn], widths=widths[drawn], showextrema=False, showmedians=True,
                                          orientation="horizontal" if horiz else "vertical")
                    for body, i in zip(parts["bodies"], drawn):
                        body.set_facecolor(colors[i])
                        body.set_edgecolor(darker(colors[i]))
                        body.set_alpha(0.75)
                    parts["cmedians"].set_color("black")
                    parts["cmedians"].set_linewidth(1.2)
                for i in np.flatnonzero(flat):
                    (ax.vlines if horiz else ax.hlines)(shapes[i][0], xs[i] - widths[i] * 0.4, xs[i] + widths[i] * 0.4, colors=darker(colors[i]), linewidth=2)
                ax.scatter(*pt(xs, dots), marker="D", c="white", edgecolors="black", s=24 if pair and not by_gene else 28, linewidths=0.9, zorder=4)
            elif horiz:
                ax.barh(xs, dots, height=slot * 0.92, color=colors, edgecolor=[darker(c) for c in colors], linewidth=0.6)
            else:
                ax.bar(xs, dots, width=slot * 0.92, color=colors, edgecolor=[darker(c) for c in colors], linewidth=0.6)
            if style == "violin":
                half = widths / 2
                lo = np.array([float(np.min(r[3][k])) for r in rows_k])
                hi = np.array([float(np.max(r[3][k])) for r in rows_k])
            else:
                half = np.full(len(rows_k), slot * 0.46)
                lo, hi = np.minimum(dots, 0.0), np.maximum(dots, 0.0)
            for j in range(len(rows_k)):
                a, b = xs[j] - half[j], xs[j] + half[j]
                boxes.append((lo[j], hi[j], a, b) if horiz else (a, b, lo[j], hi[j]))
            px, py = pt(xs, dots)
            hx.extend(px)
            hy.extend(py)
            hrows.extend(rows_k)
            if by_gene or k == 0:
                ticks.extend(np.round(xs) if not by_gene else xs)
                tick_names.extend(str(uniques[r[0]]).strip() for r in rows_k)
        low, high = min(ticks) - 0.7, max(ticks) + 0.7
        if by_gene:                                         # (each block's heading: the gene, in its color)
            from matplotlib.transforms import blended_transform_factory
            for k, rows_k, xs, _c, _s, head in draws:
                label = f"{genes[k]}: top {len(rows_k)} by {word}"
                if horiz:
                    ax.text(0.01, head, label, transform=blended_transform_factory(ax.transAxes, ax.transData), ha="left", va="center",
                            fontsize=10, fontweight="bold", color=darker(PAIR_COLORS[k], 0.8))
                    if head > 0:
                        ax.axhline(head - 0.5, color="#bbbbbb", linewidth=0.8)
                else:
                    ax.text(float(np.mean(xs)), 0.985, label, transform=blended_transform_factory(ax.transData, ax.transAxes), ha="center", va="top",
                            fontsize=10, fontweight="bold", color=darker(PAIR_COLORS[k], 0.8))
                    if head > 0:
                        ax.axvline(head - 1, color="#bbbbbb", linewidth=0.8)
            low = min(low, -0.7)
        elif pair:
            from matplotlib.patches import Patch
            ax.legend(handles=[Patch(facecolor=c, edgecolor=darker(c), label=g) for c, g in zip(PAIR_COLORS, genes)], loc="lower right" if horiz else "upper right", fontsize=9)
        value_label = f"{'' if style == 'violin' else what + ' '}{genes[0] if not pair else 'expression'} ({unit})"
        if horiz:
            ax.set_xlabel(value_label)
            ax.set_yticks(ticks)
            ax.set_yticklabels([textwrap.shorten(f, 60, placeholder="...") for f in tick_names], fontsize=LABEL_FONT_SIZE + 1)
            ax.set_ylim(high, low)                              # (the highest group at the top)
            if style == "bar":
                ax.set_xlim(left=0)
            ax.margins(x=0.06)
            ax.grid(True, axis="x", alpha=0.25)
        else:
            ax.set_ylabel(value_label)
            ax.set_xticks(ticks)
            ax.set_xticklabels([textwrap.shorten(f, 40, placeholder="...") for f in tick_names], rotation=40, ha="right", rotation_mode="anchor", fontsize=LABEL_FONT_SIZE + 1)
            ax.set_xlim(low, high)
            if style == "bar":
                ax.set_ylim(bottom=0)
            ax.margins(y=0.12 if by_gene else 0.06)          # (room for the headings at the top)
            ax.grid(True, axis="y", alpha=0.25)
        n_each = len(draws[0][1])
        shown = f"the top {n_each} of {total}" if total > n_each else f"all {total}"
        if style == "violin":
            note = f"violin: the cells' values, line at the median; diamond: the group's {what}" + ("; width: square root of the cells" if self.var_violin_cells.get() else "")
        else:
            note = f"bar: the group's {what}"
        if by_gene:
            headline = f"{' and '.join(genes)}: {shown} {plural(level_name)} for each gene, by {word}"
        else:
            headline = f"{' and '.join(genes)}: {shown} {plural(level_name)} by {ranked_on}"
        ax.set_title(textwrap.fill(headline, 70) + "\n" + textwrap.fill(f"({note})", 80), fontsize=10)
        self.hover = {"kind": "genes", "x": np.array(hx), "y": np.array(hy), "boxes": np.array(boxes, dtype=float), "names": [str(uniques[r[0]]).strip() for r in hrows],
                      "text": [describe(r) for r in hrows], "level": level, "labels": [uniques[r[0]] for r in hrows]}
        if by_gene:                                          # (one row for each bar or violin: the gene, its rank, the group)
            table = {"gene": [], "rank": [], level_name: [], "cells": [], what: [], f"{what}, log2(1 + x)": [], "median": [],
                     "25th percentile": [], "75th percentile": []}
            for k, rows_k, *_rest in draws:
                for rank, r in enumerate(rows_k, 1):
                    value = float(lin(r[1][k]))
                    for key, val in (("gene", genes[k]), ("rank", rank), (level_name, str(uniques[r[0]]).strip()), ("cells", len(r[3][k])), (what, value),
                                     (f"{what}, log2(1 + x)", float(core.log2p1(value))), ("median", r[4][k][1]), ("25th percentile", r[4][k][0]),
                                     ("75th percentile", r[4][k][2])):
                        table[key].append(val)
        else:
            table = {"rank": np.arange(1, len(shown_rows) + 1), level_name: [str(uniques[r[0]]).strip() for r in shown_rows], "cells": [len(r[3][0]) for r in shown_rows]}
            for k, gene in enumerate(genes):
                dots = [r[1][k] for r in shown_rows]
                table.update({f"{what} {gene}": lin(dots), f"{what} {gene}, log2(1 + x)": core.log2p1(lin(dots)),
                              f"median {gene}": [r[4][k][1] for r in shown_rows], f"25th percentile {gene}": [r[4][k][0] for r in shown_rows],
                              f"75th percentile {gene}": [r[4][k][2] for r in shown_rows]})
            if pair:
                table[f"{ranked_on} (linear)"] = [pair_score(r) for r in shown_rows]
        self.table = pd.DataFrame(table)
        self.pluses = ax.scatter([], [], marker="+", c="black", s=40, linewidths=0.9, animated=True, zorder=5)
        self.tip = ax.annotate("", xy=(0, 0), xytext=(14, 14), textcoords="offset points", fontsize=9, animated=True, zorder=6,
                               bbox={"boxstyle": "round,pad=0.3", "fc": "#ffffe0", "ec": "#888888"}, annotation_clip=False)
        self.tip.set_visible(False)
        self.place_axes()
        self.canvas.draw()
        self.remember_view()
        cells = sum(len(r[3][0]) for r in {id(r): r for r in shown_rows}.values())
        self.var_status.set(f"{shown[:1].upper()}{shown[1:]} {plural(level_name)}{' for each gene' if by_gene else ''} by {ranked_on} ({cells:,} cells)."
                            + (f" {small} with fewer than {least} cells left out." if small else "")
                            + f" Hover a {'violin' if style == 'violin' else 'bar'} for its group.")

    # ---- Selectivity: every gene's mean in one group against how much higher it is than in the other groups

    @shows_working
    def selectivity(self):
        v = self.v
        level = self.level()
        codes, uniques = v.category_codes(level)
        entries = split_entries(self.var_groups.get())
        if not entries:
            self.groups_entry.configure(foreground="red")
            self.show_groups_hint("Enter a group number or name.")
            self.var_status.set("Enter a group on this tab: Selectivity compares it with the others.")
            return
        chosen, bad = match_groups(entries, uniques)
        if bad or not chosen:
            missing = ", ".join(str(b) for b in bad) if bad else entries[0]
            self.groups_entry.configure(foreground="red")
            self.show_groups_hint(f"There is no {self.v.level_names[level].lower()} {missing} in this run. Check the Group type, or the number.")
            self.var_status.set(f"No {self.v.level_names[level].lower()} named {missing} in this run.")
            return
        note_source = ""
        if not self.ensure_source("selectivity"):
            note_source = " The imputed genes are not available: Panel gene is used."
        imputed = self.imputed("selectivity")
        if not imputed and not v.has_counts:
            self.var_status.set("No raw counts on this dataset (layers['counts'] missing).")
            return
        target = list(dict.fromkeys(int(c) for c in chosen))          # (a group named twice counts once)
        counts = np.bincount(codes[codes >= 0], minlength=len(uniques))
        total = int(counts[target].sum())
        if total < MIN_GROUP_CELLS:
            what = "This group has" if len(target) == 1 else "These groups have"
            self.groups_entry.configure(foreground="red")
            self.show_groups_hint(f"{what} only {total} cells in this run; at least {MIN_GROUP_CELLS} are needed.")
            self.var_status.set(f"{what} only {total} cells in this run: at least {MIN_GROUP_CELLS} are needed.")
            return
        scope, scope_text = None, ""
        if self.var_scope.get() == "radius":
            if self.radius_mm() is None:
                self.radius_entry.configure(foreground="red")
                self.var_status.set("Enter the radius in mm (a number above 0), or choose All project cells.")
                return
            scope = self.scope_for(level, codes, target)
            if scope is None:
                self.var_status.set("The positions of this group's cells are not known, so there is no centroid: choose All project cells.")
                return
            near = np.bincount(codes[(codes >= 0) & scope["mask"]], minlength=len(uniques))
            if not other_group_sizes(near, target):
                self.var_status.set(f"No other group has {MIN_GROUP_CELLS} cells within {scope['radius']:g} mm of the centroid "
                                    f"({scope['near']:,} other cells there): use a larger radius.")
                return
            scope_text = f"within {scope['radius']:g} mm of its centroid" + (" on each side" if scope["sides"] > 1 else "")
        meta = dict(level=level, target=target, uniques=uniques, imputed=imputed, scope_text=scope_text,
                    note=(f" ({len(target)} groups combined)" if len(target) > 1 else "") + note_source)
        data = self.ensure_means(imputed, meta, scope)
        if data is not None:
            self.finish_means(data, meta)

    def ensure_means(self, imputed, meta, scope=None):
        """The mean of every gene in every group, for every group type at once (so that changing the group type needs no new read): from memory,
        else from the file saved for this run, else read now in the background (None is returned and the plot follows when it is done).
        With a `scope` (Radius from centroid) only its cells are counted (the others are given no group), only for the group type asked
        for, and nothing is saved: it is for one group and one radius. Only the last such read is kept in memory."""
        v = self.v
        by_level = {k: v.category_codes(k) for k in (self.level_keys if scope is None else [meta["level"]])}
        if scope is not None:
            by_level = {k: (np.where(scope["mask"], c, -1), u_) for k, (c, u_) in by_level.items()}
        digest = hashlib.md5(core._index_fingerprint(v.adata.obs_names).encode())
        for k, (c, _u) in by_level.items():
            digest.update(k.encode() + c.astype(np.int32).tobytes())
        fingerprint = digest.hexdigest()[:16]                  # (the cells, and the group each is in at every level)
        key = (imputed, fingerprint, scope is not None)
        if key in self.means_cache:
            return self.means_cache[key]
        if scope is not None:
            for old in [k for k in self.means_cache if k[2]]:
                del self.means_cache[old]
        uniques_of = {k: np.asarray([str(u) for u in u_], dtype=str) for k, (_c, u_) in by_level.items()}
        counts_of = {k: np.bincount(c[c >= 0], minlength=len(by_level[k][1])) for k, (c, _u) in by_level.items()}
        if imputed:
            source = v.imputed_state["adata"]
            path = source.filename
            positions = core.cell_positions(v.adata.obs_names, source.obs_names)
            if scope is not None:
                positions = np.where(scope["mask"], positions, -1)        # (the cells out of it are not read at all)
            names = source.var["gene_symbol"].astype(str).to_numpy()
            disk = core.CACHE_DIR / f"analyze_means_{fingerprint}.npz"
            loaded = load_saved_means(disk, uniques_of) if scope is None else None
            if loaded is not None:
                self.means_cache[key] = loaded
                return loaded
            level_codes = {k: (c, len(u_)) for k, (c, u_) in by_level.items()}

            def work(progress, cancelled):
                means = group_means_imputed(path, positions, level_codes, progress, cancelled)
                if means is None:
                    return None
                data = {"names": names, "levels": {k: {"means": means[k], "uniques": uniques_of[k], "counts": counts_of[k]} for k in means}}
                if scope is None:
                    save_means(disk, data)
                return data
        else:
            names = v.adata.var["gene_symbol"].astype(str).to_numpy()
            if v.atlas_counts is not None:                          # (a project without a UMAP: the counts are read from the atlas's file, block by block)
                means_of = lambda c, n: v.atlas_counts.group_means(c, n)
            else:
                matrix = v.adata.layers["counts"] if v.own is None else None
                means_of = (lambda c, n: group_means_panel(matrix, c, n)) if v.own is None else v.own.group_means      # (a dataset of the user's own: its normalized values)

            every_level = getattr(v.own, "group_means_levels", None)          # (a sequencing dataset: read from the disk once for all the levels, and kept)
            disk = v.own.means_file(fingerprint) if every_level is not None else None
            loaded = load_saved_means(disk, uniques_of) if disk is not None and scope is None else None
            if loaded is not None:
                self.means_cache[key] = loaded
                return loaded

            def work(progress, cancelled):
                if every_level is not None:
                    means = every_level({k: (c, len(u_)) for k, (c, u_) in by_level.items()}, progress, cancelled)
                    if means is None:
                        return None
                    data = {"names": names, "levels": {k: {"means": means[k], "uniques": uniques_of[k], "counts": counts_of[k]} for k in means}}
                    if scope is None:
                        save_means(disk, data)
                    return data
                return {"names": names, "levels": {k: {"means": means_of(c, len(u_)), "uniques": uniques_of[k], "counts": counts_of[k]}
                                                   for k, (c, u_) in by_level.items()}}
        self.start_means(work, key, meta)
        return None

    def start_means(self, work, key, meta):
        """Read the means in a background thread (the window keeps going; Analyze is Cancel meanwhile), then draw."""
        state = {"cancel": False, "progress": 0.0, "done": False, "result": None, "error": None}
        self.job = state

        def run():
            try:
                state["result"] = work(lambda f: state.__setitem__("progress", f), lambda: state["cancel"])
            except BaseException as e:
                state["error"] = e
            state["done"] = True

        threading.Thread(target=run, daemon=True).start()
        self.btn_analyze.config(text="Cancel")
        label = ("the imputed genes" + (" of the cells within the radius" if meta.get("scope_text") else " (the first time for this run: a minute or two)")
                 if meta["imputed"] else "the genes")
        started = time.perf_counter()

        def poll():
            if not state["done"]:
                report = f"Reading {label}: {state['progress'] * 100:.0f}%  ({time.perf_counter() - started:.0f} s)"
                self.var_status.set(report)
                self.working.config(text="Working..."+"\n\n"+report.replace(" (the first", "\n(the first")+"\n\nClick Cancel to stop.", justify=tk.CENTER)       # (on the graph too: that is where the eye is)
                self.top.after(300, poll)
                return
            self.job = None
            self.working.config(text="Working...")
            self.btn_analyze.config(text="Analyze")
            if state["error"] is not None:
                self.var_status.set(f"Could not read the genes: {state['error']}")
            elif state["result"] is None:
                self.var_status.set("Cancelled.")
            else:
                self.means_cache[key] = state["result"]
                self.finish_means(state["result"], meta)

        poll()

    def finish_means(self, data, meta):
        self.sel = dict(meta, data=data)
        self.plot_selectivity()

    @in_view(1)
    def plot_selectivity(self):
        s = self.sel
        level, target, uniques, imputed = s["level"], s["target"], s["uniques"], s["imputed"]
        data = s["data"]
        means, counts = data["levels"][level]["means"], data["levels"][level]["counts"]
        n_others = max(len(other_group_sizes(counts, target)), 1)
        k = other_groups_used(self.var_slider.get(), n_others)
        x, y, used = selectivity_values(means, counts, target, k)
        smallest = other_group_sizes(counts, target)[used - 1] if used else 0
        keep = np.isfinite(x) & np.isfinite(y) & (x > 0)
        all_names = data["names"]
        names, x, y = all_names[keep], x[keep], y[keep]
        fig, ax = self.fig, self.ax
        if self.cax is not None:
            self.cax.remove()
            self.cax = None
        self.clear_placeholder()
        ax.clear()
        ax.set_axis_on()
        self.plot_level = self.v.level_names[level]
        self.plot_scale = None
        self.plot_genes = None                              # (a selectivity plot is of every gene: the names have its groups instead)
        self.plot_property = None
        self.plot_groups = [group_number(uniques[t]) for t in target_list(target)]
        self.home_view = None
        self.plot_key = ("selectivity",)
        self.hover = None
        self.hover_group = None
        label = " + ".join(str(uniques[t]).strip() for t in target_list(target))
        ax.scatter(x, y, s=SELECTIVITY_DOT_AREA[bool(imputed)], c="#3b6ea8", alpha=0.7, linewidths=0, rasterized=True)
        ax.axhline(1.0, color="gray", linestyle="--", linewidth=0.8)
        ax.set_xscale("log")
        ax.set_yscale("log")
        marked, not_in_data, not_shown = [], [], []
        position = {str(n).casefold(): i for i, n in enumerate(names)}
        in_dataset = {str(n).casefold() for n in all_names}
        for g in core.parse_gene_names(self.var_sel_genes.get()):
            if g.casefold() in position:
                marked.append(position[g.casefold()])
            elif g.casefold() in in_dataset:
                not_shown.append(g)
            else:
                not_in_data.append(g)
        if not_in_data:
            self.sel_genes_entry.configure(foreground="red")
        if marked:
            ax.scatter(x[marked], y[marked], s=46, c=MARK_COLOR, linewidths=0.6, edgecolors="white", zorder=4)
            for i in marked:
                ax.annotate(names[i], (x[i], y[i]), xytext=(6, 4), textcoords="offset points", fontsize=LABEL_FONT_SIZE + 1, fontweight="bold",
                            color=MARK_COLOR, zorder=5)
        named = np.flatnonzero(y > LABEL_RATIO)                                            # (every gene whose ratio is above LABEL_RATIO is named)
        for i in named:
            if i not in marked:
                ax.annotate(names[i], (x[i], y[i]), xytext=(5, 3), textcoords="offset points", fontsize=LABEL_FONT_SIZE, color="#1d3b5c")
        own = self.v.own
        unit = ("mean imputed expression (≈CPM)" if imputed else "mean normalized expression" if own is not None and not (own.kind == "counts" and own.normalization == "none")
                else "mean count per cell")
        ax.set_xlabel(f"{unit} in {label}")
        ax.set_ylabel(textwrap.fill(f"ratio to the highest of the {used} largest other {plural(self.v.level_names[level])}", 42))
        scope_text = s.get("scope_text", "")
        ax.set_title(textwrap.fill(f"{len(x):,} genes: {label}" + (f", against the cells {scope_text}" if scope_text else ""), 60))
        ax.grid(True, alpha=0.25, which="both")
        self.hover = {"kind": "genes", "x": x, "y": y, "names": names}
        self.table = pd.DataFrame({"gene": names, ax.get_xlabel().replace("\n", " "): x, ax.get_ylabel().replace("\n", " "): y})
        self.pluses = ax.scatter([], [], marker="+", c="black", s=40, linewidths=0.9, animated=True, zorder=5)
        self.tip = ax.annotate("", xy=(0, 0), xytext=(14, 14), textcoords="offset points", fontsize=9, animated=True, zorder=6,
                               bbox={"boxstyle": "round,pad=0.3", "fc": "#ffffe0", "ec": "#888888"}, annotation_clip=False)
        self.tip.set_visible(False)
        ax.margins(0.08)
        self.legend_room = False
        self.place_axes()
        self.canvas.draw()
        self.remember_view()
        dropped = int((~keep).sum())
        extra = ""
        if not_in_data:
            extra += f" Not in the dataset: {', '.join(not_in_data)}."
        if not_shown:
            extra += f" None in {label}, so not on the graph: {', '.join(not_shown)}."
        self.var_status.set(f"{len(x):,} genes plotted" + (f" ({dropped:,} with none in {label} are left out)" if dropped else "")
                            + f", each against the {used} largest other {plural(self.v.level_names[level])}" + (f" {scope_text}" if scope_text else "")
                            + f" (at least {smallest:,} cells each). "
                            f"{len(named):,} with a ratio above {LABEL_RATIO:g} are named." + s.get("note", "") + extra
                            + " Scroll to zoom, double-click to reset; double-click an axis to set its range.")

    # ---- Group properties: a property of the cells (volume, transcripts...) for each group, its median and the middle half of its cells

    GROUPS_AXIS = "Groups (taxonomic)"

    def build_properties_tab(self):
        top = self.top
        page = ttk.Frame(self.tabs, padding=6)
        self.tabs.add(page, text="Group properties")
        self.add_tab_button(len(self.tab_buttons), "Group properties")
        self.prop_choices = self.property_choices()
        names = [c[1] for c in self.prop_choices]
        ttk.Label(page, text="X axis:", foreground="gray30").pack(anchor="w")
        self.var_prop_x = tk.StringVar(top, self.GROUPS_AXIS)
        self.prop_x_combo = ttk.Combobox(page, textvariable=self.var_prop_x, values=[self.GROUPS_AXIS] + names, state="readonly")
        self.prop_x_combo.pack(fill=tk.X, pady=(2, 0))
        self.prop_x_combo.bind("<<ComboboxSelected>>", lambda ev: self.prop_axes_changed())
        ttk.Label(page, text="Y axis:", foreground="gray30").pack(anchor="w", pady=(6, 0))
        self.var_prop = tk.StringVar(top, names[0] if names else "")
        self.prop_combo = ttk.Combobox(page, textvariable=self.var_prop, values=names, state="readonly" if names else "disabled")
        self.prop_combo.pack(fill=tk.X, pady=(2, 0))
        self.prop_combo.bind("<<ComboboxSelected>>", lambda ev: self.prop_axes_changed())
        self.var_prop_note = tk.StringVar(top, "")
        ttk.Label(page, textvariable=self.var_prop_note, foreground="gray30", wraplength=285, justify=tk.LEFT).pack(anchor="w", pady=(4, 0))
        self.var_prop_main = tk.BooleanVar(top, True)          # (the groups shown in the main window, to begin with: what this tab is mostly for)
        ttk.Checkbutton(page, text="Only the groups in the"+chr(10)+"main window", variable=self.var_prop_main).pack(anchor="w", pady=(8, 0))
        fewer = ttk.Frame(page)
        fewer.pack(anchor="w", pady=(4, 0))
        ttk.Label(fewer, text="Leave out groups with fewer than").pack(side=tk.LEFT)
        self.var_prop_min = tk.StringVar(top, str(MIN_PLOTTED_GROUP_CELLS))
        e = ttk.Entry(fewer, textvariable=self.var_prop_min, width=5)
        e.pack(side=tk.LEFT, padx=(4, 4))
        ttk.Label(fewer, text="cells").pack(side=tk.LEFT)
        e.bind("<Return>", lambda ev: self.properties())
        bar_box = ttk.LabelFrame(page, text="Dot and error bar", padding=(6, 2))
        bar_box.pack(fill=tk.X, pady=(8, 0))
        self.var_prop_bar = tk.StringVar(top, "iqr")
        for value, text in (("iqr", "Median, middle half of the cells (25–75%)"), ("sd", "Mean ± SD"), ("sem", "Mean ± SEM")):
            ttk.Radiobutton(bar_box, text=text, value=value, variable=self.var_prop_bar, command=self.prop_redraw).pack(anchor="w")
        order_box = ttk.LabelFrame(page, text="Groups in order of", padding=(6, 2))
        order_box.pack(fill=tk.X, pady=(8, 0))
        self.var_prop_order = tk.StringVar(top, "number")
        self.prop_order_radios = []
        for value, text in (("number", "Group number (taxonomic order)"), ("value", "Value (the dot), lowest to highest"), ("size", "Number of cells, largest first")):
            r = ttk.Radiobutton(order_box, text=text, value=value, variable=self.var_prop_order, command=self.prop_redraw)
            r.pack(anchor="w")
            self.prop_order_radios.append(r)
        self.var_prop_scale = tk.StringVar(top, "linear")
        self.var_prop_xscale = tk.StringVar(top, "linear")
        self.prop_xscale_radios = []
        for label, var, keep in (("Y scale:", self.var_prop_scale, None), ("X scale:", self.var_prop_xscale, self.prop_xscale_radios)):
            row = ttk.Frame(page)
            row.pack(anchor="w", pady=(8 if keep is None else 2, 0))
            ttk.Label(row, text=label, foreground="gray30", width=8).pack(side=tk.LEFT)
            for value, text in (("linear", "Linear"), ("log", "Log")):
                r = ttk.Radiobutton(row, text=text, value=value, variable=var, command=self.prop_redraw)
                r.pack(side=tk.LEFT, padx=(0, 12))
                if keep is not None:
                    keep.append(r)
        self.prop_last = None
        self.prop_axes_changed()

    def prop_axes_changed(self):
        """A property was chosen for an axis: the notes about them, and the boxes that are only for one kind of plot (the groups' order is for groups
        along x; the X scale for a property along x)."""
        self.prop_note()
        scatter = self.chosen_property("x") is not None
        for r in self.prop_order_radios:
            r.configure(state="disabled" if scatter else "normal")
        for r in self.prop_xscale_radios:
            r.configure(state="normal" if scatter else "disabled")

    def property_choices(self):
        """[(key, name on the menu, axis label)]: what this dataset has. The Allen and Zhuang brains: transcripts and genes per cell from the raw
        counts, and the cell's volume (Allen's 638850 brain, with its log2 file here); a dataset of the user's own: its numeric columns of the cells."""
        v = self.v
        if v.own is not None:
            return [(("number", c), c[:1].upper() + c[1:], c) for c in getattr(v.own, "numbers", [])]
        out = []
        if core.cell_volume_files(v.abc_cache) is not None:
            out.append((("volume",), "Cell volume (µm³)", "cell volume (µm³)"))
        if core.raw_counts_file(v.abc_cache) is not None:
            out.append((("transcripts",), "Transcripts per cell", "transcripts per cell (panel genes)"))
            out.append((("genes",), "Genes detected per cell", "genes detected per cell (panel genes)"))
        return out

    PROPERTY_NOTES = {
        "volume": "Cell volume: worked out from Allen's volume-normalized log2 file (1000 × count ÷ normalized value); 100 to 3,000 µm³ (Allen kept only those).",
        "transcripts": "Transcripts: the sum of the cell's raw counts over the panel's genes (500 in the Allen brain, 1,122 in the Zhuang brains).",
        "genes": "Genes detected: how many of the panel's genes have at least one count in the cell.",
    }

    def prop_note(self):
        if not self.prop_choices:
            self.var_prop_note.set("This dataset has no property of its cells to plot.")
            return
        notes = []
        for axis in ("y", "x"):
            c = self.chosen_property(axis)
            if c is not None:
                note = self.PROPERTY_NOTES.get(c[0][0], f"{c[1]}: a number for each cell, from the dataset's table of cells.")
                if note not in notes:
                    notes.append(note)
        self.var_prop_note.set("\n".join(notes))

    def chosen_property(self, axis="y"):
        """The property chosen for the axis (key, name, axis label), or None (for x: the groups)."""
        wanted = (self.var_prop if axis == "y" else self.var_prop_x).get()
        for c in self.prop_choices:
            if c[1] == wanted:
                return c
        return None

    def property_values(self, key):
        """Each run cell's value of a property (NaN where it is not known). Called in a thread."""
        v = self.v
        if key[0] == "number":
            return np.asarray(v.own.number_values(key[1]), dtype=float)
        if key[0] == "volume":
            got = core.cell_volumes(v.abc_cache)
            if got is None:
                raise ValueError("the cells' volumes are not available")
            labels, vals = got
        else:
            got = core.cell_totals(v.abc_cache)
            if got is None:
                raise ValueError("the raw counts file was not found")
            labels, vals = got[0], (got[1] if key[0] == "transcripts" else got[2])
        pos = labels.get_indexer(pd.Index(v.adata.obs_names))
        return np.where(pos >= 0, np.asarray(vals, dtype=float)[np.maximum(pos, 0)], np.nan)

    @shows_working
    def properties(self):
        v = self.v
        ychoice, xchoice = self.chosen_property("y"), self.chosen_property("x")
        if ychoice is None:
            self.var_status.set("This dataset has no property of its cells to plot.")
            return
        level = self.level_for(self.var_prop_main.get())
        picked = self.groups(level, self.var_prop_main.get())
        if picked is None:
            return
        wanted = [c for c in (ychoice, xchoice) if c is not None]
        missing = [c for c in wanted if c[0] not in self.prop_values]

        def plot():
            self.prop_last = (level, picked, ychoice, self.prop_values[ychoice[0]], xchoice, self.prop_values[xchoice[0]] if xchoice else None)
            self.prop_redraw()

        if not missing:
            plot()
            return
        if v.busy:
            self.var_status.set("The viewer is busy reading something: try again in a moment.")
            return
        what = " and ".join(c[1].lower() for c in missing)
        first = (" (the first time for this brain: a pass over the whole file, up to a minute or so; kept after that)"
                 if any(c[0][0] != "number" for c in missing) else "")

        def done(res):
            if isinstance(res, BaseException):
                self.var_status.set(f"Could not read {what}: {res}")
                return
            self.prop_values.update(res)
            plot()

        self.var_status.set(f"Reading {what}...{first}")
        if not v.job(f"Reading {what}...", lambda: {c[0]: self.property_values(c[0]) for c in missing}, done):
            self.var_status.set("The viewer is busy reading something: try again in a moment.")

    def prop_min_cells(self):
        try:
            return max(1, int(self.var_prop_min.get().strip()))
        except ValueError:
            return MIN_PLOTTED_GROUP_CELLS

    @shows_working
    def prop_redraw(self):
        """The same properties drawn again (another error bar, order or scale: nothing is read again)."""
        if self.prop_last is not None and self.tabs.index(self.tabs.select()) == 2:
            self.plot_properties(*self.prop_last)

    @staticmethod
    def prop_stats(vals):
        """A group's values: {n, median, q1, q3, mean, sd, sem}."""
        q1, med, q3 = np.percentile(vals, [25, 50, 75])
        sd = float(vals.std(ddof=1)) if len(vals) > 1 else 0.0
        return {"n": len(vals), "median": float(med), "q1": float(q1), "q3": float(q3), "mean": float(vals.mean()), "sd": sd, "sem": sd / np.sqrt(len(vals))}

    @staticmethod
    def prop_bar(stats, bar):
        """(dot, bar's low end, bar's high end) of each group, for the Dot and error bar choice."""
        if bar == "iqr":
            dot = np.array([s["median"] for s in stats])
            return dot, np.array([s["q1"] for s in stats]), np.array([s["q3"] for s in stats])
        dot = np.array([s["mean"] for s in stats])
        spread = np.array([s[bar] for s in stats])
        return dot, dot - spread, dot + spread

    @staticmethod
    def log_axis(axis):
        from matplotlib.ticker import LogFormatter
        axis.set_major_formatter(LogFormatter(labelOnlyBase=False))           # (plain numbers, not powers of ten)
        axis.set_minor_formatter(LogFormatter(labelOnlyBase=False, minor_thresholds=(2, 0.5)))

    @in_view(2)
    def plot_properties(self, level, picked, ychoice, yvalues, xchoice=None, xvalues=None):
        codes, chosen, uniques, _typed = picked
        scatter = xchoice is not None
        yscale = self.var_prop_scale.get()
        xscale = self.var_prop_xscale.get() if scatter else "linear"
        known = np.isfinite(yvalues) & ((yvalues > 0) if yscale == "log" else True)
        if scatter:                                # (the cells with both values: each group's two numbers are of the same cells)
            known &= np.isfinite(xvalues) & ((xvalues > 0) if xscale == "log" else True)
        rows = []                                  # (group, y stats, x stats or None, cells with no value)
        least = self.prop_min_cells()
        for g in chosen:
            m = codes == g
            use = m & known
            n = int(use.sum())
            if n < least:
                continue
            rows.append((g, self.prop_stats(yvalues[use]), self.prop_stats(xvalues[use]) if scatter else None, int(m.sum()) - n))
        bar = self.var_prop_bar.get()
        dot_word = "median" if bar == "iqr" else "mean"
        order = self.var_prop_order.get()
        if scatter or order == "number":
            def num(r):
                n = group_number(uniques[r[0]])
                return (0, int(n), "") if str(n).isdigit() else (1, 0, str(uniques[r[0]]))
            rows.sort(key=num)
        elif order == "value":
            rows.sort(key=lambda r: r[1][dot_word])
        else:
            rows.sort(key=lambda r: -r[1]["n"])
        fig, ax = self.fig, self.ax
        if self.cax is not None:
            self.cax.remove()
            self.cax = None
        self.clear_placeholder()
        ax.clear()
        ax.set_axis_on()
        ykey, yname, ylabel = ychoice
        short = lambda name: name.split(" (")[0]          # noqa: E731
        self.plot_level = self.v.level_names[level]
        self.plot_genes = self.plot_groups = None
        self.plot_scale = None
        self.plot_property = short(yname).replace(" ", "_").lower() + (f"_vs_{short(xchoice[1]).replace(' ', '_').lower()}" if scatter else "")
        self.home_view = None
        self.plot_key = ("properties", ykey, yscale) + ((xchoice[0], xscale) if scatter else ())
        self.hover = None
        self.hover_group = None
        level_name = self.v.level_names[level]
        if not rows:
            self.table = None
            ax.set_axis_off()
            self.canvas.draw()
            self.var_status.set(f"No {level_name.lower()} has {least} cells with a value" + (" of both properties." if scatter else f" of {yname.lower()}."))
            return
        palette = getattr(self.v, "group_rgb", None) if self.v.mode == "all" and level == self.v.level else None
        rank = {g: i for i, g in enumerate(chosen)}
        colors = [hexcolor(palette[r[0]] if palette is not None and r[0] < len(palette) else rank_color(rank[r[0]])) for r in rows]
        ydot, ylo, yhi = self.prop_bar([r[1] for r in rows], bar)
        if yscale == "log":                        # (a bar reaching 0 or below: cut at the lowest value a log axis can show here)
            ylo = np.maximum(ylo, np.nanmin(yvalues[known]) * 0.5)
        many = len(rows) > 150
        line = 1.0 if many else (1.4 if scatter else 2.2)
        cells = sum(r[1]["n"] for r in rows)
        bar_note = {"iqr": "middle half of the cells", "sd": "± SD", "sem": "± SEM"}[bar]
        full = [str(uniques[r[0]]).strip() for r in rows]
        numbers = [str(group_number(uniques[r[0]])) for r in rows]

        def describe(s):
            return (f"median {s['median']:,.4g}  (middle half {s['q1']:,.4g} to {s['q3']:,.4g})\n"
                    f"mean {s['mean']:,.4g} ± {s['sd']:,.4g} SD (± {s['sem']:,.3g} SEM)")

        def columns(stats, label):
            return {f"median {label}": [s["median"] for s in stats], f"25th percentile {label}": [s["q1"] for s in stats],
                    f"75th percentile {label}": [s["q3"] for s in stats], f"mean {label}": [s["mean"] for s in stats],
                    f"SD {label}": [s["sd"] for s in stats], f"SEM {label}": [s["sem"] for s in stats]}

        table = {level_name: full, "cells with a value": [r[1]["n"] for r in rows]}
        table.update(columns([r[1] for r in rows], ylabel))
        if scatter:
            xkey, xname, xlabel = xchoice
            xdot, xlo, xhi = self.prop_bar([r[2] for r in rows], bar)
            if xscale == "log":
                xlo = np.maximum(xlo, np.nanmin(xvalues[known]) * 0.5)
            counts = np.array([r[1]["n"] for r in rows], dtype=float)
            areas = np.maximum(np.sqrt(counts / counts.max()) * LARGEST_GROUP_AREA * 0.5, SMALLEST_AREA)
            ax.vlines(xdot, ylo, yhi, colors=colors, linewidth=line, alpha=0.7)
            ax.hlines(ydot, xlo, xhi, colors=colors, linewidth=line, alpha=0.7)
            ax.scatter(xdot, ydot, c=colors, s=areas, alpha=0.85, edgecolors="black", linewidths=0.4, zorder=3)
            if len(rows) <= MAX_LABELED_GROUPS:
                for x, y, n, a, c in zip(xdot, ydot, numbers, areas, colors):
                    ax.annotate(n, (x, y), xytext=(np.sqrt(a) / 2 + 2, 0), textcoords="offset points", fontsize=LABEL_FONT_SIZE,
                                ha="left", va="center", color=darker(c), zorder=4)
            if xscale == "log":
                ax.set_xscale("log")
                self.log_axis(ax.xaxis)
            ax.set_xlabel(f"{dot_word} {xlabel}")
            ax.set_ylabel(f"{dot_word} {ylabel}")
            # how closely the two go together across the groups (on the axes' own scales: a log axis's logs)
            px = np.log10(xdot) if xscale == "log" else xdot
            py = np.log10(ydot) if yscale == "log" else ydot
            r_text = ""
            if len(rows) >= 3 and np.std(px) > 0 and np.std(py) > 0:
                r_text = f", r = {np.corrcoef(px, py)[0, 1]:.2f}" + (" (of the logs)" if "log" in (xscale, yscale) else "")
            ax.set_title(f"{short(yname)} vs {short(xname).lower()}\n{len(rows)} {plural(level_name)}, {cells:,} cells{r_text}"
                         + f"\n(dot: {dot_word}, its area the square root of the cells; lines: {bar_note})", fontsize=10)
            ax.grid(True, alpha=0.25, which="both")
            indent = lambda t: "  " + t.replace("\n", "\n  ")          # noqa: E731
            texts = [f"{f}\n{r[1]['n']:,} cells\n{short(yname)} (y):\n{indent(describe(r[1]))}\n{short(xname)} (x):\n{indent(describe(r[2]))}"
                     for f, r in zip(full, rows)]
            self.hover = {"kind": "genes", "x": xdot, "y": ydot, "names": full, "text": texts, "level": level, "labels": [uniques[r[0]] for r in rows]}
            table.update(columns([r[2] for r in rows], xlabel))
            ax.margins(0.06)
        else:
            x = np.arange(len(rows), dtype=float)
            ax.vlines(x, ylo, yhi, colors=colors, linewidth=line, alpha=0.8)
            ax.scatter(x, ydot, c=colors, s=12 if many else 36, edgecolors="black", linewidths=0.4, zorder=3)
            if len(rows) <= 80:
                ax.set_xticks(x)
                ax.set_xticklabels(numbers, rotation=90, fontsize=LABEL_FONT_SIZE if len(rows) > 30 else LABEL_FONT_SIZE + 1)
            else:
                ax.set_xticks([])
            ax.set_xlim(-0.8, len(rows) - 0.2)
            ax.set_xlabel(f"{plural(level_name)}" + {"number": " (by number)", "value": f" (by {dot_word})", "size": " (largest first)"}[order])
            ax.set_ylabel(ylabel)
            ax.set_title(textwrap.fill(f"{short(yname)}: {len(rows)} {plural(level_name)}, {cells:,} cells", 60) + f"\n(dot: {dot_word}; line: {bar_note})")
            ax.grid(True, axis="y", alpha=0.25, which="both")
            texts = [f"{f}\n{r[1]['n']:,} cells\n{describe(r[1])}" for f, r in zip(full, rows)]
            self.hover = {"kind": "genes", "x": x, "y": ydot, "names": full, "text": texts, "level": level, "labels": [uniques[r[0]] for r in rows]}
            ax.margins(y=0.06)
        if yscale == "log":
            ax.set_yscale("log")
            self.log_axis(ax.yaxis)
        table["cells with no value"] = [r[3] for r in rows]
        self.table = pd.DataFrame(table)
        self.pluses = ax.scatter([], [], marker="+", c="black", s=40, linewidths=0.9, animated=True, zorder=5)
        self.tip = ax.annotate("", xy=(0, 0), xytext=(14, 14), textcoords="offset points", fontsize=9, animated=True, zorder=6,
                               bbox={"boxstyle": "round,pad=0.3", "fc": "#ffffe0", "ec": "#888888"}, annotation_clip=False)
        self.tip.set_visible(False)
        self.legend_room = False
        self.place_axes()
        self.canvas.draw()
        self.remember_view()
        missing = sum(r[3] for r in rows)
        dropped = len(chosen) - len(rows)
        logs = " above 0 (a log axis)" if "log" in (xscale, yscale) else ""
        self.var_status.set(f"{len(rows)} {plural(level_name)} plotted ({cells:,} cells)."
                            + (f" {dropped} with fewer than {least} cells with a value left out." if dropped else "")
                            + (f" {missing:,} cells have no value{' of both' if scatter else ''}{logs}." if missing else "")
                            + " Hover a dot for its group; double-click an axis to set its range.")

    # ---- In vs out of group: the histogram of the Mixed view's gene in its circled groups' cells and in the project's other cells

    INOUT_TAB = 3
    INOUT_BINS = 40
    INOUT_COLORS = ("#d62728", "#1f77b4", "#2ca02c", "#ff7f0e", "#9467bd", "#17becf", "#e377c2", "#8c564b", "#bcbd22")     # (not the circles' colors: those can be gray)

    def build_inout_tab(self):
        top = self.top
        page = ttk.Frame(self.tabs, padding=6)
        self.tabs.add(page, text="In vs out")
        self.add_tab_button(len(self.tab_buttons), "In vs out")
        ttk.Label(page, text="The main window's Mixed view: a gene in the cells of its circled groups against the project's other cells "
                             "(in an ROI project, only the cells in the ROIs).", foreground="gray30", wraplength=285, justify=tk.LEFT).pack(anchor="w")
        ttk.Label(page, text="Genes, separated by commas (to begin with, the main window's); arithmetic too, as Sox2, Sox14, Sox2*Sox14:",
                  foreground="gray30", wraplength=285, justify=tk.LEFT).pack(anchor="w", pady=(6, 0))
        self.var_io_genes = tk.StringVar(top, "")
        self.io_auto_genes = ""                 # (what the box was last filled with from the main window: while it still says that, it follows the main window)
        self.io_genes_entry = ttk.Entry(page, textvariable=self.var_io_genes)
        self.io_genes_entry.pack(fill=tk.X, pady=(2, 0))
        self.io_genes_entry.bind("<Return>", lambda ev: self.analyze())
        from abc_tk_umap import HoverTip
        HoverTip(self.io_genes_entry, lambda: "Each entry, between commas, is a gene or arithmetic on genes: + - * / and ** or ^ (a power), numbers, "
                                              "parentheses, and log2( ) log10( ) ln( ) exp( ) sqrt( ) abs( ) min( , ) max( , ). For example "
                                              "Sox2*Sox14, Sox2/(Sox14 + 1), max(Gad1, Gad2). It is worked out on each cell's linear values (counts, "
                                              "or the imputed values unlogged); Log then shows log2(1 + the result). A gene name with a hyphen or "
                                              "starting with a digit goes in quotes inside arithmetic: \"H2-K1\" * Sox2.")
        self.var_io_genes.trace_add("write", lambda *a: self.io_genes_entry.configure(foreground=""))
        box = ttk.LabelFrame(page, text="Plot", padding=(6, 2))
        box.pack(fill=tk.X, pady=(8, 0))
        self.var_io_plot = tk.StringVar(top, "hist")
        for value, text in (("hist", "Histogram"), ("roc", "ROC curve (% of each set's cells above a threshold)")):
            ttk.Radiobutton(box, text=text, value=value, variable=self.var_io_plot, command=self.io_plot_changed).pack(anchor="w")
        self.var_io_what = tk.StringVar(top, "")
        ttk.Label(page, textvariable=self.var_io_what, wraplength=285, justify=tk.LEFT).pack(anchor="w", pady=(6, 0))
        box = ttk.LabelFrame(page, text="Circled groups", padding=(6, 2))
        box.pack(fill=tk.X, pady=(8, 0))
        self.var_io_split = tk.StringVar(top, "together")
        for value, text in (("together", "Together, as one"), ("each", "Each on its own")):
            ttk.Radiobutton(box, text=text, value=value, variable=self.var_io_split, command=self.inout_redraw).pack(anchor="w")
        box = ttk.LabelFrame(page, text="Height of the bars", padding=(6, 2))
        box.pack(fill=tk.X, pady=(8, 0))
        self.var_io_y = tk.StringVar(top, "share")
        self.io_hist_only = []                  # (the controls only a histogram has: greyed for an ROC curve)
        for value, text in (("share", "Share of each set's cells (%)"), ("count", "Number of cells")):
            b = ttk.Radiobutton(box, text=text, value=value, variable=self.var_io_y, command=self.inout_redraw)
            b.pack(anchor="w")
            self.io_hist_only.append(b)
        self.var_io_zero = tk.BooleanVar(top, False)
        ttk.Checkbutton(page, text="Leave out cells with no expression (0)", variable=self.var_io_zero, command=self.inout_redraw).pack(anchor="w", pady=(8, 0))
        row = ttk.Frame(page)
        row.pack(anchor="w", pady=(6, 0))
        ttk.Label(row, text="Bins:").pack(side=tk.LEFT)
        self.var_io_bins = tk.StringVar(top, str(self.INOUT_BINS))
        e = ttk.Entry(row, textvariable=self.var_io_bins, width=5)
        e.pack(side=tk.LEFT, padx=(4, 0))
        self.io_hist_only.append(e)
        e.bind("<Return>", lambda ev: self.entry_redraw(self.var_io_bins, force=True, redraw=self.inout_redraw))
        e.bind("<FocusOut>", lambda ev: self.entry_redraw(self.var_io_bins, redraw=self.inout_redraw))
        self.entry_drawn[str(self.var_io_bins)] = self.var_io_bins.get().strip()
        row = ttk.Frame(page)
        row.pack(anchor="w", pady=(8, 0))
        ttk.Label(row, text="Scale:", foreground="gray30").pack(side=tk.LEFT, padx=(0, 8))
        self.var_io_scale = tk.StringVar(top, "linear")
        for value, text in (("linear", "Linear"), ("log", "Log")):
            ttk.Radiobutton(row, text=text, value=value, variable=self.var_io_scale, command=self.inout).pack(side=tk.LEFT, padx=(0, 12))
        self.io_values = {}                     # each gene's values read so far: {(gene, imputed): each run cell's linear value}
        self.io_last = None                     # what the histogram on the screen was drawn from (a box redraws it)
        self.io_shown = None                    # whether the tab is in the notebook (it is only while the main window shows Mixed)
        self.tabs.bind("<<NotebookTabChanged>>", lambda ev: self.inout_labels() if self.tab_index() == self.INOUT_TAB else None, add="+")

    def add_tab_button(self, i, text):
        """The button that stands for tab i: two to a row."""
        b = ttk.Radiobutton(self.tab_bar, text=text, value=i, variable=self.var_tab, style="Tab.Toolbutton", command=lambda: self.tabs.select(i))
        b.grid(row=i // 2, column=i % 2, sticky="ew", padx=1, pady=1)
        self.tab_buttons.append(b)

    def tab_index(self):
        try:
            return self.tabs.index(self.tabs.select())
        except tk.TclError:
            return -1

    def main_mode_changed(self, select=True):
        """The main window's Color by changed (or the window is shown again): the In vs out tab is there only for Mixed, and is then the one showing."""
        try:
            hybrid = self.v.mode == "hybrid"
            if hybrid != self.io_shown:
                self.io_shown = hybrid
                if hybrid:
                    self.tabs.add(self.tabs.tabs()[self.INOUT_TAB])          # (a hidden tab comes back where it was)
                    self.tab_buttons[self.INOUT_TAB].grid()
                else:
                    if self.tab_index() == self.INOUT_TAB:
                        self.tabs.select(0)
                    self.tabs.hide(self.INOUT_TAB)
                    self.tab_buttons[self.INOUT_TAB].grid_remove()
            if hybrid and select:
                self.tabs.select(self.INOUT_TAB)
            if hybrid:
                self.inout_labels()
        except tk.TclError:
            pass

    def inout_setup(self):
        """What the main window's Mixed view shows: {gene (as typed), imputed, units (the circled groups switched on), inside (each run cell: 1 + the
        number of its group in `units`, or 0), outside (the run cells of no circled group)}, or a str saying what is missing."""
        v = self.v
        if v.mode != "hybrid":
            return "The main window is not showing Mixed: choose Mixed in Color by, with a gene and groups to circle."
        names = self.io_gene_names()
        if not names:
            return "Enter a gene in the box above (or in the main window's Gene box)."
        rings = getattr(v, "rings", None)
        if rings is None or not rings["units"]:
            return "Enter one or more groups to circle in the main window."
        units = list(rings["units"])
        on = [u for u in units if u not in v.off_groups]
        if not on:
            return "Every circled group is switched off in the main window's list."
        hit = np.asarray(rings["hit"])
        inside = np.zeros(len(hit), np.int32)
        for j, u in enumerate(on):
            inside[hit == units.index(u) + 1] = j + 1
        return {"genes": names, "imputed": bool(v.has_imputed and v.var_hybrid_imputed.get()), "units": on, "inside": inside, "outside": hit == 0,
                "lut": {u: hexcolor(rings["lut"][units.index(u) + 1]) for u in on}, "off": len(units) - len(on)}

    def io_gene_names(self):
        """The entries of the tab's box, genes or arithmetic on them (empty: the main window's genes)."""
        typed = self.var_io_genes.get().strip()
        return list(dict.fromkeys(split_entries(typed) if typed else core.parse_gene_names(self.v.var_gene.get().strip())))

    def io_follow_main(self):
        """The box shows the main window's gene, unless something else was typed in it."""
        main = ", ".join(core.parse_gene_names(self.v.var_gene.get().strip()))
        if self.var_io_genes.get().strip() == self.io_auto_genes and main != self.io_auto_genes:
            self.var_io_genes.set(main)
            self.io_auto_genes = main

    def io_plot_changed(self):
        for w in self.io_hist_only:
            w.state(["disabled"] if self.var_io_plot.get() == "roc" else ["!disabled"])
        self.inout_redraw()

    def inout_labels(self):
        self.io_follow_main()
        s = self.inout_setup()
        if isinstance(s, str):
            self.var_io_what.set(s)
            return
        groups = ", ".join(f"{self.v.circle_text(u)} ({int((s['inside'] == j + 1).sum()):,})" for j, u in enumerate(s["units"]))
        self.var_io_what.set(f"Gene{'s' if len(s['genes']) > 1 else ''}: {', '.join(s['genes'])}" + (" (imputed)" if s["imputed"] else "") + f"\nIn: {groups}\nOut: the other {int(s['outside'].sum()):,} cells"
                             + (f"\n({s['off']} circled group{'s' if s['off'] > 1 else ''} switched off: left out of both)" if s["off"] else ""))

    @shows_working
    def inout(self):
        """Analyze on the In vs out tab (and its Scale): the genes are read (once), the box's arithmetic worked out, then drawn."""
        v = self.v
        if self.tab_index() != self.INOUT_TAB:
            return
        s = self.inout_setup()
        self.inout_labels()
        if isinstance(s, str):
            self.var_status.set(s)
            return
        imputed = s["imputed"]
        source = v.imputed_state["adata"] if imputed else v.adata
        if v.own is None:
            if imputed and source is None:
                self.var_status.set("The imputed dataset is not loaded: tick Imputed again in the main window.")
                return
            if not imputed and not v.has_counts:
                self.var_status.set("No raw counts on this dataset (layers['counts'] missing).")
                return

        def resolve(names):
            """{name as typed: its spelling in the dataset} of those found, and the names not found."""
            if v.own is None:
                cols, canon, _missing = core.resolve_gene_names(source, names)
                found = {n: c for n, col, c in zip(names, cols, canon) if col is not None}
            else:
                known = {str(g).lower(): str(g) for g in v.own.gene_names}
                found = {n: known[n.lower()] for n in names if n.lower() in known}
            return found, [n for n in names if n not in found]

        entries = s["genes"]
        found, _ = resolve([e for e in entries if is_plain_gene(e)])       # (a whole entry that is a gene's name: H2-K1 is a gene, not H2 minus K1)
        parsed = []                                                       # (label, the genes it needs, evaluate or None for one gene)
        for e in entries:
            if e in found:
                parsed.append((found[e], [e], None))
                continue
            try:
                names, evaluate = parse_expression(e)
            except ValueError as err:
                self.io_genes_entry.configure(foreground="red")
                self.var_status.set(f"{e}: {err}.")
                return
            parsed.append((re.sub(r"\s+", " ", e), names, evaluate))
        found_too, missing = resolve(list(dict.fromkeys(n for _l, names, ev in parsed if ev is not None for n in names)))
        if missing:
            self.io_genes_entry.configure(foreground="red")
            self.var_status.set(f"Not found in the {'imputed' if imputed else 'standard'} dataset: {', '.join(missing)}.")
            return
        found.update(found_too)
        parsed = [(label, [found[n] for n in names], ev if ev is None else (lambda get, ev=ev, m={n: found[n] for n in names}: ev(lambda n: get(m[n]))))
                  for label, names, ev in parsed]                         # (evaluate gets the genes by their spelling in the dataset)
        parsed = list({label: (label, names, ev) for label, names, ev in parsed}.values())
        genes = list(dict.fromkeys(g for _l, names, _e in parsed for g in names))
        scale = self.var_io_scale.get()
        whole = not imputed and (v.own is None or (v.own.kind == "counts" and v.own.normalization == "none"))     # (the values are whole counts)

        def plot():
            labels, values, discrete = [], [], whole
            for label, names, ev in parsed:
                if ev is None:
                    lin = np.asarray(self.io_values[(names[0], imputed)], dtype=float)
                else:
                    lin = ev(lambda g: self.io_values[(g, imputed)])
                    fin = lin[np.isfinite(lin)]
                    discrete = discrete and bool(np.all(fin >= 0) and np.all(fin == np.round(fin)))
                if scale == "log":                                    # (log2(1 + x); a negative result, as of Sox2 - Sox14, mirrored: -log2(1 + |x|))
                    lin = np.sign(lin) * np.log2(1.0 + np.abs(lin))
                labels.append(label)
                values.append(lin)
            self.io_last = (s, labels, imputed, scale, values, discrete)
            self.plot_inout(*self.io_last)

        need = [g for g in genes if (g, imputed) not in self.io_values]
        if not need:
            plot()
            return
        if v.busy:
            self.var_status.set("The viewer is busy reading something: try again in a moment.")
            return

        def done(res):
            if isinstance(res, BaseException):
                self.var_status.set(f"Could not read {', '.join(need)}: {res}")
                return
            for g, vals in res.items():
                self.io_values[(g, imputed)] = vals
            plot()

        what = ", ".join(need)
        self.var_status.set(f"Reading {what}...")
        if not v.job(f"Reading {what}...", lambda: {g: v.read_run_gene(g, imputed, "linear") for g in need}, done):
            self.var_status.set("The viewer is busy reading something: try again in a moment.")

    @shows_working
    def inout_redraw(self):
        """A box of the tab: the same values drawn again (nothing is read again)."""
        if self.io_last is not None and self.tab_index() == self.INOUT_TAB:
            self.plot_inout(*self.io_last)

    def io_bins(self):
        try:
            return min(max(int(self.var_io_bins.get().strip()), 2), 500)
        except ValueError:
            return self.INOUT_BINS

    @staticmethod
    def hist_edges(values, discrete, scale, n_bins):
        """The bins' edges: for whole counts, bins of whole counts (on a log axis, log2(1 + count) of their edges); else n_bins equal ones."""
        lo, hi = (float(values.min()), float(values.max())) if len(values) else (0.0, 1.0)
        if discrete:
            top = int(round(np.exp2(hi) - 1)) if scale == "log" else int(round(hi))
            first = int(round(np.exp2(lo) - 1)) if scale == "log" else int(round(lo))
            width = max(1, int(np.ceil((top - first + 1) / n_bins)))
            edges = np.arange(first - 0.5, top + width, width, dtype=float)
            if scale == "log":
                edges = np.log2(1.0 + np.maximum(edges, -0.5))
            return edges
        if hi <= lo:
            hi = lo + 1.0
        return np.linspace(lo, hi, n_bins + 1)

    @staticmethod
    def compare_stats(a, b):
        """(Mann-Whitney U test's two-sided p, the AUC: the chance that a cell of `a` has a higher value than one of `b`, ties counted half), or (None, None)."""
        if len(a) < 1 or len(b) < 1:
            return None, None
        try:
            from scipy.stats import mannwhitneyu
            res = mannwhitneyu(a, b, alternative="two-sided", method="asymptotic")
            return float(res.pvalue), float(res.statistic) / (len(a) * len(b))
        except Exception:
            return None, None

    ROC_POINTS = 2000                           # (the most points of an ROC curve drawn and exported: the rest are on the lines between them)

    @staticmethod
    def roc_points(a, b):
        """An ROC curve of `a` (the circled groups' cells) against `b` (the other cells): (x, y, thresholds), x the % of b's cells and y the % of a's
        cells with a value of the threshold or more, from the highest threshold (0, 0) to the lowest (100, 100)."""
        values = np.unique(np.concatenate([a, b]))[::-1]
        a_s, b_s = np.sort(a), np.sort(b)
        y = (len(a) - np.searchsorted(a_s, values, side="left")) / len(a) * 100.0
        x = (len(b) - np.searchsorted(b_s, values, side="left")) / len(b) * 100.0
        x, y, values = np.r_[0.0, x], np.r_[0.0, y], np.r_[np.inf, values]
        if len(x) > AnalyzeWindow.ROC_POINTS:
            keep = np.unique(np.linspace(0, len(x) - 1, AnalyzeWindow.ROC_POINTS).round().astype(int))
            x, y, values = x[keep], y[keep], values[keep]
        return x, y, values

    @in_view(3)
    def plot_inout(self, s, genes, imputed, scale, values, discrete):
        """`genes`: the box's entries (a gene, or arithmetic on genes), `values` theirs in each run cell; `discrete`: all are whole counts."""
        v = self.v
        own = v.own
        continuous = not discrete
        roc = self.var_io_plot.get() == "roc"
        zero = 0.0                                                   # (no expression: 0 on both scales, as log2(1 + 0) = 0)
        drop_zero = self.var_io_zero.get()
        many = len(genes) > 1
        each = self.var_io_split.get() == "each" and len(s["units"]) > 1
        merged = each and many and not roc                            # (a histogram of several genes: their circled groups together, or it is unreadable)
        each = each and not merged
        if each:
            ins = [(v.circle_text(u), s["inside"] == j + 1) for j, u in enumerate(s["units"])]
        else:
            ins = [(", ".join(v.circle_text(u) for u in s["units"]), s["inside"] > 0)]
        colors = self.INOUT_COLORS
        # the sets of cells drawn: (gene, label, color, values, "in" or "out"); the other cells of a gene come after its groups'
        sets = []
        k = 0
        for g_i, (g, vals) in enumerate(zip(genes, values)):
            ok = np.isfinite(vals)
            if drop_zero:
                ok &= vals != zero
            for j, (name, mask) in enumerate(ins):
                if many:
                    color = colors[(k if each else g_i) % len(colors)]
                    label = f"{g}: {name}" if each else g
                else:
                    color, label = colors[j % len(colors)], name
                k += 1
                sets.append((g, label, color, vals[mask & ok], "in"))
            sets.append((g, f"{g}: other cells" if many else "Other cells", colors[g_i % len(colors)] if many else "#7f7f7f",
                         vals[s["outside"] & ok], "out"))
        out_of = {g: x for g, _l, _c, x, kind in sets if kind == "out"}
        fig, ax = self.fig, self.ax
        if self.cax is not None:
            self.cax.remove()
            self.cax = None
        self.clear_placeholder()
        ax.clear()
        ax.set_axis_on()
        self.hover = None
        self.hover_group = None
        self.home_view = None
        unit = units(imputed, scale, own)
        groups_text = "-".join(re.sub(r"\s+", "", v.circle_text(u)) for u in s["units"])[:60]
        self.plot_level = None
        self.plot_genes = [g.replace("*", "x").replace("/", "-over-") for g in genes] + ["ROC" if roc else "in-vs-out", groups_text]
        self.plot_groups = None
        self.plot_property = None
        self.plot_scale = None if roc else scale
        self.plot_source = "imputed_genes" if imputed else "panel_genes" if own is None else None
        lines, legend = [], {}
        for g, label, _color, x, kind in sets:
            n = len(x)
            if not n:
                lines.append(f"{label}: no cells")
                continue
            lin = np.sign(x) * (np.exp2(np.abs(x)) - 1.0) if scale == "log" else x
            facts = f"{float((x > zero).mean() * 100.0):.1f}% > 0, mean {float(lin.mean()):.3g}, median {float(np.median(lin)):.3g}"
            text = f"{label}: {n:,} cells, {facts}"
            legend[label] = f"{label} ({n:,} cells)" + ("" if roc else f"\n{facts}")
            if kind == "in":
                p, auc = self.compare_stats(x, out_of[g])
                if p is not None:
                    vs = f"AUC {auc:.2f}, Mann-Whitney p " + (f"{p:.2g}" if p > 0 else "< 1e-300")
                    text += f"; vs other cells: {vs}"
                    legend[label] += f"\n{vs}" if roc else f"\nvs other cells: {vs}"
            lines.append(text)
        dropped = " (cells with 0 left out)" if drop_zero else ""
        shown_genes = ", ".join(genes)
        if roc:
            self.plot_key = ("inout", "roc")
            ax.plot([0, 100], [0, 100], linestyle="--", color="#7f7f7f", linewidth=1.0, zorder=1)
            rows = []
            handles = []
            for g, label, color, x, kind in sets:
                if kind != "in":
                    continue
                b = out_of[g]
                if not len(x) or not len(b):
                    continue
                px, py, thresholds = self.roc_points(x, b)
                handles.append(ax.plot(px, py, color=color, linewidth=1.6, label=legend.get(label, label), zorder=3)[0])
                lin_t = np.sign(thresholds) * (np.exp2(np.abs(thresholds)) - 1.0) if scale == "log" else thresholds
                rows.append(pd.DataFrame({"curve": label, f"threshold ({units(imputed, 'linear', own)})": lin_t,
                                          "% of other cells at or above": px, "% of circled cells at or above": py}))
            self.table = pd.concat(rows, ignore_index=True) if rows else pd.DataFrame()
            ax.set_xlim(0, 100)
            ax.set_ylim(0, 100)
            ax.set_xlabel("Other cells at or above the threshold (%)")
            ax.set_ylabel("Circled groups' cells at or above the threshold (%)")
            ax.set_title(f"{shown_genes}{' (imputed)' if imputed else ''}: ROC, in vs out of the circled groups{dropped}", fontsize=10)
            if handles:
                ax.legend(handles=handles, loc="lower right", fontsize=8, frameon=True, labelspacing=0.8)
        else:
            share = self.var_io_y.get() == "share"
            self.plot_key = ("inout", scale, "share" if share else "count")
            everything = np.concatenate([x for _g, _l, _c, x, _k in sets])
            edges = self.hist_edges(everything, not continuous, scale, self.io_bins())
            table = {"bin from": edges[:-1], "bin to": edges[1:]}
            handles = {}
            for g, label, color, x, kind in sorted(sets, key=lambda t: t[4] != "out"):        # (the other cells first, underneath)
                counts, _ = np.histogram(x, bins=edges)
                heights = counts / max(len(x), 1) * 100.0 if share else counts
                if len(x):
                    if kind == "in" or not many:
                        ax.stairs(heights, edges, fill=True, color=color, alpha=0.30 if kind == "in" else 0.35, linewidth=0)
                    handles[label] = ax.stairs(heights, edges, color=color, linewidth=1.4, linestyle="--" if kind == "out" and many else "-",
                                               label=legend.get(label, label))
            for _g, label, _c, x, _k in sets:                                                # (the table: each gene's groups, then its other cells)
                counts, _ = np.histogram(x, bins=edges)
                table[f"{label}: cells"] = counts
                table[f"{label}: % of its cells"] = counts / max(len(x), 1) * 100.0
            self.table = pd.DataFrame(table)
            ax.set_xlabel(f"{'expression' if many else genes[0]} ({unit})")
            ax.set_ylabel("% of the set's cells" if share else "cells")
            ax.set_title(f"{shown_genes}{' (imputed)' if imputed else ''} in vs out of the circled groups{dropped}", fontsize=10)
            shown = [handles[label] for _g, label, _c, _x, _k in sets if label in handles]     # (each gene's groups, then its other cells)
            ax.legend(handles=shown, loc="best", fontsize=8, frameon=True, labelspacing=0.8)
            ax.margins(x=0.02)
            ax.set_ylim(bottom=0)
        ax.grid(True, alpha=0.25)
        self.legend_room = False
        self.place_axes()
        self.canvas.draw()
        self.remember_view()
        note = " With several genes, the histogram has the circled groups together (Each on its own: use the ROC curve)." if merged else ""
        self.var_status.set(" ".join(l + "." for l in lines) + ("" if roc else " Mean and median on the linear scale.") + note)

    # ---- zoom: the wheel, about the pointer; a double-click goes back (the toolbar's zoom and pan tools work as well)

    def remember_view(self):
        self.auto_view = (self.ax.get_xlim(), self.ax.get_ylim())
        self.home_view = self.auto_view
        # (clearing the axes drops their callbacks, so this is done after each plot: zooming out stops at this view, and panning stays inside it)
        self.ax.callbacks.connect("xlim_changed", self.keep_in_view)
        self.ax.callbacks.connect("ylim_changed", self.keep_in_view)
        if self.fixed_limits.get(self.plot_key):            # (ranges set by hand for plots of this kind: this one gets them too, to compare)
            self.apply_ranges()

    def apply_ranges(self):
        """The plot's view: each axis's range set by hand for this kind of plot, else matplotlib's own. It is the view a double-click goes back to."""
        fixed = self.fixed_limits.get(self.plot_key, {})
        self.home_view = (fixed.get("x", self.auto_view[0]), fixed.get("y", self.auto_view[1]))
        self.clamping = True
        try:
            self.ax.set_xlim(self.home_view[0])
            self.ax.set_ylim(self.home_view[1])
        finally:
            self.clamping = False
        self.place_axes()
        self.canvas.draw_idle()

    def axis_at(self, ev):
        """"x" or "y" if the pointer is on that axis's numbers or name (outside the plot), else None."""
        try:
            renderer = self.canvas.get_renderer()
            for name, axis in (("x", self.ax.xaxis), ("y", self.ax.yaxis)):
                box = axis.get_tightbbox(renderer)
                if box is not None and box.expanded(1.0, 1.0).padded(4).contains(ev.x, ev.y):
                    return name
        except Exception:
            pass
        return None

    def ask_range(self, axis):
        """Double-click on an axis: its range typed (From, To), so that plots can be drawn on the same scale as others. Kept for later plots of this kind
        until Automatic is clicked."""
        lim = self.ax.get_xlim() if axis == "x" else self.ax.get_ylim()
        log = (self.ax.get_xscale() if axis == "x" else self.ax.get_yscale()) == "log"
        label = (self.ax.get_xlabel() if axis == "x" else self.ax.get_ylabel()).replace("\n", " ")
        dlg = tk.Toplevel(self.top)
        dlg.title(f"{axis.upper()} axis range")
        dlg.transient(self.top)
        dlg.resizable(False, False)
        box = ttk.Frame(dlg, padding=14)
        box.pack()
        ttk.Label(box, text=label or f"The {axis} axis", wraplength=360, justify=tk.LEFT).grid(row=0, column=0, columnspan=4, sticky="w")
        lo, hi = tk.StringVar(dlg, f"{min(lim):.4g}"), tk.StringVar(dlg, f"{max(lim):.4g}")
        ttk.Label(box, text="From").grid(row=1, column=0, sticky="w", pady=(10, 0))
        first = ttk.Entry(box, textvariable=lo, width=12)
        first.grid(row=1, column=1, sticky="w", padx=(6, 14), pady=(10, 0))
        ttk.Label(box, text="To").grid(row=1, column=2, sticky="w", pady=(10, 0))
        ttk.Entry(box, textvariable=hi, width=12).grid(row=1, column=3, sticky="w", padx=(6, 0), pady=(10, 0))
        note = ttk.Label(box, text=("A log axis: both above 0. " if log else "") + "Kept for the next plots of this kind (to compare them), until Automatic.",
                         foreground="gray30", wraplength=360, justify=tk.LEFT)
        note.grid(row=2, column=0, columnspan=4, sticky="w", pady=(8, 0))

        def done(value):
            fixed = self.fixed_limits.setdefault(self.plot_key, {})
            if value is None:
                fixed.pop(axis, None)
            else:
                fixed[axis] = value
            dlg.destroy()
            self.apply_ranges()

        def ok(_e=None):
            try:
                a, b = float(lo.get()), float(hi.get())
            except ValueError:
                note.configure(text="Type a number in each box.", foreground="red")
                return
            if not (np.isfinite(a) and np.isfinite(b)) or a == b or (log and min(a, b) <= 0):
                note.configure(text="Two different numbers" + (", both above 0 (a log axis)." if log else "."), foreground="red")
                return
            done((min(a, b), max(a, b)))
        row = ttk.Frame(box)
        row.grid(row=3, column=0, columnspan=4, sticky="e", pady=(12, 0))
        ttk.Button(row, text="OK", command=ok).pack(side=tk.LEFT)
        ttk.Button(row, text="Automatic", command=lambda: done(None)).pack(side=tk.LEFT, padx=(6, 0))
        ttk.Button(row, text="Cancel", command=dlg.destroy).pack(side=tk.LEFT, padx=(6, 0))
        dlg.bind("<Return>", ok)
        dlg.bind("<Escape>", lambda e: dlg.destroy())
        dlg.update_idletasks()
        x = self.top.winfo_rootx() + (self.top.winfo_width() - dlg.winfo_reqwidth()) // 2
        y = self.top.winfo_rooty() + (self.top.winfo_height() - dlg.winfo_reqheight()) // 3
        dlg.geometry(f"+{max(x, 0)}+{max(y, 0)}")
        try:
            hold_input(dlg)
        except tk.TclError:
            pass
        first.focus_set()
        first.select_range(0, tk.END)

    def keep_in_view(self, _ax):
        """The limits changed (the wheel, the toolbar's zoom or pan): the view may not be bigger than the first one drawn, nor leave it."""
        if self.home_view is None or self.clamping:
            return
        self.clamping = True
        try:
            for lim, home, scale, setter in ((self.ax.get_xlim(), self.home_view[0], self.ax.get_xscale(), self.ax.set_xlim),
                                             (self.ax.get_ylim(), self.home_view[1], self.ax.get_yscale(), self.ax.set_ylim)):
                clamped = clamp_limits(lim, home, scale)
                if clamped is not None:
                    setter(*clamped)
        finally:
            self.clamping = False

    def reset_view(self):
        if self.home_view is not None:
            self.ax.set_xlim(self.home_view[0])
            self.ax.set_ylim(self.home_view[1])
            self.place_axes()
            self.canvas.draw_idle()

    def on_press(self, ev):
        """A double-click goes back to the first view (on an axis, outside the plot: its range is asked); a drag with the left button pans (unless one
        of the toolbar's own tools is on)."""
        if ev.dblclick and ev.inaxes is None and self.home_view is not None:
            axis = self.axis_at(ev)
            if axis is not None:
                self.ask_range(axis)
            return
        if ev.inaxes is not self.ax or self.home_view is None:
            return
        if ev.dblclick:
            self.reset_view()
        elif ev.button == 1 and not self.toolbar.mode:
            self.pan_start = (ev.x, ev.y, self.ax.get_xlim(), self.ax.get_ylim())
            self.hide_hover()
            self.canvas.get_tk_widget().config(cursor="fleur")

    def on_release(self, ev):
        if self.pan_start is None:
            return
        self.pan_start = None
        self.canvas.get_tk_widget().config(cursor="")
        self.place_axes()                                         # (the tick labels may have changed width)
        self.canvas.draw_idle()

    def pan_to(self, ev):
        """The plot follows the pointer from where it was pressed (whatever the axes' scales; the view cannot leave the first one: keep_in_view)."""
        x0, y0, xlim, ylim = self.pan_start
        box = self.ax.bbox
        for lim, delta, size, scale, setter in ((xlim, ev.x - x0, box.width, self.ax.get_xscale(), self.ax.set_xlim),
                                                (ylim, ev.y - y0, box.height, self.ax.get_yscale(), self.ax.set_ylim)):
            a, b = (np.log10(lim[0]), np.log10(lim[1])) if scale == "log" else lim
            shift = -delta / max(size, 1.0) * (b - a)
            a, b = a + shift, b + shift
            setter(*((10 ** a, 10 ** b) if scale == "log" else (a, b)))
        self.canvas.draw_idle()

    def on_scroll(self, ev):
        if ev.inaxes is not self.ax or ev.xdata is None or self.home_view is None:
            return
        factor = 0.8 if ev.button == "up" else 1.25
        for lim, centre, setter, scale in ((self.ax.get_xlim(), ev.xdata, self.ax.set_xlim, self.ax.get_xscale()),
                                           (self.ax.get_ylim(), ev.ydata, self.ax.set_ylim, self.ax.get_yscale())):
            if scale == "log":
                a, b, c = np.log10(lim[0]), np.log10(lim[1]), np.log10(centre)
                setter(10 ** (c - (c - a) * factor), 10 ** (c + (b - c) * factor))
            else:
                setter(centre - (centre - lim[0]) * factor, centre + (lim[1] - centre) * factor)
        self.place_axes()                                         # (the tick labels change width: the margin follows)
        self.canvas.draw_idle()

    def clear_placeholder(self):
        """The text on the blank plot, before the first analysis, goes (and so does a second graph, under the first: see plot_top_hist)."""
        if getattr(self, "placeholder", None) is not None:
            self.placeholder.remove()
            self.placeholder = None
        if getattr(self, "ax2", None) is not None:
            self.ax2.remove()
            self.ax2 = None

    def square_changed(self):
        """Keep the graph square ticked or not: every tab's graph is placed again (the hidden ones too, so they are right when shown)."""
        self.hide_hover()
        self.save_view()
        shown = self.view_tab
        try:
            for i in range(len(self.views)):
                self.load_view(i)
                self.place_axes()
                self.canvas.draw_idle()
        finally:
            self.load_view(shown)

    def place_axes(self):
        """The graph is as big as the window allows: a square (Keep the graph square), its side the smaller of the room across and the room down, or the
        whole room (margins for the labels, and at the right for a legend when there is one)."""
        W, H = self.fig.get_size_inches() * self.fig.dpi
        grow = self.fig.dpi / 100.0                                       # (the text is bigger on a screen with scaling: so are the margins)
        left, bottom, top = 110.0 * grow, 65.0 * grow, 40.0 * grow
        right = (250.0 if self.legend_room else 30.0) * grow
        square = self.var_square.get() if getattr(self, "var_square", None) is not None else True
        for _ in range(3):
            across, down = max(W - left - right, 50.0), max(H - bottom - top, 50.0)
            if square:
                across = down = min(across, down)
            y0 = bottom + max(H - bottom - top - down, 0.0) / 2           # (centered up and down when the width is what limits it)
            second = getattr(self, "ax2", None)
            if second is None:
                self.ax.set_position([left / W, y0 / H, across / W, down / H])
            else:                                                         # (two graphs, one above the other: room between for the upper one's axis)
                gap = 75.0 * grow
                half = max((down - gap) / 2, 25.0)
                self.ax.set_position([left / W, (y0 + half + gap) / H, across / W, half / H])
                second.set_position([left / W, y0 / H, across / W, half / H])
            try:                                                          # (then what the axes' text really takes is measured, and the margins widened to fit)
                from matplotlib.transforms import Bbox
                renderer = self.canvas.get_renderer()
                box = Bbox.union([a.get_tightbbox(renderer) for a in (self.ax, second) if a is not None])
            except Exception:
                return
            over = (max(0.0, 4.0 - box.x0), max(0.0, 4.0 - box.y0), max(0.0, box.x1 - (W - 4.0)), max(0.0, box.y1 - (H - 4.0)))
            if max(over) < 1.0:
                return
            left, bottom, right, top = left + over[0], bottom + over[1], right + over[2], top + over[3]

    # ---- the pointer over a per-cell plot: the cell's group in a tip, and a plus on every cell of that group

    def fit_figure(self):
        """Make the figure the size of its pane. On a scaled screen the figure grows (by the screen's scaling) when the window first appears, after it was sized to the
        pane, and no resize follows, so the graph and the note on it sat off center and past the edges until the window was resized. Not while a file is being
        saved: the figure is then drawn at the file's resolution (the draw events of a save are not the pane's)."""
        if self.saving or not self.top.winfo_exists():
            return
        widget = self.canvas.get_tk_widget()
        w, h = widget.winfo_width(), widget.winfo_height()
        if w > 1 and h > 1 and (abs(self.fig.bbox.width - w) > 2 or abs(self.fig.bbox.height - h) > 2):
            self.canvas.resize(types.SimpleNamespace(width=w, height=h))

    def fit_figure_soon(self, _event=None):
        if self.fit_job is not None:
            self.top.after_cancel(self.fit_job)
        self.fit_job = self.top.after(120, self.run_fit_figure)

    def run_fit_figure(self):
        self.fit_job = None
        self.fit_figure()

    def on_draw(self, _event):
        """The figure was drawn: keep it as the background the tip and the plusses are blitted onto."""
        self.background = self.canvas.copy_from_bbox(self.fig.bbox)
        self.hover_group = None
        if self.hover is not None:
            self.pluses.set_offsets(np.empty((0, 2)))
            self.tip.set_visible(False)

    def hide(self):
        """The window's close box: the window is hidden, not closed, so that Analyze... brings it back as it was (it goes with the project browser)."""
        self.hide_hover()
        self.pan_start = None
        self.top.withdraw()

    def show(self):
        self.top.deiconify()
        self.top.lift()
        self.top.focus_force()
        self.main_mode_changed()

    def group_tip_at(self, h, i, text):
        """The pointer is on a group's dot (a plot whose points are groups: h["labels"]): the group is described in a tip that the pointer can go
        onto, with a Group statistics button (the plot's own tip, drawn in the figure, could not have one). False for other plots."""
        if h.get("labels") is None:
            return False
        if self.group_tip is None:
            from abc_tk_umap import CellTip, GROUP_TIP_MS
            self.group_tip = CellTip(self.top, delay_ms=GROUP_TIP_MS)
            self.group_tip.wrap_px = GROUP_TIP_WRAP_PX
        if self.hover_group != i:
            self.hover_group = i
            self.canvas.restore_region(self.background)
            self.canvas.blit(self.fig.bbox)
        level, label = h["level"], h["labels"][i]
        lines = text.split("\n")
        rows = [("", "", ln) for ln in lines]
        self.group_tip.pointer_on(("analyze", id(h), i), lambda: rows, action_fn=lambda: self.v.group_stats_action(level, label, parent=self.top),
                                  copy_text_fn=lambda: text)
        return True

    def hide_hover(self):
        if self.group_tip is not None:
            self.group_tip.pointer_off()
        if self.hover is None or self.hover_group is None or self.background is None:
            return
        self.hover_group = None
        self.canvas.restore_region(self.background)
        self.canvas.blit(self.fig.bbox)

    def place_tip(self):
        """Keep the tip inside the figure: above and to the right of its point, as usual, but to the left of it where that would run off the right edge
        of the figure, and below it where it would run off the top."""
        tip = self.tip
        try:
            width, height = tip.get_window_extent(self.canvas.get_renderer()).size
            px, py = self.ax.transData.transform(tip.xy)
        except Exception:
            return                                              # (not drawn yet: the usual place)
        offset = 14 * self.fig.dpi / 72
        margin = 12                                             # (pixels: the box's padding and its border)
        left = px + offset + width + margin > self.fig.bbox.width
        down = py + offset + height + margin > self.fig.bbox.height
        tip.set_position((-14 if left else 14, -14 if down else 14))
        tip.set_ha("right" if left else "left")
        tip.set_va("top" if down else "baseline")

    def on_motion(self, ev):
        if self.pan_start is not None:
            self.pan_to(ev)
            return
        h = self.hover
        if h is None or self.background is None:
            return
        now = time.perf_counter()
        if now - self.last_motion < 0.03:                      # (at most about thirty looks a second)
            return
        self.last_motion = now
        if ev.inaxes is not self.ax or ev.xdata is None:
            self.hide_hover()
            return
        if h.get("kind") == "genes":                              # (Selectivity: the gene under the pointer, whatever the axes' scales)
            if h.get("boxes") is not None:                        # (bars and violins: the one the pointer is on, anywhere on it)
                b = h["boxes"]
                inside = np.flatnonzero((b[:, 0] <= ev.xdata) & (ev.xdata <= b[:, 1]) & (b[:, 2] <= ev.ydata) & (ev.ydata <= b[:, 3]))
                if not len(inside):
                    self.hide_hover()
                    return
                i = int(inside[0])
            else:
                pts = self.ax.transData.transform(np.column_stack([h["x"], h["y"]]))
                d2 = (pts[:, 0] - ev.x) ** 2 + (pts[:, 1] - ev.y) ** 2
                i = int(np.argmin(d2)) if len(d2) else -1
                if i < 0 or d2[i] > HOVER_PX ** 2:
                    self.hide_hover()
                    return
            text = h["text"][i] if "text" in h else f"{h['names'][i]}\n{h['x'][i]:.3g}, {h['y'][i]:.3g}"
            if self.group_tip_at(h, i, text):
                return
            self.canvas.restore_region(self.background)
            self.hover_group = i
            self.tip.set_text(text)
            self.tip.xy = (h["x"][i], h["y"][i])
            self.place_tip()
            self.tip.set_visible(True)
            self.ax.draw_artist(self.tip)
            self.canvas.blit(self.fig.bbox)
            return
        if h.get("kind") == "groups":                             # (Per group: the group's circle under the pointer, as for a cell)
            pts = self.ax.transData.transform(np.column_stack([h["x"], h["y"]]))
            d2 = (pts[:, 0] - ev.x) ** 2 + (pts[:, 1] - ev.y) ** 2
            reach = np.maximum(np.sqrt(h["areas"]) / 2 * self.fig.dpi / 72, HOVER_PX)      # (the circle's radius in pixels: its area is in points squared)
            inside = np.flatnonzero(d2 <= reach ** 2)
            if not len(inside):
                self.hide_hover()
                return
            i = int(inside[np.argmin(d2[inside] / reach[inside] ** 2)])           # (of overlapping circles, the one whose middle is nearest, for its size)
            lines = [h["full"][i], f"{h['counts'][i]:,} cells"]
            for gene, value in zip(h["genes"], (h["x"][i], h["y"][i])):
                lines.append(f"mean {gene}: {both_scales(value, h['scale'])}")
            if self.group_tip_at(h, i, "\n".join(lines)):
                return
            self.canvas.restore_region(self.background)
            self.hover_group = i
            self.tip.set_text("\n".join(lines))
            self.tip.xy = (h["x"][i], h["y"][i])
            self.place_tip()
            self.tip.set_visible(True)
            self.ax.draw_artist(self.tip)
            self.canvas.blit(self.fig.bbox)
            return
        x0, x1 = self.ax.get_xlim()
        y0, y1 = self.ax.get_ylim()
        box = self.ax.bbox
        sx, sy = box.width / abs(x1 - x0), box.height / abs(y1 - y0)
        d2 = ((h["x"] - ev.xdata) * sx) ** 2 + ((h["y"] - ev.ydata) * sy) ** 2
        i = int(np.argmin(d2)) if len(d2) else -1
        if i < 0 or d2[i] > HOVER_PX ** 2:
            self.hide_hover()
            return
        g = h["group"][i]
        self.canvas.restore_region(self.background)
        if g != self.hover_group:
            self.hover_group = g
            same = h["group"] == g
            self.hover_count = int(same.sum())
            self.pluses.set_offsets(np.column_stack([h["x"][same], h["y"][same]]))
        lines = [f"{h['full'][g]}", f"{self.hover_count:,} cells"]
        for gene, value in zip(h["genes"], (h["ox"][i], h["oy"][i])):
            lines.append(f"{gene}: {both_scales(value, h['scale'])}")
        self.tip.set_text("\n".join(lines))
        self.tip.xy = (h["x"][i], h["y"][i])
        self.place_tip()
        self.tip.set_visible(True)
        self.ax.draw_artist(self.pluses)
        self.ax.draw_artist(self.tip)
        self.canvas.blit(self.fig.bbox)

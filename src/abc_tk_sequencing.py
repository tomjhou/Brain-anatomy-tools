"""Single-cell sequencing datasets of the Allen Brain Cell atlas, in the UMAP viewer: nearly every gene, but no positions, so no section maps.

They open the way a dataset of the user's own does (abc_tk_own.py: SequencingDataset stands in for its OwnDataset), with two differences: the cells'
types and their places in the UMAP are the atlas's published ones, and the expression (20 times too big for memory) stays on the disk, in the by-gene
copy of the raw counts (abc_core.build_by_gene_copy), from which one gene is read in a moment.

The files are big and used by nothing else, so they have a folder of their own (location()), on any drive: it is asked for the first time.

What is made from the downloaded files, once, beside the raw counts (prepare()):
  * <raw>.by_gene/    the by-gene copy;
  * <raw>.cells.pkl   the cells: their types, donor, sex, dissection, UMAP place, total counts, and which row of the raw counts each is."""
import json
import os
import re
import shutil
import tkinter as tk
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tkinter import ttk

import numpy as np
import pandas as pd
import scipy.sparse as sp

import abc_core as core
from abc_tk_own import PER_CELL, OwnDataset, level_display_name

TAXONOMY = "Consensus-WMB-integrated-taxonomy"
TAXONOMY_LEVELS = ("class", "subclass", "supertype", "cluster", "neurotransmitter")
CELLS_VERSION = 1
MAX_SUBSET_CELLS = 100_000          # a subproject's expression is held in memory (100,000 of these cells: some 3 GB)
MEANS_THREADS = max(1, min(4, (os.cpu_count() or 2) // 2))
PROJECT_KEY = "atlas_sequencing"    # in a project folder's own_dataset.json: the key (in DATASETS) of the dataset it shows
LOCATION_FILE = core.CACHE_DIR / "sequencing_location.json"
FOLDER_NAME = "ABC_sequencing"


class SequencingSet:
    """One dataset. `directory`: its folder in the atlas; `raw_file`: its raw counts there; `title`: its line in the launch screen's dropdown; `short`: its
    name in windows and project folders; `disk_gb`: the room its download and what is made from it take."""

    def __init__(self, key, directory, raw_file, title, short, download_gb, disk_gb, facts):
        self.key, self.directory, self.raw_file, self.title, self.short = key, directory, raw_file, title, short
        self.download_gb, self.disk_gb = download_gb, disk_gb
        self.facts = facts                      # its column of the launch screen's Dataset info (the rows: abc_core.DATASET_FACTS; one it lacks shows a dash)

    def files(self):
        """(directory, file, kind) of what is downloaded."""
        return [(TAXONOMY, "cluster_to_cluster_annotation_membership", "metadata"), (TAXONOMY, "cell_to_cluster_membership", "metadata"),
                (TAXONOMY, "cell_2d_embedding_coordinates", "metadata"), (self.directory, "library", "metadata"), (self.directory, "donor", "metadata"),
                (self.directory, "cell_metadata", "metadata"), (self.directory, self.raw_file, "data")]


DATASETS = {d.key: d for d in (
    SequencingSet("Macosko-10X-MB", "Consensus-WMB-Macosko-10X", "Macosko-10X-MB/raw", "Macosko midbrain (sequencing: UMAP only, 21,205 genes)", "Macosko midbrain", 5.3, 25, {
        "Made by": "Macosko lab, Broad Institute (Langlieb et al., 2023)", "Sex": "5 females and 4 males", "Part of the brain": "Midbrain (dissected pieces)",
        "Coronal sections": "None (no positions)", "Cells measured": "613,087", "Cells with a cell type": "612,671 (99.9%)", "Neurons": "296,797",
        "Cells with a CCF position": "None", "Subclasses / clusters found": "289 / 3,365 (newer cell types)", "Genes measured": "21,205",
        "Shared with the other panel": "485 of the Allen 500", "Imputed genes": "None", "Transcripts per cell (median)": "about 5,400",
        "Genes detected per cell (median)": "about 2,600",
        "Values the browser shows": "Linear: count scaled to 10,000 per cell\nLog: log2(1 + that), as Seurat's LogNormalize",
        "Allen's log2 file (worked out from the data)": "Not used (raw counts only are downloaded)", "Imputed values": "None",
        "Cell volume": "None (sequencing: dissociated cells)"}),
)}


chosen = [None]                     # the key of the one chosen on the launch screen (None: an atlas brain is), while the program runs


# ---- where the files are

def location():
    """The folder of the sequencing downloads, or None when it has not been chosen (or is not there: a drive that is not connected)."""
    try:
        with open(LOCATION_FILE, encoding="utf-8") as f:
            folder = Path(json.load(f)["folder"])
        return folder if folder.is_dir() else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


def set_location(folder):
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    LOCATION_FILE.parent.mkdir(parents=True, exist_ok=True)
    with open(LOCATION_FILE, "w", encoding="utf-8") as f:
        json.dump({"folder": str(folder)}, f, indent=2)


def suggest_location(drives):
    """ABC_sequencing at the root of the local drive with the most room (`drives`: (root, free bytes, size), see list_local_drives), unless one is there already."""
    for root, _free, _size in drives:
        if (Path(root) / FOLDER_NAME / "metadata").is_dir():
            return Path(root) / FOLDER_NAME
    best = max(drives, key=lambda d: d[1], default=None)
    return (Path(best[0]) if best is not None and os.name == "nt" else Path.home()) / FOLDER_NAME


def ask_location(ds, suggested):
    """The dialog before the first download: what will be downloaded, and into which folder. Returns the folder, or None. (No window of the app is open
    then: it goes in the middle of the monitor the user is working on.)"""
    from tkinter import filedialog
    import screen_area
    root = tk.Tk()
    root.title(f"Download {ds.short}?")
    root.resizable(False, False)
    result = {"folder": None}
    body = ttk.Frame(root, padding=(22, 18))
    body.pack()
    ttk.Label(body, text=f"{ds.short} is not on this computer yet.", font=("Segoe UI", 12, "bold")).pack(anchor="w")
    ttk.Label(body, text=f"The download is {ds.download_gb:.1f} GB. With the fast copy made from it afterward, it takes about {ds.disk_gb} GB on the disk. "
                         "It can go on any drive (a solid-state drive is best).", wraplength=560, justify=tk.LEFT).pack(anchor="w", pady=(6, 12))
    row = ttk.Frame(body)
    row.pack(fill=tk.X)
    var = tk.StringVar(root, str(suggested))
    ttk.Label(row, text="Folder:").pack(side=tk.LEFT)
    ttk.Entry(row, textvariable=var, width=56).pack(side=tk.LEFT, padx=6, fill=tk.X, expand=True)
    room = tk.StringVar(root, "")

    def browse():
        chosen = filedialog.askdirectory(parent=root, title="Folder for the sequencing data", mustexist=False)
        if chosen:
            chosen = Path(chosen)
            var.set(str(chosen if chosen.name == FOLDER_NAME or (chosen / "metadata").is_dir() else chosen / FOLDER_NAME))

    def free_here():
        for p in [Path(var.get()), *Path(var.get()).parents]:
            if p.is_dir():
                return shutil.disk_usage(p).free / 1e9
        return None

    def show_room(*_a):
        try:
            free = free_here()
        except (OSError, ValueError):
            free = None
        room.set("This folder can't be used." if free is None else f"{free:,.0f} GB free there." + ("" if free >= ds.disk_gb else "  That is not enough."))
        ok.state(["!disabled"] if free is not None and free >= ds.disk_gb else ["disabled"])

    def done():
        result["folder"] = Path(var.get())
        root.destroy()

    ttk.Button(row, text="Browse…", command=browse).pack(side=tk.LEFT)
    ttk.Label(body, textvariable=room, foreground="gray30").pack(anchor="w", pady=(4, 0))
    foot = ttk.Frame(body)
    foot.pack(fill=tk.X, pady=(14, 0))
    ttk.Button(foot, text="Cancel", command=root.destroy).pack(side=tk.RIGHT)
    ok = ttk.Button(foot, text="Download", command=done)
    ok.pack(side=tk.RIGHT, padx=(0, 8))
    var.trace_add("write", show_room)
    show_room()
    root.bind("<Escape>", lambda e: root.destroy())
    screen_area.center_on_home(root, vertical=1 / 3)
    root.lift()
    ok.focus_force()
    root.mainloop()
    return result["folder"]


# ---- what is made from the files, once

def cells_path(raw):
    return Path(raw).with_name(Path(raw).stem + ".cells.pkl")


def dissection_of(library):
    """What was dissected, from a library's name (pBICCNsMMrMBSNrSNciF015d210126: SNrSNc): the atlas's own table only says MB for all of the midbrain."""
    m = re.match(r"^pBICCNsMMr(.+?)i?[MF]\d+d\d+", str(library))
    return re.sub(r"^MB(?=.)", "", m.group(1)) if m else "unknown"


def raw_names(raw):
    """(the cells' labels, the genes' symbols) of a raw counts file, in its order."""
    import h5py
    with h5py.File(raw, "r") as f:
        cells = f["obs"][f["obs"].attrs["_index"]].asstr()[:]
        g = f["var"]["gene_symbol"]
        genes = g["categories"].asstr()[:][g["codes"][:]] if isinstance(g, h5py.Group) else g.asstr()[:]
    return cells, genes.astype(str)


def cell_totals(raw, progress=None, chunk=48_000_000):
    """(the sum of its counts, the number of genes detected) of every cell, from the by-gene copy."""
    reader = core._ByGeneReader.reader_for(raw, "X")
    total, detected = np.zeros(reader.n_rows), np.zeros(reader.n_rows, np.int64)
    for a in range(0, len(reader.rows), chunk):
        rows = np.asarray(reader.rows[a:a + chunk])
        total += np.bincount(rows, weights=reader.vals[a:a + chunk], minlength=reader.n_rows)
        detected += np.bincount(rows, minlength=reader.n_rows)
        if progress:
            progress(min(1.0, (a + chunk) / len(reader.rows)))
    return total, detected


def build_cells(ds, paths, progress=None):
    """The table of the cells (see the top), from the downloaded tables: a row for each cell of the raw counts that has a type and a place in the UMAP."""
    raw = paths[ds.raw_file]
    labels, _genes = raw_names(raw)
    index = pd.Index(labels, dtype=object)

    def pick(name, columns):
        """The rows of a big table for this file's cells (it is read in pieces: it has the cells of the whole brain)."""
        parts = []
        for t in pd.read_csv(paths[name], usecols=["cell_label"] + columns, dtype={"cell_label": object}, chunksize=1_000_000):
            at = index.get_indexer(t["cell_label"].to_numpy(object))           # (each row's cell of this file, -1: another file's)
            parts.append(t.loc[at >= 0, columns].set_axis(at[at >= 0]))
        found = pd.concat(parts)
        return found[~found.index.duplicated()].reindex(np.arange(len(index))).set_axis(index)

    library = pick("cell_metadata", ["library_label"])["library_label"]
    alias = pick("cell_to_cluster_membership", ["cluster_alias"])["cluster_alias"]
    place = pick("cell_2d_embedding_coordinates", ["x", "y"])
    keep = np.flatnonzero(alias.notna().to_numpy() & np.isfinite(place[["x", "y"]].to_numpy(float)).all(axis=1))
    cells = pd.DataFrame(index=index[keep])
    terms = pd.read_csv(paths["cluster_to_cluster_annotation_membership"]).pivot(
        index="cluster_alias", columns="cluster_annotation_term_set_name", values="cluster_annotation_term_name")
    mine = alias.iloc[keep].astype(np.int64)
    for level in TAXONOMY_LEVELS:
        cells[level] = pd.Categorical(mine.map(terms[level]).fillna("unassigned").to_numpy())
    libraries = pd.read_csv(paths["library"]).set_index("library_label")
    lib = library.iloc[keep]
    donor = lib.map(libraries["donor_label"])
    cells["dissection"] = pd.Categorical(lib.map({x: dissection_of(x) for x in lib.unique()}).to_numpy())
    cells["sex"] = pd.Categorical(donor.map(pd.read_csv(paths["donor"]).set_index("donor_label")["donor_sex"]).fillna("unknown").to_numpy())
    cells["donor"] = pd.Categorical(donor.fillna("unknown").to_numpy())
    total, detected = cell_totals(raw, progress)
    cells["counts per cell"], cells["genes per cell"] = total[keep], detected[keep]
    cells["umap_x"], cells["umap_y"] = place["x"].to_numpy(float)[keep], place["y"].to_numpy(float)[keep]
    cells["raw_row"] = keep
    cells.attrs.update(version=CELLS_VERSION, source_size=os.path.getsize(raw), n_raw=len(labels))
    return cells


def load_cells(raw):
    """The saved table of the cells if it is there and made from this file as it is now, else None."""
    try:
        cells = pd.read_pickle(cells_path(raw))
        ok = cells.attrs.get("version") == CELLS_VERSION and cells.attrs.get("source_size") == os.path.getsize(raw)
        return cells if ok else None
    except Exception:
        return None


def prepared_raw(ds):
    """The raw counts file of `ds` if everything made from it is there (then nothing else, and no connection, is needed to open it), else None."""
    folder = location()
    if folder is None:
        return None
    group, kind = ds.raw_file.split("/")
    found = sorted((folder / "expression_matrices" / ds.directory).glob(f"*/{group}-{kind}.h5ad"), reverse=True)          # (the latest release first)
    return next((raw for raw in found if core.by_gene_info(raw) is not None and cells_path(raw).exists()), None)


def prepare(ds, paths, progress=None):
    """Makes what is missing of the by-gene copy and the table of the cells. `progress(fraction)`."""
    raw = paths[ds.raw_file]
    say = progress or (lambda f: None)
    if core.by_gene_info(raw) is None:
        need = core.by_gene_size_needed(raw)
        free = shutil.disk_usage(Path(raw).parent).free
        if need is not None and free < need + 2e9:
            raise OSError(f"the drive has {free / 1e9:.0f} GB free, and the fast copy of the genes needs {need / 1e9:.0f} GB")
        stopped = None
        try:
            core.build_by_gene_copy(raw, progress=lambda f: say(0.85 * f), chunk=48_000_000)          # (bigger blocks: fewer, longer writes)
        except BaseException as e:
            stopped = e.with_traceback(None)                             # (its frames hold the unfinished files open)
        if stopped is not None:
            import gc
            gc.collect()
            part = core.by_gene_folder(raw)
            shutil.rmtree(part.with_name(part.name + ".building"), ignore_errors=True)          # (many GB, of no use: it is made from the beginning again)
            raise stopped
    if load_cells(raw) is None:
        cells = build_cells(ds, paths, lambda f: say(0.9 + 0.1 * f))
        work = cells_path(raw).with_suffix(".building")
        cells.to_pickle(work)
        os.replace(work, cells_path(raw))
    say(1.0)


# ---- the dataset

class SequencingDataset(OwnDataset):
    """The cells, and their expression read from the by-gene copy: each cell scaled to 10,000 counts, then log2(1 + x), as for a dataset of the user's own."""

    max_subset_cells = MAX_SUBSET_CELLS

    def __init__(self, ds, raw):
        cells = load_cells(raw)
        reader = core._ByGeneReader.reader_for(raw, "X")
        if cells is None or reader is None:
            raise ValueError("the files made from the download are missing or damaged")
        self.ds, self.reader = ds, reader
        self.rows = cells["raw_row"].to_numpy()
        groups = [c for c in (*TAXONOMY_LEVELS, "dissection", "sex", "donor") if cells[c].nunique() > 1]
        super().__init__(raw, cells, cells[["umap_x", "umap_y"]].to_numpy(float), raw_names(raw)[1], None, "counts", "cp10k", groups,
                         ["counts per cell", "genes per cell"])
        self.level_names = {c: level_display_name(c) for c in groups}
        self.level_has_ids = {c: c in ("class", "subclass", "supertype", "cluster") for c in groups}
        total = cells["counts per cell"].to_numpy(float)
        self.scale = np.divide(PER_CELL, total, out=np.zeros(len(total)), where=total > 0)

    @property
    def title(self):
        return f"{self.ds.short} — {len(self.obs):,} cells"

    def column(self, gene, scale):
        j = self.gene_index(gene)
        if j is None and self.number_name(gene) is not None:
            return self.number_values(gene)
        if j is None:
            raise KeyError(gene)
        linear = self.reader.column(j)[self.rows] * self.scale
        return linear if scale == "linear" else np.log2(1.0 + linear)

    def _gene_runs(self, most):
        """The genes in runs of about `most` stored values each, and no more than 1,000 genes: [(first gene, one past the last)]."""
        ptr, n = self.reader.colptr, self.reader.n_cols
        edges = [0]
        while edges[-1] < n:
            g = edges[-1]
            edges.append(int(min(n, g + 1000, max(g + 1, np.searchsorted(ptr, ptr[g] + most, side="right") - 1))))
        return list(zip(edges[:-1], edges[1:]))

    def group_means_levels(self, by_level, progress=None, cancelled=None):
        """The mean linear expression of every gene in every group, at several levels in one pass: {level: genes x groups} for `by_level`, {level: (codes,
        number of groups)}. None if `cancelled()` said so."""
        source = {}                 # a level whose groups are made of whole groups of a finer one is added up from that one, not from the cells
        for k in sorted(by_level, key=lambda k: by_level[k][1]):
            for j in sorted(by_level, key=lambda j: by_level[j][1]):
                (ck, nk), (cj, nj) = by_level[k], by_level[j]
                if nj <= nk or not np.array_equal(ck < 0, cj < 0):
                    continue
                to = np.zeros(nj, np.int64)
                ok = cj >= 0
                to[cj[ok]] = ck[ok]
                if np.array_equal(to[cj[ok]], ck[ok]):
                    source[k] = (j, sp.csr_matrix((np.ones(nj), (np.arange(nj), to)), shape=(nj, nk)))
        # The rest are sums over the cells: (genes x cells) times (cells x groups), the second one holding each cell's scale in the column of its group in
        # each of these levels. The genes' stretches of the by-gene copy are the first one's rows as they are, so nothing is made of them, and the
        # multiplication (scipy's, which leaves Python's lock alone) runs on a few threads, a stretch of genes each.
        direct = [k for k in by_level if k not in source]
        first = dict(zip(direct, np.cumsum([0] + [by_level[k][1] for k in direct])))          # (where each level's columns start)
        cell = np.concatenate([np.flatnonzero(by_level[k][0] >= 0) for k in direct])
        column = np.concatenate([by_level[k][0][by_level[k][0] >= 0] + first[k] for k in direct])
        groups = sp.csr_matrix((self.scale[cell], (self.rows[cell], column)), shape=(self.reader.n_rows, sum(by_level[k][1] for k in direct)))
        size = {k: np.maximum(np.bincount(c[c >= 0], minlength=n).astype(float), 1.0) for k, (c, n) in by_level.items()}
        out = {k: np.zeros((self.reader.n_cols, n), np.float32) for k, (_c, n) in by_level.items()}
        finest_first = sorted(by_level, key=lambda k: -by_level[k][1])

        def work(piece):
            g0, g1 = piece
            if cancelled is not None and cancelled():
                return g0
            a, b = int(ptr[g0]), int(ptr[g1])
            genes = sp.csr_matrix((self.reader.vals[a:b], self.reader.rows[a:b], (ptr[g0:g1 + 1] - a).astype(np.int32)), shape=(g1 - g0, self.reader.n_rows))
            added = (genes @ groups).toarray()
            sums = {}
            for k in finest_first:
                sums[k] = sums[source[k][0]] @ source[k][1] if k in source else added[:, first[k]:first[k] + by_level[k][1]]
                out[k][g0:g1] = sums[k] / size[k]
            return g1

        ptr = self.reader.colptr
        with ThreadPoolExecutor(MEANS_THREADS) as pool:
            for g1 in pool.map(work, self._gene_runs(12_000_000)):
                if progress is not None:
                    progress(g1 / self.reader.n_cols)
        return None if cancelled is not None and cancelled() else out

    def group_means(self, codes, n_groups, step=None):
        return self.group_means_levels({"": (codes, n_groups)})[""]

    def means_file(self, fingerprint):
        """Where Analyze keeps the means of every gene in every group (hundreds of MB: beside the data, not in the program's folder)."""
        return self.path.with_name(f"{self.path.stem}.means_{fingerprint}.npz")

    def subset(self, rows):
        """The dataset of the cells at `rows`, its expression in memory (an OwnDataset, which is saved whole in its project folder)."""
        rows = np.asarray(rows)
        if len(rows) > MAX_SUBSET_CELLS:
            raise ValueError(f"a subproject of this dataset can have at most {MAX_SUBSET_CELLS:,} cells ({len(rows):,} are chosen)")
        place = np.full(self.reader.n_rows, -1, np.int32)                # (which cell of the subset a row of the raw counts is)
        place[self.rows[rows]] = np.arange(len(rows), dtype=np.int32)
        scale = self.scale[rows]
        data, indices, per_gene = [], [], []
        ptr = self.reader.colptr
        for g0, g1 in self._gene_runs(24_000_000):
            a, b = int(ptr[g0]), int(ptr[g1])
            new = place[self.reader.rows[a:b]]
            ok = np.flatnonzero(new >= 0)
            new = new[ok]
            data.append(np.log2(1.0 + self.reader.vals[a:b][ok] * scale[new]).astype(np.float32))
            indices.append(new)
            per_gene.append(np.diff(np.searchsorted(ok, ptr[g0:g1 + 1] - a)))
        ptr = np.concatenate([[0], np.cumsum(np.concatenate(per_gene))])
        log2 = sp.csc_matrix((np.concatenate(data), np.concatenate(indices), ptr), shape=(len(rows), self.reader.n_cols))
        log2.sort_indices()
        obs = self.obs.iloc[rows].copy()
        keep = [c for c in self.groups if obs[c].nunique() > 1] or list(self.groups)
        return OwnDataset(self.path, obs, None, self.gene_names, log2, self.kind, self.normalization, keep, self.numbers)


# ---- the project folder

def project_key(folder):
    """The key of the dataset that the project `folder` shows, or None: another kind of project, or a subset of one of these (which has its own expression)."""
    from abc_tk_own import read_project
    saved = read_project(folder) or {}
    key = saved.get(PROJECT_KEY)
    return key if key in DATASETS and not saved.get("subset") else None


def project_folder(out_folder, ds):
    return Path(out_folder) / f"sequencing_{ds.key}"


def write_project(folder, own):
    """The project folder: the file that says what it shows, statistics, and an umap_coords.csv that only says where the cells are: a folder with
    that file is a saved project (the launch screen's list), and a copy of the cells (111 MB) took ten minutes to write to a network drive, for nothing:
    they are read from beside the raw counts. Made once: neither changes."""
    import time
    from abc_tk_own import PROJECT_FILE, STATISTICS_FILE
    folder = Path(folder)
    if (folder / PROJECT_FILE).exists() and (folder / "umap_coords.csv").exists():
        return
    folder.mkdir(parents=True, exist_ok=True)
    when = time.strftime("%Y-%m-%d %H:%M")
    (folder / "umap_coords.csv").write_text(f"# The cells of this project are not copied here. They are in {cells_path(own.path)}\n", encoding="utf-8")
    lines = ["Statistics of this project", "==========================", f"Written:         {when}", f"Dataset:         {own.ds.short} (Allen Brain Cell atlas, {own.ds.directory})",
             f"File:            {own.path}", f"Cells:           {len(own.obs):,} (those with a cell type)", f"Genes:           {len(own.gene_names):,}",
             "Expression:      raw counts, each cell scaled to 10,000", "UMAP:            the atlas's (of the whole brain)", "", "Groups", "------"]
    lines += [f"{own.level_names[c]:<28} {own.obs[c].nunique():,} values" for c in own.groups]
    (folder / STATISTICS_FILE).write_text("\n".join(lines) + "\n", encoding="utf-8")
    with open(folder / PROJECT_FILE, "w", encoding="utf-8") as f:
        json.dump({"source": str(own.path), PROJECT_KEY: own.ds.key, "normalization": own.normalization, "kind": own.kind, "n_cells": len(own.obs),
                   "n_genes": len(own.gene_names), "groups": own.groups, "numbers": own.numbers, "written": when}, f, indent=2)

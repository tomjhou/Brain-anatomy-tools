"""The data and rendering layer of the ABC atlas browser, importable on its own.

Everything here is independent of any window: reading the cell metadata and the per-section spatial table, the section grid and
single-section pictures (colored by class, subclass, supertype, cluster, a chosen group, or by a gene's expression), gene lookup,
the per-section z-coordinate table. It was moved out of ABC_atlas_browser.py (which imports it back), so that other front ends (the
Tk pickers) can use the same code. Importing this module has no side effects beyond making the local cache folder: no windows,
no downloads, and no matplotlib backend is chosen (pictures are rendered off-screen on plain Agg figures).

The atlas cache object (`abc_cache`) is always passed in, never global.
"""

import os
import re
import sys
import json
import pickle
import math
import time
import hashlib
import threading
from pathlib import Path
import numpy as np
import pandas as pd
import anndata
from PIL import Image
import matplotlib.colors as mcolors
from matplotlib.figure import Figure
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.image import imread


# Resolved from this script's own folder, not the working directory, so the app
# finds the same data wherever it's launched from. The packaged program (PyInstaller: see packaging/) has no folder of its own to write in
# (its files are replaced by every new version), so it keeps its caches, settings and the default atlas and output folders under
# %LOCALAPPDATA%\JhouLab\ABCAtlasBrowser instead: SCRIPT_DIR is the "program" folder in there and the defaults are beside it.
if getattr(sys, 'frozen', False):
    SCRIPT_DIR = Path(os.environ.get('LOCALAPPDATA') or Path.home()) / 'JhouLab' / 'ABCAtlasBrowser' / 'program'
    SCRIPT_DIR.mkdir(parents=True, exist_ok=True)
else:
    SCRIPT_DIR = Path(__file__).resolve().parent

# Where the default atlas cache and output folders go: beside the "program" folder when packaged, and beside the repository when run from
# the source (the code is in the repository's src folder, so that is two levels up).
DEFAULTS_DIR = SCRIPT_DIR.parent if getattr(sys, 'frozen', False) else SCRIPT_DIR.parent.parent


# Local cache dir for anything expensive to regenerate but cheap to keep on
# disk (the section-picker grid image, processed .h5ad files, ...). Defined up
# here because the atlas location below is remembered in it.
CACHE_DIR = SCRIPT_DIR / 'cache_local'


# The interactive UMAP viewer's own Settings dialog (hover-highlighting
# on/off, the multi-gene overlay's genes-4-6 marker shape) — a real user
# preference, not disposable/regenerable data, so it lives next to the
# script rather than inside CACHE_DIR.
SETTINGS_FILE = SCRIPT_DIR / 'viewer_settings.json'


# --- The coordinates of a section, where they are shown (the section grid, the single-section viewer's pointer readout): its MERFISH z (the z column of the
# cell metadata, mm; sections are 0.2 mm apart; not a universal coordinate) and its approximate AP from bregma (section_z_text). The AP is the section's
# position along the Allen CCF's anterior-posterior axis (x_ccf, the median of its cells) relative to bregma and counted positive to the front as Paxinos
# does: bregma_ap_mm - x_ccf. Only an offset: there is no exact CCF-to-Paxinos mapping (only registrations such as Chon et al. 2019), the CCF has no skull
# to say how it is levelled (Paxinos puts bregma and lambda at the same height), and the bregma position used is a setting (the launcher's Settings button;
# always kept in viewer_settings.json, whether or not the viewer's own settings persist).


DEFAULT_BREGMA_CCF_AP_MM = 5.40
# ...and its other two coordinates, for a cell's ML and DV (paxinos_coords): the IBL's position of bregma in the CCF (ML 5.739, AP 5.400,
# DV 0.332 mm; iblatlas.atlas ALLEN_CCF_LANDMARKS_MLAPDV_UM['bregma'], the average of five experimenters' picks of the bregma voxel), whose AP is
# the default above. Offsets only: no scaling or tilt between the two brains, so the values are approximate, more so far from bregma.
BREGMA_CCF_ML_MM = 5.739                 # (the midline: fixed)
DEFAULT_BREGMA_CCF_DV_MM = 0.332
# Where lambda is drawn when the 3D view marks it: this far behind bregma, on the midline and at bregma's height (the head is levelled so that the two are
# at the same height). A typical adult mouse; there is no exact value for the CCF brain (add_injections_3d.py has its own copy of this number).
LAMBDA_BEHIND_BREGMA_MM = 4.2


DEFAULT_DATASET_SETTING = 'MERFISH-C57BL6J-638850'
# (these settings are always kept in viewer_settings.json, whether or not the viewer's own settings persist)
COORD_SETTINGS = {'bregma_ap_mm': DEFAULT_BREGMA_CCF_AP_MM, 'bregma_dv_mm': DEFAULT_BREGMA_CCF_DV_MM,
                  'reconstructed_coords': True,
                  'diagnostics_3d': False,   # (Settings > Troubleshooting: diagnostics in the 3D pages; add_injections_3d.py reads it from the file)
                  'dataset': DEFAULT_DATASET_SETTING,   # (the atlas brain chosen on the launch screen: a key of DATASETS)
                  'use_imputed': None}       # (None: not asked yet; True: the imputed gene dataset, about 50 GB, is downloaded at start-up; False: only when Imputed Gene is chosen)


def load_coordinate_settings():
    """Read the z-coordinate setting from SETTINGS_FILE into COORD_SETTINGS (anything unreadable leaves the defaults)."""
    try:
        with open(SETTINGS_FILE, 'r', encoding='utf-8') as f:
            on_disk = json.load(f)
        if not isinstance(on_disk, dict):
            return
        COORD_SETTINGS['reconstructed_coords'] = bool(on_disk.get('reconstructed_coords', True))
        COORD_SETTINGS['diagnostics_3d'] = on_disk.get('diagnostics_3d') is True
        if on_disk.get('dataset') in DATASETS:
            COORD_SETTINGS['dataset'] = on_disk['dataset']
        if isinstance(on_disk.get('use_imputed'), bool):
            COORD_SETTINGS['use_imputed'] = on_disk['use_imputed']
        bregma = float(on_disk.get('bregma_ap_mm'))
        if 0.0 < bregma < 13.5:
            COORD_SETTINGS['bregma_ap_mm'] = bregma
    except Exception:
        pass
    try:
        bregma_dv = float(on_disk.get('bregma_dv_mm'))
        if -5.0 < bregma_dv < 8.0:
            COORD_SETTINGS['bregma_dv_mm'] = bregma_dv
    except Exception:
        pass


def save_coordinate_settings():
    """Write the z-coordinate setting into SETTINGS_FILE, keeping whatever else is in it. Best effort."""
    on_disk = {}
    try:
        with open(SETTINGS_FILE, 'r', encoding='utf-8') as f:
            loaded = json.load(f)
        if isinstance(loaded, dict):
            on_disk = loaded
    except Exception:
        pass
    on_disk.pop('z_mode', None)                                  # (an earlier version's choice of the z coordinate to label sections with: both are shown now)
    on_disk['bregma_ap_mm'] = COORD_SETTINGS['bregma_ap_mm']
    on_disk['bregma_dv_mm'] = COORD_SETTINGS['bregma_dv_mm']
    on_disk['reconstructed_coords'] = bool(COORD_SETTINGS['reconstructed_coords'])
    on_disk['diagnostics_3d'] = bool(COORD_SETTINGS.get('diagnostics_3d', False))
    on_disk['dataset'] = COORD_SETTINGS['dataset']
    if COORD_SETTINGS['use_imputed'] is not None:
        on_disk['use_imputed'] = bool(COORD_SETTINGS['use_imputed'])
    try:
        SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(SETTINGS_FILE, 'w', encoding='utf-8') as f:
            json.dump(on_disk, f, indent=2)
    except Exception as e:
        print(f"Warning: could not save the coordinate setting ({e})")


# The per-section values behind those labels: {'z': {section label: mm}, 'ccf_ap': {section label: mm}}, each the median over the
# section's cells, read straight from the atlas's cell metadata (and CCF) tables, once, in a background thread, and kept in a small
# file next to the other caches (keyed on the source files) so later launches only read that.
SECTION_COORDS_CACHE_VERSION = 1


section_coords_state = {'table': None, 'thread': None, 'error': None, 'with_ccf': False}


section_coords_lock = threading.Lock()


def _read_section_coordinates(abc_cache, with_ccf):
    meta_path = abc_cache.get_metadata_path(directory=dataset().directory, file_name='cell_metadata_with_cluster_annotation')
    ccf_path = abc_cache.get_metadata_path(directory=dataset().ccf_directory, file_name=CCF_COORDS_FILE_NAME) if with_ccf else None
    key = '|'.join(f"{p}|{os.stat(p).st_mtime_ns}|{os.stat(p).st_size}" for p in (meta_path, ccf_path) if p is not None)
    cache_path = CACHE_DIR / f"section_coords_v{SECTION_COORDS_CACHE_VERSION}_{hashlib.md5(key.encode('utf-8')).hexdigest()[:16]}.json"
    try:
        with open(cache_path, 'r', encoding='utf-8') as f:
            table = json.load(f)
        if isinstance(table, dict) and 'z' in table:
            return table
    except Exception:
        pass
    header = pd.read_csv(meta_path, nrows=0).columns.tolist()
    wanted = [header[0], SECTION_COL] + (['z'] if 'z' in header else [])
    meta = pd.read_csv(meta_path, index_col=0, converters={0: str}, usecols=wanted)
    table = {'z': {}, 'ccf_ap': {}}
    if 'z' in meta.columns:
        z = pd.to_numeric(meta['z'], errors='coerce').groupby(meta[SECTION_COL]).median().dropna()
        table['z'] = {str(label): float(value) for label, value in z.items()}
    if ccf_path is not None:
        ccf_header = pd.read_csv(ccf_path, nrows=0).columns.tolist()
        ccf = pd.read_csv(ccf_path, index_col=0, dtype={ccf_header[0]: str}, usecols=[ccf_header[0], 'x'])
        sections = meta[SECTION_COL].reindex(ccf.index)
        ap = pd.to_numeric(ccf['x'], errors='coerce').groupby(sections).median().dropna()
        table['ccf_ap'] = {str(label): float(value) for label, value in ap.items()}
    try:
        with open(cache_path, 'w', encoding='utf-8') as f:
            json.dump(table, f)
    except Exception as e:
        print(f"Could not save the section coordinate table ({e}).")
    return table


def start_section_coordinate_load(abc_cache):
    """Start reading the per-section coordinate table in the background, if that hasn't been done (or the setting now needs the CCF
    part that an earlier read left out). Never raises."""
    needs_ccf = True            # (the section maps and the grid show the AP from bregma as well as the MERFISH z, whatever Settings labels sections with)
    try:
        with_ccf = needs_ccf and not ccf_files_missing(abc_cache)
    except Exception:
        with_ccf = False
    with section_coords_lock:
        state = section_coords_state
        if state['thread'] is not None and (state['with_ccf'] or not with_ccf):
            return
        state.update(table=None, error=None, with_ccf=with_ccf)

        def work():
            try:
                state['table'] = _read_section_coordinates(abc_cache, with_ccf)
            except Exception as e:
                state['error'] = e
                print(f"Could not read the section coordinates ({e}).")

        state['thread'] = threading.Thread(target=work, daemon=True)
        state['thread'].start()


def section_z_text(section_label, abc_cache=None, wait=False, short=False):
    """The section's MERFISH z and its approximate AP from bregma, as text ('' if neither is known, or not yet read: `wait` makes this wait for the table, which
    is quick after the first time; just the one that is known if only one is). `short` is for tight places."""
    if abc_cache is not None:
        start_section_coordinate_load(abc_cache)
    thread = section_coords_state['thread']
    if wait and thread is not None and thread.is_alive():
        thread.join()
    table = section_coords_state['table']
    if not table:
        return ''
    label = str(section_label)
    z = table['z'].get(label)
    ccf_ap = table['ccf_ap'].get(label)
    ap = paxinos_coords(ccf_ap)[0] if ccf_ap is not None else None
    parts = []
    if z is not None:
        parts.append(f"z {z:.2f}" if short else f"MERFISH section z = {z:.2f} mm")
    if ap is not None:
        parts.append(f"AP {ap:+.2f}" if short else f"AP from bregma = {ap:+.2f} mm (approx.)")
    return (", " if short else "; ").join(parts)


def section_coords(section_label):
    """(the section's own z, its CCF AP), in mm, whichever coordinate Settings labels sections with; None for one not known (or the table not
    yet read: see start_section_coordinate_load)."""
    table = section_coords_state['table']
    if not table:
        return None, None
    label = str(section_label)
    return table['z'].get(label), table['ccf_ap'].get(label)


def paxinos_coords(ccf_ap, ccf_dv=None, ccf_ml=None):
    """Approximate coordinates (AP, ML, DV in mm) of a CCF position, as offsets from bregma's place in the CCF (the Settings' AP and DV, and the
    midline for ML): AP positive toward the front, ML the CCF's own left-to-right coordinate less the midline's (so positive on the right, not an
    absolute distance), DV negative below bregma. ML and DV are None when their CCF coordinates are not given."""
    ap = COORD_SETTINGS['bregma_ap_mm'] - ccf_ap
    ml = ccf_ml - BREGMA_CCF_ML_MM if ccf_ml is not None else None
    dv = COORD_SETTINGS['bregma_dv_mm'] - ccf_dv if ccf_dv is not None else None
    return ap, ml, dv


# ---------------------------------------------------------------------------
# Cell type subset selection
# ---------------------------------------------------------------------------
# Non-neuron classes in the ABC atlas taxonomy are numbered 30-34 (e.g.
# "30 Astro-Epen", ..., "34 Immune"); everything else is a neuron class.
NON_NEURON_CLASS_IDS = {30, 31, 32, 33, 34}


# Column identifying which physical tissue section (coronal slice) each cell
# came from, e.g. "C57BL6J-638850.36".
SECTION_COL = 'brain_section_label'


# Prints a "[zoom-filter] ..." line every time filter_main_scatter_to_
# viewport (or its section-panel equivalent) runs, showing the cell count
# before/after filtering — useful while tuning ZOOM_BITMAP_ONLY_MAX_
# MULTIPLIER itself, noisy otherwise (it fires on every settle past the
# threshold), so off by default.
ZOOM_DEBUG_DIAGNOSTICS = True  # TODO: set back to False once the section-cache speed/orientation issue is confirmed fixed


# ---- The MERFISH brains of the ABC atlas that the browser can show. One of them is in use at a time (dataset(), changed by use_dataset): the one
# chosen on the launch screen, or, for a saved project, the one it was made from.

class AtlasDataset:
    """One MERFISH brain of the atlas. `directory`: its folder in the atlas (its metadata table and raw counts), which is also what project.json
    records; `raw_file`: the name of its raw counts there; `ccf_directory`: the folder of its cells' CCF coordinates; `cache_name`: prefixed onto
    the names of cached pictures, so that two brains' never collide; `tag`: put into the names of its projects' folders ('' for the first brain,
    whose projects were there before there was a choice)."""

    def __init__(self, directory, raw_file, ccf_directory, cache_name, tag, title, has_reconstructed=False, has_imputed=False, first_section_in_front=False):
        self.directory, self.raw_file, self.ccf_directory, self.cache_name, self.tag, self.title = directory, raw_file, ccf_directory, cache_name, tag, title
        self.has_reconstructed = has_reconstructed              # Allen's reconstructed coordinates, and the CCF regions resampled to them
        self.has_imputed = has_imputed                          # the imputed gene dataset
        self.first_section_in_front = first_section_in_front    # the sections are numbered from the front of the brain (else from the back)


DATASETS = {d.directory: d for d in (
    AtlasDataset('MERFISH-C57BL6J-638850', 'C57BL6J-638850/raw', 'MERFISH-C57BL6J-638850-CCF', 'merfish_c57bl6j_638850', '',
                 'Allen 638850 (male, 59 sections, 500 genes + imputed)', has_reconstructed=True, has_imputed=True),
    AtlasDataset('Zhuang-ABCA-1', 'Zhuang-ABCA-1/raw', 'Zhuang-ABCA-1-CCF', 'zhuang_abca_1', 'ABCA1',
                 'Zhuang ABCA-1 (female, half brain, 147 sections, 1,122 genes)', first_section_in_front=True),
    AtlasDataset('Zhuang-ABCA-2', 'Zhuang-ABCA-2/raw', 'Zhuang-ABCA-2-CCF', 'zhuang_abca_2', 'ABCA2',
                 'Zhuang ABCA-2 (male, half brain, 66 sections, 1,122 genes)', first_section_in_front=True),
)}
# The table of the launch screen's Dataset info: (what, the value for each brain, in the order of DATASETS). Counted from the atlas's own files (release
# 20261201); the transcripts and genes per cell are medians of a sample of 33,000 to 81,000 of the cells with a type.
DATASET_FACTS = (
    ("Made by", ("Allen Institute (Yao et al., 2023)", "Zhuang lab, Harvard (Zhang et al., 2023)", "Zhuang lab, Harvard (Zhang et al., 2023)")),
    ("Sex", ("Male", "Female", "Male")),
    ("Part of the brain", ("Both halves", "Mostly the left half", "Mostly the left half")),
    ("Coronal sections", ("59", "147", "66")),
    ("Typical section spacing", ("0.2 mm", "0.1 mm", "0.2 mm")),
    ("Section 1 is at the", ("Back", "Front", "Front")),
    ("Cells measured", ("4,334,174", "4,167,870", "1,915,594")),
    ("Cells with a cell type", ("3,938,808 (91%)", "2,846,908 (68%)", "1,227,408 (64%)")),
    ("Neurons", ("2,247,585", "1,212,741", "526,834")),
    ("Cells with a CCF position", ("3,739,961", "2,616,328", "1,056,520")),
    ("Subclasses / clusters found", ("338 / 5,320", "338 / 5,168", "338 / 4,947")),
    ("Genes measured", ("500", "1,122", "1,122 (same as ABCA-1)")),
    ("Shared with the other panel", ("477", "477", "477")),
    ("Imputed genes", ("8,460", "None", "None")),
    ("Values the browser shows", ("Linear: raw count\nLog: log2(1 + count)\nImputed genes, Log: Allen's imputed log2 values\nImputed genes, Linear: 2^log2 − 1",
                                  "Linear: raw count\nLog: log2(1 + count)", "Linear: raw count\nLog: log2(1 + count)")),
    ("Allen's log2 file (worked out from the data)", ("log2(1 + count × 1000 ÷ cell volume in µm³): counts per 1,000 µm³",
                                                      "log2(1 + count ÷ cell's total × 208): every cell's total made 208",
                                                      "log2(1 + count ÷ cell's total × 208): every cell's total made 208")),
    ("Imputed values", ("log2 of 10x counts per million (CPM + 1), averaged over similar 10x cells", "None", "None")),
    ("Cell volume", ("Worked out from the log2 file: 100 to 3,000 µm³ (median 1,114)", "Not available", "Not available")),
    ("Transcripts per cell (median)", ("about 550", "about 230", "about 180")),
    ("Genes detected per cell (median)", ("about 130", "about 100", "about 85")),
)
# The atlas's other datasets, which the browser cannot open yet: the launch screen's list of them (More datasets). In groups: (group, what that means, ((name, species, what
# part of the brain, cells, genes, "donors / sections", GB of raw counts, the page about it on the Allen's site), ...)). Counted from the files of release
# 20261201 (the Allen's pages give other numbers for some, which are of a part of the cells or of an earlier release).
ATLAS_PAGES = "https://alleninstitute.github.io/abc_atlas_access/descriptions/"
OTHER_DATASETS = (
    ("Spatial", "has section maps, like the brains you can open", (
        ("Zhuang ABCA-3", "Mouse", "Whole brain, sagittal", 2_081_549, 1_122, "1 / 23", 0.7, "Zhuang-ABCA-3"),
        ("Zhuang ABCA-4", "Mouse", "Whole brain, sagittal (few sections)", 215_278, 1_122, "1 / 3", 0.1, "Zhuang-ABCA-4"),
        ("HMBA basal ganglia, MERSCOPE", "Human", "Basal ganglia", 6_992_128, 314, "1 / 95", 0.9, "HMBA-Spatial-BG"),
        ("SEA-AD caudate, Xenium", "Human", "Caudate; Alzheimer's disease", 1_541_475, 464, "10 / 35", 0.3, "SEA-AD-CaH-spatial"),
        ("HMBA basal ganglia, MERSCOPE", "Macaque", "Basal ganglia", 7_901_286, 315, "1 / 86", 1.8, "HMBA-Spatial-BG"),
        ("HMBA basal ganglia, Xenium", "Marmoset", "Basal ganglia", 1_355_089, 541, "1 / 46", 0.3, "HMBA-Spatial-BG"),
        ("HMBA subcortex, Xenium", "Marmoset", "Subcortex", 5_580_065, 300, "1 / 47", 1.1, "HMBA-Subcortex-Spatial-Marmoset"))),
    ("Single-cell sequencing", "nearly every gene, but no section maps", (
        ("Allen whole mouse brain, 10x", "Mouse", "Whole brain", 4_059_388, 32_285, "", 150.8, "WMB_dataset"),
        ("Macosko whole mouse brain, 10x", "Mouse", "Whole brain (its midbrain can be opened: see the Brain list)", 3_736_281, 21_205, "55", 22.7, "Consensus-WMB-dataset"),
        ("Aging mouse brain, 10x", "Mouse", "Selected regions; adult and aged", 1_162_565, 32_285, "108", 13.9, "Zeng_Aging_Mouse_dataset"),
        ("Developing visual cortex, 10x", "Mouse", "Visual cortex; embryo to adult", 568_654, 32_285, "53", 7.3, "Dev-Mouse-Vis-Cortex-dataset"),
        ("Siletti whole human brain, 10x", "Human", "Whole brain", 3_369_219, 59_357, "4", 37.6, "WHB_dataset"),
        ("SEA-AD multiregion, 10x", "Human", "Cortex and hippocampus; Alzheimer's disease", 6_013_346, 36_601, "84", 76.5, "SEA-AD-Multiregion-10X"),
        ("SEA-AD caudate, 10x", "Human", "Caudate; Alzheimer's disease", 886_037, 36_601, "41", 11.5, "SEA-AD-CaH-10X"),
        ("ASAP Parkinson's collection, 10x", "Human", "Several regions; Parkinson's disease", 2_796_736, 36_601, "211", 15.8, "ASAP-PMDBS_dataset"),
        ("HMBA basal ganglia, 10x", "Human", "Basal ganglia", 1_683_105, 36_601, "10", 16.0, "HMBA-10XMultiome-BG"),
        ("HMBA basal ganglia, 10x", "Macaque", "Basal ganglia", 839_102, 35_219, "8", 7.5, "HMBA-10XMultiome-BG"),
        ("HMBA basal ganglia, 10x", "Marmoset", "Basal ganglia", 414_575, 35_787, "4", 3.9, "HMBA-10XMultiome-BG"),
        ("HMBA subcortex, 10x", "Marmoset", "Subcortex", 678_917, 35_787, "4", 6.7, "HMBA-Subcortex-10XMultiome-Marmoset"),
        ("HMBA Patch-seq", "Macaque", "Basal ganglia; with cell recordings", 717, 39_670, "70", 0.1, "HMBA-Macaque-PatchSeq-BG"))),
)
DEFAULT_DATASET = DEFAULT_DATASET_SETTING
_dataset_in_use = [DATASETS[DEFAULT_DATASET]]
on_dataset_change = []          # functions called (without arguments) when another brain is put in use: they drop what they keep of the last one


def dataset():
    """The atlas brain in use."""
    return _dataset_in_use[0]


def use_dataset(directory):
    """Put the brain `directory` (a key of DATASETS) in use, dropping what is kept in memory of the one before."""
    global section_coords_state
    new = DATASETS[directory]
    if new is _dataset_in_use[0]:
        return
    _dataset_in_use[0] = new
    FRAME_STATE['ready'], FRAME_STATE['override'] = False, None
    with section_coords_lock:                    # (a new dict: a read of the last brain's table that is still going fills in the old one)
        section_coords_state = {'table': None, 'thread': None, 'error': None, 'with_ccf': False}
    for forget in on_dataset_change:
        forget()


def dataset_of_section(label):
    """The brain (a key of DATASETS) a section label belongs to: its label begins with the brain's name ('Zhuang-ABCA-2.035'), else the first one's."""
    name = str(label).rsplit('.', 1)[0]
    return name if name in DATASETS else DEFAULT_DATASET


# Which coordinates the cells are placed by. 'raw': the x, y of the cell metadata table. 'reconstructed': Allen's reconstructed x, y, in which the
# sections have been registered to the Common Coordinate Framework (a non-rigid warp of each section, which corrects tissue distortion) and the
# atlas's own regions (resampled_annotation) line up with the cells exactly. Chosen by the 'reconstructed_coords' setting, but only used once its
# files are in the cache (`ready`), and an existing run that was made with ROIs in the other frame is opened in its own (`override`). Everything
# cached from the cells' positions (pictures, run folders' ROI names) carries the frame in its name.
FRAME_STATE = {'ready': False, 'override': None}


def reconstructed_in_use():
    want = (FRAME_STATE['override'] == 'reconstructed') if FRAME_STATE['override'] is not None else bool(COORD_SETTINGS['reconstructed_coords'])
    return bool(want and FRAME_STATE['ready'] and dataset().has_reconstructed)


def section_midline():
    """The x of the middle of the brain in the sections' own coordinates (mm), or None where that is not known (Allen's raw coordinates) or there is only
    one half (a Zhuang brain: its few cells across the midline are not another side)."""
    return BREGMA_CCF_ML_MM if reconstructed_in_use() else None


def dataset_prefix():
    return dataset().cache_name + ('_rc' if reconstructed_in_use() else '')


def coordinate_frame_name():
    return 'reconstructed' if reconstructed_in_use() else 'raw'


# The section-picker grid always shows every section, neuron-only, regardless
# of which cell type / section subset is chosen for the actual UMAP run — so
# there's exactly one canonical cached image, reused across every run.
def grid_cache_png():
    return CACHE_DIR / f'{dataset_prefix()}_section_picker_grid.png'


def grid_cache_layout():
    return CACHE_DIR / f'{dataset_prefix()}_section_picker_grid_layout.json'


GRID_CACHE_DPI = 375  # 300 * 1.25


ANNOTATION_COLUMNS = ('class', 'subclass', 'supertype', 'cluster', 'neurotransmitter', SECTION_COL)     # what load_annotations_aligned() gives
ANNOTATION_CACHE_VERSION = 2  # v2: adds the neurotransmitter


def _index_fingerprint(index):
    """A short fingerprint of a cell-ID index (its length and about a thousand of its values): enough to tell the atlas's own cell order from any other."""
    n = len(index)
    step = max(n // 1000, 1)
    sample = [str(v) for v in index[::step]] + [str(v) for v in index[-3:]]
    return hashlib.md5((f"{n}|" + "|".join(sample)).encode('utf-8')).hexdigest()


def load_annotations_aligned(index, abc_cache):
    """The cell-type annotations (class, subclass, supertype, cluster) and the brain section of every cell in `index`, from the atlas's cell
    metadata table: a DataFrame on `index`, columns as in ANNOTATION_COLUMNS (those the table has), text values, NaN where a cell is not in
    the table. Reading that table (a gigabyte of CSV) takes the better part of a minute, so the result, already in the order of `index`, is kept
    in CACHE_DIR, as a table of codes: later calls with the same cells in the same order take about a second. The cache is keyed on the CSV's
    size and modification time (an updated atlas file is read afresh) and on the index."""
    meta_path = abc_cache.get_metadata_path(directory=dataset().directory, file_name='cell_metadata_with_cluster_annotation')
    st = os.stat(meta_path)
    key = f"{meta_path}|{st.st_mtime_ns}|{st.st_size}|{_index_fingerprint(index)}"
    cache_path = CACHE_DIR / f"annotations_v{ANNOTATION_CACHE_VERSION}_{hashlib.md5(key.encode('utf-8')).hexdigest()[:16]}.pkl"

    def frame(columns):
        out = {}
        for name, (codes, categories) in columns.items():
            values = np.full(len(codes), np.nan, dtype=object)
            known = codes >= 0
            values[known] = categories[codes[known]]
            out[name] = values
        return pd.DataFrame(out, index=index)

    try:
        with open(cache_path, 'rb') as f:
            cached = pickle.load(f)
        if cached.get('n') == len(index):
            return frame(cached['columns'])
    except Exception:
        pass
    header = pd.read_csv(meta_path, nrows=0).columns.tolist()
    wanted = [c for c in ANNOTATION_COLUMNS if c in header]
    # dtype str keeps the cell-ID index as text (long numeric-looking IDs would otherwise lose precision as floats)
    table = pd.read_csv(meta_path, index_col=0, dtype={header[0]: str}, usecols=[header[0]] + wanted)
    aligned = table.reindex(index)
    columns = {}
    for name in wanted:
        categorical = pd.Categorical(aligned[name])
        columns[name] = (np.asarray(categorical.codes), categorical.categories.to_numpy(dtype=object))
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        with open(cache_path, 'wb') as f:
            pickle.dump({'n': len(index), 'columns': columns}, f, protocol=pickle.HIGHEST_PROTOCOL)
    except Exception as e:
        print(f"Could not save the annotation cache ({e}); it will be read from the CSV again next time.")
    return frame(columns)


def get_section_labels(adata, abc_cache):
    """Return a pandas Series of per-cell section labels, aligned to
    adata.obs.index. Prefers the column already present on adata.obs;
    otherwise loads it from the ABC atlas cell_metadata table (through the
    annotation cache: see load_annotations_aligned)."""
    if SECTION_COL in adata.obs.columns:
        return adata.obs[SECTION_COL]
    try:
        annotations = load_annotations_aligned(adata.obs.index, abc_cache)
        if SECTION_COL not in annotations.columns:
            print(f"Warning: '{SECTION_COL}' column not found in cell_metadata; "
                  "section selection unavailable.")
            return None
        return annotations[SECTION_COL]
    except Exception as e:
        print(f"Warning: could not load '{SECTION_COL}' for section selection ({e}).")
        return None


def sanitize_section_token(label):
    """Turn a section label into a short filesystem-safe token for filenames."""
    match = re.search(r'(\d+)\s*$', str(label))
    return match.group(1) if match else re.sub(r'[^A-Za-z0-9]+', '', str(label))


def section_sort_key(label):
    """Sort key that orders section labels numerically by their trailing
    number (e.g. '...36' before '...100'), falling back to plain string
    comparison for labels without one."""
    match = re.search(r'(\d+)\s*$', str(label))
    if match:
        return (0, int(match.group(1)))
    return (1, str(label))


def sorted_sections_descending(unique_sections):
    """The sections from the front of the brain to the back: by descending number, except in a brain numbered from the front."""
    return sorted(unique_sections, key=section_sort_key, reverse=not dataset().first_section_in_front)


SPATIAL_CSV_CHUNK_SIZE = 200_000  # see the chunked read in load_section_spatial_coords()


SPATIAL_CSV_CACHE_VERSION = 3  # v2: adds the section 'z' column; v3: the neurotransmitter


ALIGNED_CACHE_MIN_ROWS = 1_000_000     # only a table of the whole atlas is kept lined up (lining one up by cell ID takes seconds: see _spatial_aligned_cache_path)
SPATIAL_ALIGNED_CACHE_VERSION = 1


def _spatial_aligned_cache_path(cell_metadata_path, index):
    """Where the table, already lined up with the cells of `index` (the atlas's own order, in practice), is kept: it is the same every time, and
    lining it up by the 4 million cell ID strings (building a lookup of them, twice over) takes about four seconds. Keyed on the table's CSV and
    on the index."""
    st = os.stat(cell_metadata_path)
    key = f"{cell_metadata_path}|{st.st_mtime_ns}|{st.st_size}|v{SPATIAL_CSV_CACHE_VERSION}|{_index_fingerprint(index)}"
    return CACHE_DIR / f"spatial_aligned_v{SPATIAL_ALIGNED_CACHE_VERSION}_{hashlib.md5(key.encode('utf-8')).hexdigest()[:16]}.pkl"


def _align_spatial(cell_meta, adata, aligned_path):
    """`cell_meta` lined up with adata.obs.index; kept on disk for next time when it is a table of the whole atlas (without its index, which
    is the one in hand and the slowest part to read back)."""
    result = cell_meta.reindex(adata.obs.index)
    if aligned_path is not None:
        try:
            t0 = time.perf_counter()
            result.reset_index(drop=True).to_pickle(aligned_path)
            if ZOOM_DEBUG_DIAGNOSTICS:
                print(f"[spatial-cache] saved the table lined up with the atlas ({aligned_path.name}) in {time.perf_counter() - t0:.2f}s")
        except Exception as e:
            if ZOOM_DEBUG_DIAGNOSTICS:
                print(f"[spatial-cache] could not save the lined-up table ({e})")
    return result


def atlas_positions(small_index, big_index):
    """The row of each cell of `small_index` (a run's cells) in `big_index` (the atlas's), -1 for one that is not in it. The lookup builds a hash
    table of the 4 million ID strings (a second or two), so the answer is kept on disk for the next time this run is opened."""
    key = f"{_index_fingerprint(small_index)}|{_index_fingerprint(big_index)}"
    path = CACHE_DIR / f"atlas_positions_{hashlib.md5(key.encode('utf-8')).hexdigest()[:16]}.npy"
    check = np.linspace(0, max(len(small_index) - 1, 0), num=min(len(small_index), 50)).astype(int)
    try:
        saved = np.load(path)
        if len(saved) == len(small_index) and all(saved[i] < 0 or big_index[saved[i]] == small_index[i] for i in check):
            return saved
    except Exception:
        pass
    positions = big_index.get_indexer(small_index).astype(np.int32)
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        np.save(path, positions)
    except Exception:
        pass
    return positions


_cell_positions_memo = []     # [(small index, big index, positions)], the latest last (the indexes are kept, so `is` can't be fooled by a reused id)
_CELL_POSITIONS_KEPT = 6


def cell_positions(small_index, big_index):
    """atlas_positions (the row of each cell of `small_index` in `big_index`, -1 if not there), also kept in memory for these two index
    objects: matching millions of cell IDs by string takes seconds (more on a slow processor), and the cells of a run are matched to the
    same file (e.g. the imputed genes') again for every gene shown. Arrays callers get are shared: not to be changed."""
    for small, big, positions in _cell_positions_memo:
        if small is small_index and big is big_index:
            return positions
    positions = atlas_positions(small_index, big_index)
    positions.setflags(write=False)
    _cell_positions_memo.append((small_index, big_index, positions))
    del _cell_positions_memo[:-_CELL_POSITIONS_KEPT]
    return positions


def _spatial_csv_cache_path(cell_metadata_path):
    """Shared (not run-specific) disk-cache path for the full, un-reindexed
    cell_metadata table read by load_section_spatial_coords(). Keyed on the
    source CSV's own mtime+size so a re-downloaded/updated atlas file is
    detected and the cache is rebuilt automatically."""
    st = os.stat(cell_metadata_path)
    key = f"{cell_metadata_path}|{st.st_mtime_ns}|{st.st_size}"
    digest = hashlib.md5(key.encode('utf-8')).hexdigest()[:16]
    return CACHE_DIR / f"spatial_coords_v{SPATIAL_CSV_CACHE_VERSION}_{digest}.pkl"


def load_section_spatial_coords(adata, abc_cache, progress_callback=None):
    """The table of _load_raw_section_spatial_coords, with its x and y replaced by Allen's reconstructed coordinates when the app is using those
    (see FRAME_STATE): the original ones are kept in 'x_raw' / 'y_raw', and 'coord_src' says where each cell's position came from (0: its own
    reconstructed position, 1: estimated from its neighbours' in the same section, 2: the raw position, for a section Allen did not register)."""
    table = _load_raw_section_spatial_coords(adata, abc_cache, progress_callback)
    if table is None:
        return table
    try:
        region = region_indices(adata, abc_cache)
        if region is not None:
            table['parcellation_index'] = region
    except Exception as e:
        print(f"Could not read the regions of the cells ({e}).")
    if not reconstructed_in_use():
        return table
    try:
        x, y, src = reconstructed_positions(adata, abc_cache, table)
        table['x_raw'], table['y_raw'] = table['x'].to_numpy(), table['y'].to_numpy()
        table['x'], table['y'], table['coord_src'] = x, y, src
    except Exception as e:
        print(f"Warning: could not use the reconstructed coordinates ({e}); using the raw ones.")
    return table


REGION_CACHE_VERSION = 1
REGION_NAME_FILE = 'parcellation_to_parcellation_term_membership_name'


def region_indices(adata, abc_cache):
    """The CCF region of each cell of adata, as Allen gives it (the 'parcellation_index' of the reconstructed coordinates table, or of the CCF
    coordinates table if that is the one in the cache): a float array, NaN for a cell without one; None if neither table has been downloaded.
    Kept per set of cells, so the next time is one small file."""
    for file_name in (RECON_COORDS_FILE_NAME, CCF_COORDS_FILE_NAME):
        local_path, _size, present = metadata_file_status(abc_cache, dataset().ccf_directory, file_name)
        if present is True:
            break
    else:
        return None
    key = f"{_file_stamp(local_path)}|v{REGION_CACHE_VERSION}|{_index_fingerprint(adata.obs.index)}"
    path = CACHE_DIR / f"region_aligned_v{REGION_CACHE_VERSION}_{hashlib.md5(key.encode('utf-8')).hexdigest()[:16]}.npy"
    try:
        saved = np.load(path)
        if len(saved) == len(adata.obs.index):
            return saved
    except Exception:
        pass
    table = pd.read_csv(local_path, index_col=0, dtype={'cell_label': str}, usecols=['cell_label', 'parcellation_index'])
    values = table['parcellation_index'].reindex(adata.obs.index).to_numpy(np.float32)
    try:
        np.save(path, values)
    except Exception:
        pass
    return values


def load_region_names(abc_cache):
    """{parcellation_index: (substructure acronym, substructure name, structure name, division name)}: what the regions are called. None if the
    lookup tables cannot be read. The names table is a few tens of kilobytes, fetched if it is not in the cache yet."""
    try:
        acronym_path = abc_cache.get_metadata_path(directory=CCF_PARCELLATION_DIRECTORY, file_name=CCF_PARCELLATION_FILE_NAME)
        acronyms = pd.read_csv(acronym_path).set_index('parcellation_index')
        names = None
        try:
            names = pd.read_csv(abc_cache.get_metadata_path(directory=CCF_PARCELLATION_DIRECTORY, file_name=REGION_NAME_FILE)).set_index('parcellation_index')
        except Exception:
            pass
        out = {}
        for index, row in acronyms.iterrows():
            full = names.loc[index] if names is not None and index in names.index else row
            out[int(index)] = (str(row['substructure']), str(full['substructure']), str(full['structure']), str(full['division']))
        return out
    except Exception as e:
        print(f"Could not read the names of the CCF regions ({e}).")
        return None


RECON_CACHE_VERSION = 1
RECON_FIT_CELLS = 4000              # the thin-plate fit that places a cell Allen left out uses this many of its section's registered cells
RECON_MIN_REGISTERED = 500          # a section with fewer registered cells is left in its raw coordinates


RUN_OPENED_FILE = CACHE_DIR / 'run_opened.json'


def _run_key(folder):
    return os.path.normcase(os.path.abspath(str(folder)))


def run_opened_times():
    """{run folder: the time it was last opened (seconds since the epoch)}, from the small file kept in the cache folder. Empty if there is none."""
    try:
        with open(RUN_OPENED_FILE, 'r', encoding='utf-8') as f:
            loaded = json.load(f)
        return {k: float(v) for k, v in loaded.items()} if isinstance(loaded, dict) else {}
    except Exception:
        return {}


def record_run_opened(folder):
    """Notes that the saved run in `folder` is being opened now (the Load Existing list starts on the run opened last). Best effort."""
    try:
        times = run_opened_times()
        times[_run_key(folder)] = time.time()
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        with open(RUN_OPENED_FILE, 'w', encoding='utf-8') as f:
            json.dump(times, f, indent=1)
    except Exception as e:
        print(f"Could not note that this run was opened ({e}).")


def release_tk_variables(window):
    """Drops the Tk variables a window object keeps as attributes, now, on this thread, while its Tk is still up. A Tk variable that is freed
    later by the garbage collector, on whatever thread happens to run it (a loader's, say), prints "main thread is not in main loop" once for
    each of them. Call it just before the window's root is destroyed."""
    import tkinter as tk
    for name, value in list(vars(window).items()):
        if isinstance(value, tk.Variable):
            setattr(window, name, None)


def _file_stamp(path):
    st = os.stat(path)
    return f"{path}|{st.st_mtime_ns}|{st.st_size}"


def _fill_unregistered(x, y, z, rx, ry):
    """(X, Y, src): the reconstructed position of every cell. `rx`, `ry` are NaN for a cell Allen did not register. In a section that has
    registered cells, one that is missing is placed by a thin-plate spline from raw (x, y) to reconstructed (x, y), fitted on that section's
    registered cells: the two frames differ by a smooth warp of about 0.1 mm, which the spline follows to about 8 um. A section with hardly any
    registered cells keeps its raw positions."""
    from scipy.interpolate import RBFInterpolator
    X, Y = rx.astype(np.float32), ry.astype(np.float32)
    src = np.zeros(len(x), np.int8)
    have = np.isfinite(rx) & np.isfinite(ry)
    zr = np.round(z, 3)
    rng = np.random.default_rng(0)
    for value in np.unique(zr[np.isfinite(zr)]):
        rows = np.flatnonzero(zr == value)
        ok = rows[have[rows]]
        lost = rows[~have[rows]]
        if len(ok) < RECON_MIN_REGISTERED:
            X[rows], Y[rows], src[rows] = x[rows], y[rows], 2
            continue
        if len(lost) == 0:
            continue
        centers = rng.choice(ok, min(RECON_FIT_CELLS, len(ok)), replace=False)
        spline = RBFInterpolator(np.column_stack([x[centers], y[centers]]), np.column_stack([rx[centers], ry[centers]]),
                                 kernel='thin_plate_spline', smoothing=1e-3, neighbors=80)
        guess = spline(np.column_stack([x[lost], y[lost]]))
        X[lost], Y[lost], src[lost] = guess[:, 0], guess[:, 1], 1
    return X, Y, src


def _full_reconstructed(abc_cache):
    """(labels, x, y, src) for every cell of the atlas's metadata table, in its order. Made once from the two tables (a minute) and kept."""
    meta_path = abc_cache.get_metadata_path(directory=dataset().directory, file_name='cell_metadata_with_cluster_annotation')
    recon_path = abc_cache.get_metadata_path(directory=dataset().ccf_directory, file_name=RECON_COORDS_FILE_NAME)
    key = f"{_file_stamp(meta_path)}|{_file_stamp(recon_path)}|v{RECON_CACHE_VERSION}"
    full_path = CACHE_DIR / f"recon_full_v{RECON_CACHE_VERSION}_{hashlib.md5(key.encode('utf-8')).hexdigest()[:16]}.npz"
    pickle_path = _spatial_csv_cache_path(meta_path)
    if pickle_path.exists():
        meta = pd.read_pickle(pickle_path)
    else:
        meta = pd.read_csv(meta_path, index_col=0, converters={0: str}, usecols=[0, 'x', 'y', 'z'])
    if full_path.exists():
        try:
            saved = np.load(full_path)
            if len(saved['x']) == len(meta):
                return meta.index, saved['x'], saved['y'], saved['src']
        except Exception:
            pass
    print("Placing the cells by Allen's reconstructed coordinates (done once, about a minute)...", flush=True)
    t0 = time.perf_counter()
    recon = pd.read_csv(recon_path, index_col=0, dtype={'cell_label': str}, usecols=['cell_label', 'x', 'y'])
    aligned = recon.reindex(meta.index)
    X, Y, src = _fill_unregistered(meta['x'].to_numpy(float), meta['y'].to_numpy(float), meta['z'].to_numpy(float),
                                   aligned['x'].to_numpy(float), aligned['y'].to_numpy(float))
    try:
        np.savez(full_path, x=X, y=Y, src=src)
    except Exception as e:
        print(f"Could not keep the reconstructed positions ({e}).")
    print(f"Reconstructed positions ready in {time.perf_counter() - t0:.0f} s: {int((src == 0).sum()):,} cells registered by Allen, "
          f"{int((src == 1).sum()):,} placed from their neighbours, {int((src == 2).sum()):,} in sections Allen did not register (raw positions).", flush=True)
    return meta.index, X, Y, src


def reconstructed_positions(adata, abc_cache, raw_table):
    """(x, y, src) arrays lined up with adata's cells (see load_section_spatial_coords). The same cell has the same position whatever the
    AnnData: they come from one table of the whole atlas. Kept per set of cells, so the next time is one small file."""
    meta_path = abc_cache.get_metadata_path(directory=dataset().directory, file_name='cell_metadata_with_cluster_annotation')
    recon_path = abc_cache.get_metadata_path(directory=dataset().ccf_directory, file_name=RECON_COORDS_FILE_NAME)
    key = f"{_file_stamp(meta_path)}|{_file_stamp(recon_path)}|v{RECON_CACHE_VERSION}|{_index_fingerprint(adata.obs.index)}"
    path = CACHE_DIR / f"recon_aligned_v{RECON_CACHE_VERSION}_{hashlib.md5(key.encode('utf-8')).hexdigest()[:16]}.npz"
    if path.exists():
        try:
            saved = np.load(path)
            if len(saved['x']) == len(adata.obs.index):
                return saved['x'], saved['y'], saved['src']
        except Exception:
            pass
    labels, X, Y, src = _full_reconstructed(abc_cache)
    positions = atlas_positions(adata.obs.index, labels)
    found = positions >= 0
    x = np.where(found, X[np.maximum(positions, 0)], raw_table['x'].to_numpy(np.float32))
    y = np.where(found, Y[np.maximum(positions, 0)], raw_table['y'].to_numpy(np.float32))
    s = np.where(found, src[np.maximum(positions, 0)], 2).astype(np.int8)
    try:
        np.savez(path, x=x, y=y, src=s)
    except Exception:
        pass
    return x, y, s


def _load_raw_section_spatial_coords(adata, abc_cache, progress_callback=None):
    """Load per-cell 'x'/'y' spatial coordinates (and 'class'/'subclass'/
    'supertype'/'cluster', if available) from the ABC atlas cell_metadata table (these
    aren't normally joined into adata), aligned to adata.obs.index. Used for
    the GUI thumbnail grid and the ROI/group spatial maps — not persisted
    onto adata. Returns None on failure.

    `progress_callback`, if given, is called as `progress_callback(rows_read,
    total_rows)` after each chunk of the underlying CSV is read — see
    SPATIAL_CSV_CHUNK_SIZE — so a caller polling from another thread (e.g.
    show_processing_dialog's Cancel-button loop) can show real progress.
    `total_rows` is None if it couldn't be determined up front."""
    try:
        cell_metadata_path = abc_cache.get_metadata_path(
            directory=dataset().directory,
            file_name='cell_metadata_with_cluster_annotation'
        )
        header_cols = pd.read_csv(cell_metadata_path, nrows=0).columns.tolist()
        if 'x' not in header_cols or 'y' not in header_cols:
            print("Warning: 'x'/'y' spatial columns not found in cell_metadata; "
                  "GUI section picker unavailable.")
            return None
        index_col_name = header_cols[0]
        wanted_cols = [c for c in ['x', 'y', 'z', 'class', 'subclass', 'supertype', 'cluster', 'neurotransmitter'] if c in header_cols]

        aligned_path = None
        if len(adata.obs.index) >= ALIGNED_CACHE_MIN_ROWS:
            try:
                aligned_path = _spatial_aligned_cache_path(cell_metadata_path, adata.obs.index)
                if aligned_path.exists():                                   # (the table lined up with these cells, kept from an earlier time)
                    t0 = time.perf_counter()
                    table = pd.read_pickle(aligned_path)
                    if len(table) == len(adata.obs.index):
                        table.index = adata.obs.index
                        if ZOOM_DEBUG_DIAGNOSTICS:
                            caller = sys._getframe(1)
                            print(f"[spatial-cache] loaded {len(table)} rows, already lined up with the cells, in {time.perf_counter() - t0:.3f}s "
                                  f"for {caller.f_code.co_name} ({Path(caller.f_code.co_filename).name}:{caller.f_lineno})")
                        if progress_callback is not None:
                            progress_callback(len(table), len(table))
                        return table
            except Exception as e:
                if ZOOM_DEBUG_DIAGNOSTICS:
                    print(f"[spatial-cache] the lined-up table could not be read ({e}); making it again")

        cache_path = None
        try:
            cache_path = _spatial_csv_cache_path(cell_metadata_path)
            if cache_path.exists():
                t0 = time.perf_counter()
                cell_meta = pd.read_pickle(cache_path)
                if ZOOM_DEBUG_DIAGNOSTICS:
                    caller = sys._getframe(1)
                    print(f"[spatial-cache] loaded {len(cell_meta)} rows from disk cache in "
                          f"{time.perf_counter() - t0:.3f}s ({cache_path.name}) for {caller.f_code.co_name} "
                          f"({Path(caller.f_code.co_filename).name}:{caller.f_lineno})")
                if progress_callback is not None:
                    progress_callback(len(cell_meta), len(cell_meta))
                return _align_spatial(cell_meta, adata, aligned_path)
        except Exception as e:
            if ZOOM_DEBUG_DIAGNOSTICS:
                print(f"[spatial-cache] cache read failed, falling back to CSV ({e})")

        total_rows = None
        if progress_callback is not None:
            # A cheap-ish extra pass (raw line counting, not CSV parsing) so
            # progress can be reported as a real percentage. Only bothered
            # with when a caller actually wants progress.
            try:
                with open(cell_metadata_path, 'rb') as f:
                    total_rows = sum(1 for _ in f) - 1  # minus the header line
            except Exception:
                total_rows = None

        # Read in chunks rather than one single pd.read_csv() call. This
        # file is multi-million-row, and pandas' C parser doesn't release
        # the GIL during a single read — when this function runs in a
        # background thread (see handle_double_click's use of it) to keep
        # the "Processing..." dialog's Cancel button responsive, one giant
        # blocking call starves the main thread of any chance to run for
        # the *entire* read, making Cancel do nothing until it's already
        # too late. Chunked reads return control to Python between chunks,
        # giving the GIL — and thus the main thread's polling loop — real
        # opportunities to run throughout, not just at the very end; it also
        # gives us a natural point to report progress.
        reader = pd.read_csv(
            cell_metadata_path, index_col=0, converters={0: str},
            usecols=[index_col_name] + wanted_cols, chunksize=SPATIAL_CSV_CHUNK_SIZE,
            dtype={'neurotransmitter': str},          # (blank for most non-neurons: a chunk with none would otherwise be read as numbers)
        )
        chunks = []
        rows_read = 0
        for chunk in reader:
            chunks.append(chunk)
            rows_read += len(chunk)
            if progress_callback is not None:
                progress_callback(rows_read, total_rows)
        cell_meta = pd.concat(chunks)
        if cache_path is not None:
            try:
                t0 = time.perf_counter()
                cell_meta.to_pickle(cache_path)
                if ZOOM_DEBUG_DIAGNOSTICS:
                    print(f"[spatial-cache] saved {len(cell_meta)} rows to disk cache in "
                          f"{time.perf_counter() - t0:.3f}s ({cache_path.name})")
            except Exception as e:
                if ZOOM_DEBUG_DIAGNOSTICS:
                    print(f"[spatial-cache] cache save failed ({e})")
        return _align_spatial(cell_meta, adata, aligned_path)
    except Exception as e:
        print(f"Warning: could not load spatial coordinates for GUI section picker ({e}).")
        return None


def ensure_spatial_load_started(spatial_cache, adata, abc_cache):
    """Starts a background thread loading the full spatial coordinates
    dataframe into spatial_cache['df'], unless one's already loaded or
    already in flight — idempotent, so it's safe to call from multiple
    places (the grid picker opening, a double-click, a single-section
    window's own hover/gene-view code) without ever starting more than one
    redundant load; later callers just find spatial_cache['load_thread']
    already set and wait on that instead.

    `spatial_cache` must be a dict with 'df'/'load_thread'/'load_progress'
    ({'rows':, 'total':})/'load_error' keys — see prompt_section_selection_
    gui's own spatial_cache, which callers are expected to share (by
    reference) rather than each keeping a separate one."""
    if spatial_cache['df'] is not None or spatial_cache['load_thread'] is not None:
        return

    def worker():
        try:
            spatial_cache['df'] = load_section_spatial_coords(
                adata, abc_cache,
                progress_callback=lambda rows, total: spatial_cache['load_progress'].update(rows=rows, total=total),
            )
        except Exception as e:
            spatial_cache['load_error'] = e
            # Cleared (not left pointing at this now-finished thread) so a
            # later call sees neither df nor load_thread set and retries,
            # instead of treating a failed load as permanent.
            spatial_cache['load_thread'] = None

    thread = threading.Thread(target=worker, daemon=True)
    spatial_cache['load_thread'] = thread
    thread.start()


# ---------------------------------------------------------------------------
# CCF coordinates (Allen common coordinate framework positions) and the 3D view
# ---------------------------------------------------------------------------
# The cell metadata's own x/y/z are in each section's imaging frame: z is just the section's position
# (about 59 discrete planes, 0.2 mm apart), so a 3D plot of them looks like stacked slices. The CCF
# file registers every cell into the Allen reference brain: continuous x (anterior -> posterior),
# y (dorsal -> ventral) and z (left -> right), all in mm, plus a parcellation index naming the region.
# Not part of the normal cache; downloaded (with a confirmation) the first time it is needed.
CCF_DIRECTORY = 'MERFISH-C57BL6J-638850-CCF'


CCF_COORDS_FILE_NAME = 'ccf_coordinates'


CCF_PARCELLATION_DIRECTORY = 'Allen-CCF-2020'


CCF_PARCELLATION_FILE_NAME = 'parcellation_to_parcellation_term_membership_acronym'


CCF_FILES = ((CCF_DIRECTORY, CCF_COORDS_FILE_NAME), (CCF_PARCELLATION_DIRECTORY, CCF_PARCELLATION_FILE_NAME))


# For the reconstructed coordinates: each cell's x, y, z in Allen's reconstructed space (a table), and the CCF annotation resampled into that same
# space (a volume: [x, y, section] voxels of 10, 10 and 200 um, the labels of the CCF's regions). Part of the first download when the setting asks
# for them, else downloaded (with a progress window, not a question) when first needed.
RECON_COORDS_FILE_NAME = 'reconstructed_coordinates'
RECON_ANNOTATION_FILE_NAME = 'resampled_annotation'
RECON_FILES = ((CCF_DIRECTORY, RECON_COORDS_FILE_NAME, 'metadata'), (CCF_DIRECTORY, RECON_ANNOTATION_FILE_NAME, 'data'))


def metadata_file_status(abc_cache, directory, file_name):
    """(local_path, expected_size_bytes, is_present) for an atlas metadata file, without downloading
    it; (None, None, None) if abc_atlas_access's internals no longer answer this (same private-API
    reach as is_data_file_cached)."""
    try:
        attributes = abc_cache.cache._manifest.get_file_attributes(directory=directory, file_name=file_name)
        return Path(attributes.local_path), int(attributes.file_size), file_complete(abc_cache, attributes)
    except Exception:
        return None, None, None


def manifest_files(manifest_data):
    """Every file an atlas release manifest (its JSON, as a dict) lists: {"directory: name[/kind]": {url, version, size, relative_path,
    file_hash}}. (The manifest nests them as file_listing -> directory -> kind of data -> name [-> kind of file] -> "files" -> file type.)"""
    out = {}

    def walk(node, names):
        if not isinstance(node, dict):
            return
        files = node.get("files")
        if isinstance(files, dict) and files:
            info = next(iter(files.values()))
            if isinstance(info, dict) and "relative_path" in info:
                out[names[0] + ": " + "/".join(names[2:])] = info
                return
        for k, v in node.items():
            walk(v, names + [k])
    for directory, node in (manifest_data.get("file_listing") or {}).items():
        walk(node, [directory])
    return out


def release_changes_in_use(old_data, new_data, cache_dir):
    """What switching from the release manifest old_data to new_data (JSON dicts) changes among the atlas files on this computer (those of the
    old release that are downloaded, under cache_dir): [{"name", "old_version", "new_version" (None: the new release no longer has it),
    "size" (bytes to download, 0 if none)}], sorted by name. Empty: none of them changes, so switching downloads nothing again."""
    cache_dir = Path(cache_dir)
    old, new = manifest_files(old_data), manifest_files(new_data)
    changes = []
    for name, o in old.items():
        if not (cache_dir / o["relative_path"]).exists():
            continue                                    # (not on this computer: nothing to lose or download again)
        n = new.get(name)
        if n is None:
            changes.append({"name": name, "old_version": o.get("version"), "new_version": None, "size": 0})
        elif n.get("relative_path") != o["relative_path"] or n.get("file_hash") != o.get("file_hash"):
            changes.append({"name": name, "old_version": o.get("version"), "new_version": n.get("version"),
                            "size": 0 if (cache_dir / n["relative_path"]).exists() else int(n.get("size") or 0)})
    return sorted(changes, key=lambda c: c["name"])


def file_complete(abc_cache, attributes):
    """Whether an atlas file is in the local cache whole. abc_atlas_access writes a download straight to its final name, so a download cut
    short (the program closed partway) leaves a file that is there but not whole; it records the ones that finished, and when the file is next
    asked for it downloads a file not on that record again, from the start. Here too, then, a file not on the record is not there: otherwise it
    looked downloaded, the download at start-up (start_atlas_prefetch) was not started again, and the file was fetched later, unannounced.
    (Working offline the record is not consulted: there is nothing to download it again from.)"""
    cache = abc_cache.cache
    if not cache._file_exists(attributes):
        return False
    check = getattr(cache, "_check_successful_download", None)
    if check is None or type(cache).__name__ != "S3CloudCache":
        return True
    return bool(check(attributes))


def ccf_files():
    """CCF_FILES of the brain in use."""
    return ((dataset().ccf_directory, CCF_COORDS_FILE_NAME), (CCF_PARCELLATION_DIRECTORY, CCF_PARCELLATION_FILE_NAME))


def ccf_files_missing(abc_cache, files=None):
    """[(directory, file_name, expected_bytes, local_path)] of the CCF files (or of `files`) not yet in the local cache."""
    files = ccf_files() if files is None else files
    missing = []
    for directory, file_name, *_kind in files:
        local_path, size, present = metadata_file_status(abc_cache, directory, file_name)
        if present is not True:
            missing.append((directory, file_name, size, local_path))
    return missing


IMPUTED_DATASET_DIRECTORY = 'MERFISH-C57BL6J-638850-imputed'


IMPUTED_DATASET_FILE_NAME = 'C57BL6J-638850-imputed/log2'


def load_imputed_adata(abc_cache):
    """Opens the imputed-gene-expression MERFISH dataset (C57BL6J-638850-
    imputed/log2 — log2-scale imputed values covering far more genes than
    the standard 500-gene panel) in backed mode, same as the module-level
    `adata` load. Backed opening itself is fast (only the header, not X, is
    read); the slow part users actually wait on is abc_cache downloading
    the file to local cache the first time, which this doesn't (and can't
    easily) report progress for — callers should run this off the main
    thread and show an indeterminate-progress dialog around it, same as
    ensure_imputed_gene_dataset_loaded does."""
    h5ad_path = abc_cache.get_data_path(
        directory=IMPUTED_DATASET_DIRECTORY,
        file_name=IMPUTED_DATASET_FILE_NAME,
    )
    return anndata.read_h5ad(h5ad_path, backed='r')


def extract_leading_numeric_id(series):
    """Pull the leading integer ID off ABC atlas category strings like
    '30 Astro-Epen' -> 30. Returns a float Series (NaN where no match).

    Regex-extracts only the *unique* strings in `series`, then maps that
    back onto every row via a dict lookup — class/subclass/supertype/
    cluster/leiden labels each have only a few hundred to a few thousand
    distinct values even when `series` itself is millions of rows (one row
    per cell), so this does orders of magnitude less regex work than
    running str.extract over every row directly."""
    s = series.astype(str).str.strip()
    uniques = s.unique()
    extracted = pd.Series(uniques).str.extract(r'^(\d+)')[0]
    id_by_value = dict(zip(uniques, pd.to_numeric(extracted, errors='coerce')))
    return s.map(id_by_value)


DEFAULT_GREY_RGBA = (0.8, 0.8, 0.8, 1.0)


def class_id_to_color(cid):
    """Deterministic, bright color for a given ABC atlas class ID — a
    function of the ID's own value (golden-angle-stepped hue), not of which
    other classes happen to be present in whatever's currently being
    plotted. That statelessness is what keeps a given class the same color
    everywhere it's drawn (grid, single-section picker, ROI map, ...);
    computing a palette from only the locally-visible classes (the previous
    approach) assigns colors by each class's *rank* within that local set,
    which differs from one view to another and made the same class look
    like a different color depending on what else was in the view."""
    golden_angle = 0.6180339887498949
    hue = (cid * golden_angle) % 1.0
    r, g, b = mcolors.hsv_to_rgb((hue, 0.95, 0.95))
    return (r, g, b, 1.0)


def build_neuron_class_colors(class_ids_all, grey=DEFAULT_GREY_RGBA, color_ids_all=None):
    """Given a float array of per-cell class IDs (NaN allowed), return
    (point_colors_all, neuron_mask_all): an Nx4 RGBA array coloring each
    neuron by class (bright, evenly-spaced hues, stable per class ID — see
    class_id_to_color) and gray for everything else (non-neurons and
    unknown/NaN classes), plus the boolean neuron mask. Returns (None, None)
    if class_ids_all is None.

    `color_ids_all`, if given, is a parallel array of IDs at another
    taxonomy level (subclass/supertype/cluster) to color neurons by instead
    of class. Which cells count as neurons is still decided by class, so
    non-neurons stay gray at every level; a neuron whose ID at that level is
    unknown (NaN) is gray too."""
    if class_ids_all is None:
        return None, None
    neuron_mask_all = ~np.isin(class_ids_all, list(NON_NEURON_CLASS_IDS))
    point_colors_all = np.tile(np.array(grey), (len(class_ids_all), 1))

    ids_all = class_ids_all if color_ids_all is None else color_ids_all
    neuron_ids = ids_all[neuron_mask_all]
    unique_ids = sorted(pd.unique(neuron_ids[~np.isnan(neuron_ids)]))
    for cid in unique_ids:
        point_colors_all[neuron_mask_all & (ids_all == cid)] = class_id_to_color(cid)

    return point_colors_all, neuron_mask_all


def scatter_gray_then_colored(ax, xs, ys, is_neuron, colors, grey=DEFAULT_GREY_RGBA,
                               gray_size=0.1, colored_size=0.3, linewidths=0):
    """Plot non-neurons in gray first (background layer), then colored
    neurons on top, so the tissue outline stays visible without competing
    for attention."""
    ax.scatter(xs[~is_neuron], ys[~is_neuron], s=gray_size,
               c=np.array(grey).reshape(1, -1), linewidths=linewidths, zorder=1)
    ax.scatter(xs[is_neuron], ys[is_neuron], s=colored_size,
               c=colors[is_neuron], linewidths=linewidths, zorder=2, alpha=0.5)


def section_roi_cache_paths(section_label):
    """Per-section cached background image + its data x/y limits, so
    reopening the ROI picker for the same section is fast the second time
    (skips reloading spatial data and re-scattering every point)."""
    token = sanitize_section_token(section_label)
    stem = f'{dataset_prefix()}_section_roi_{token}'
    return CACHE_DIR / f'{stem}.png', CACHE_DIR / f'{stem}.json'


def gene_expression_cache_paths(section_label, resolved_gene, cell_type_selection='All', color_scale='log',
                                 dataset='standard'):
    """Per-section, per-gene cached expression-color PNG + its max
    expression value, so re-showing a gene already rendered — even in an
    earlier session — is instant instead of re-pulling and re-rasterizing.
    `resolved_gene` should be the canonical-case gene symbol (as returned by
    find_gene_index()), not the raw user-typed query, so differently-cased
    queries for the same gene share one cache entry.

    `cell_type_selection` is part of the key too — 'Neurons'/'NonNeurons'
    grey out the excluded type (see render_gene_expression_array), so a
    cached image from one selection would show the wrong thing reused under
    another. `color_scale` ('linear'/'log') likewise — they're colored
    differently, not just relabeled. `dataset` ('standard'/'imputed')
    likewise — the imputed panel's expression values for a given gene name
    aren't the same numbers as the standard panel's, so they can't share a
    cache entry; left out of the filename for 'standard' so this doesn't
    invalidate every cache built before the imputed dataset existed."""
    section_token = sanitize_section_token(section_label)
    gene_token = re.sub(r'[^A-Za-z0-9]+', '', str(resolved_gene))
    dataset_token = '' if dataset == 'standard' else f'_{dataset}'
    stem = (
        f'{dataset_prefix()}_gene_expr_{section_token}_{gene_token}_'
        f'{cell_type_selection.lower()}_{color_scale}{dataset_token}'
    )
    return CACHE_DIR / f'{stem}.png', CACHE_DIR / f'{stem}.json'


def generate_and_cache_section_image(adata, abc_cache, section_series, section_label, spatial,
                                      figsize, progress_callback=None):
    """Render `section_label`'s background scatter (points only — no ROI
    overlays; those get drawn fresh every time by prompt_subregion_selection)
    to its cached PNG/JSON (see section_roi_cache_paths()).

    `figsize` must be computed by the caller (e.g. via
    compute_figsize_for_screen_height()) and passed in rather than computed
    in here, since that function briefly creates its own tk.Tk() root to
    query the screen — harmless on its own, but see the note on threading
    below.

    Uses a plain, off-screen Agg-backed Figure (matplotlib.figure.Figure +
    FigureCanvasAgg) rather than pyplot's plt.subplots(), which ties into
    whatever interactive backend (TkAgg here) is currently active. This one
    never creates a window or talks to Tkinter at all. That was originally
    meant to make it safe to call from a background thread — it turned out
    not to be enough: even Tk-free work running concurrently with another
    thread's flush_events() calls still produced "main thread is not in
    main loop" errors, apparently from Tcl/Tk's own reentrancy being more
    fragile than "don't touch Tk from the other thread" accounts for. So
    this now expects to be called synchronously, from the *same* thread
    that's driving the event loop — see `progress_callback` below, which is
    how that caller stays responsive instead.

    `progress_callback`, if given, is called as `progress_callback(fraction)`
    after each of this function's four main steps (computing the section's
    x/y coordinates, plotting the scatter, saving the figure, and reading it
    back to record its layout) — coarse compared to a true percentage (none
    of these steps has a natural finer-grained equivalent), but still gives
    the caller a chance to pump the event loop and check for cancellation
    between stages, instead of a bar (and an unresponsive Cancel button)
    frozen for however long the whole thing takes. May raise whatever
    `progress_callback` raises (e.g. to signal the user cancelled).

    Raises RuntimeError if spatial x/y coordinates aren't available, or if
    no cells fall in this section."""
    def report(fraction):
        if progress_callback is not None:
            progress_callback(fraction)

    if spatial is None or 'x' not in spatial.columns or 'y' not in spatial.columns:
        raise RuntimeError("spatial x/y coordinates not available")

    mask = (section_series == section_label).to_numpy()
    # Filter down to this section's rows *before* any per-row work, not
    # after — extract_leading_numeric_id() in particular runs a regex
    # extract, which (unlike pd.to_numeric) isn't vectorized in C, so
    # running it across all of `spatial` (every cell in the dataset) before
    # masking down to the ~thousands belonging to this one section was by
    # far the most expensive part of this function.
    section_spatial = spatial[mask]
    report(0.1)

    xs = pd.to_numeric(section_spatial['x'], errors='coerce').to_numpy()
    ys = pd.to_numeric(section_spatial['y'], errors='coerce').to_numpy()
    report(0.3)
    class_ids = None
    if 'class' in section_spatial.columns:
        class_ids = extract_leading_numeric_id(section_spatial['class']).to_numpy()

    report(0.4)
    valid = ~(np.isnan(xs) | np.isnan(ys))
    report(0.5)
    xs, ys = xs[valid], ys[valid]
    report(0.6)
    if class_ids is not None:
        class_ids = class_ids[valid]
    if len(xs) == 0:
        raise RuntimeError(f"no spatial coordinates for section {section_label}")
    report(0.7)

    fig = Figure(figsize=figsize)
    FigureCanvasAgg(fig)  # attaches itself as fig.canvas; never touches Tk
    ax = fig.add_subplot(111)
    # Same gray-non-neurons/colored-neurons scheme as the thumbnail grid.
    point_colors, neuron_mask = build_neuron_class_colors(class_ids)
    if neuron_mask is not None:
        scatter_gray_then_colored(ax, xs, ys, neuron_mask, point_colors, gray_size=3, colored_size=10)
    else:
        ax.scatter(xs, ys, s=3, c='steelblue', linewidths=0)
    ax.set_aspect('equal')
    ax.invert_yaxis()
    ax.set_xticks([])
    ax.set_yticks([])
    # Without this, matplotlib's generous *default* margins (left≈0.125,
    # right≈0.9, top≈0.88, ...) get baked directly into the saved PNG's own
    # pixel data as blank white space around the plot — no amount of
    # adjusting the *viewer* window's axes/aspect afterward can remove that,
    # since by then it's just part of the image being displayed, not a
    # layout choice anymore. pixel_bbox (below) already correctly records
    # wherever the axes actually lands, so this isn't needed for
    # correctness — but leaving it at the default just means the saved
    # image is mostly blank margin around a small plot.
    fig.subplots_adjust(left=0.02, right=0.98, top=0.98, bottom=0.02)
    report(0.8)

    cache_png, cache_json = section_roi_cache_paths(section_label)
    fig.savefig(cache_png, dpi=150)

    # Read the actual saved image back to get its exact pixel dimensions
    # (matching generate_section_grid_image's approach), then record where
    # the axes actually landed within it.
    saved_img = imread(cache_png)
    img_h, img_w = saved_img.shape[0], saved_img.shape[1]
    frac = ax.get_position()  # figure-fraction Bbox, y-up
    pixel_bbox = [frac.x0 * img_w, frac.x1 * img_w, frac.y0 * img_h, frac.y1 * img_h]

    with open(cache_json, 'w') as f:
        json.dump({
            'pixel_bbox': pixel_bbox,
            'data_xlim': list(ax.get_xlim()),
            'data_ylim': list(ax.get_ylim()),
        }, f)
    print(f"Cached section image to {cache_png} for faster reloads.")
    report(1.0)


def section_level_image_cache_path(section_label, level):
    """Cached PNG of `section_label` colored by a non-class taxonomy level,
    next to (and sharing a name stem with) its class-colored image. The
    layout (JSON) is shared with the class image, so there's no JSON here."""
    cache_png, _cache_json = section_roi_cache_paths(section_label)
    return cache_png.with_name(f'{cache_png.stem}_{level}.png')


def render_section_level_array(section_series, section_label, spatial, level, cached_layout,
                                img_w, img_h, dpi=150, on_progress=None):
    """Render `section_label` colored by taxonomy `level` (subclass,
    supertype or cluster) as an RGBA uint8 array, drawn to match the
    class-colored image from generate_and_cache_section_image(): white
    background, non-neurons gray underneath, neurons on top colored by their
    ID at `level` (class_id_to_color, stable per ID, so a given subclass is
    the same color in every section).

    Placed with the class image's own layout rather than re-deriving one:
    the axes go exactly at cached_layout['pixel_bbox'] with its recorded data
    limits, the same technique render_gene_expression_array() uses, so the
    result can be swapped in for the class image pixel-for-pixel, and the
    ROI overlays and hover lookup (which use the same layout) stay aligned.

    Cached to disk (section_level_image_cache_path); a cached file whose size
    no longer matches img_w x img_h (the class image was regenerated at a
    different size) is ignored and re-rendered. `on_progress(fraction)`, if
    given, is called between stages. Raises ValueError if the level or
    spatial coordinates aren't available."""
    def report(fraction):
        if on_progress is not None:
            on_progress(fraction)

    cache_png = section_level_image_cache_path(section_label, level)
    if cache_png.exists():
        try:
            rgba = np.asarray(Image.open(cache_png).convert('RGBA'), dtype=np.uint8)
            if rgba.shape[:2] == (img_h, img_w):
                return rgba
        except Exception:
            pass  # unreadable; just re-render

    if spatial is None or 'x' not in spatial.columns or 'y' not in spatial.columns:
        raise ValueError("spatial x/y coordinates not available")
    if level not in spatial.columns or 'class' not in spatial.columns:
        raise ValueError(f"'{level}' labels not available in the cell metadata")
    report(0.0)

    # Filter to this section before any per-row work (see generate_and_cache_
    # section_image: the ID regex isn't vectorized, so run it on this
    # section's cells only).
    section_spatial = spatial[(section_series == section_label).to_numpy()]
    xs = pd.to_numeric(section_spatial['x'], errors='coerce').to_numpy()
    ys = pd.to_numeric(section_spatial['y'], errors='coerce').to_numpy()
    class_ids = extract_leading_numeric_id(section_spatial['class']).to_numpy()
    level_ids = extract_leading_numeric_id(section_spatial[level]).to_numpy()
    valid = ~(np.isnan(xs) | np.isnan(ys))
    xs, ys, class_ids, level_ids = xs[valid], ys[valid], class_ids[valid], level_ids[valid]
    if len(xs) == 0:
        raise ValueError(f"no spatial coordinates for section {section_label}")
    report(0.3)

    point_colors, neuron_mask = build_neuron_class_colors(class_ids, color_ids_all=level_ids)
    fig = Figure(figsize=(img_w / dpi, img_h / dpi), dpi=dpi)
    FigureCanvasAgg(fig)
    px_x0, px_x1, px_y0, px_y1 = cached_layout['pixel_bbox']
    ax = fig.add_axes([px_x0 / img_w, px_y0 / img_h, (px_x1 - px_x0) / img_w, (px_y1 - px_y0) / img_h])
    # Same point sizes and layering as the class image.
    scatter_gray_then_colored(ax, xs, ys, neuron_mask, point_colors, gray_size=3, colored_size=10)
    ax.set_xlim(cached_layout['data_xlim'])
    ax.set_ylim(cached_layout['data_ylim'])
    ax.set_xticks([])
    ax.set_yticks([])
    report(0.6)
    fig.canvas.draw()  # rasterizing the scatter — the slow step for large sections
    rgba = np.asarray(fig.canvas.buffer_rgba()).copy()
    report(0.9)

    try:
        Image.fromarray(rgba, mode='RGBA').save(cache_png)
    except Exception as e:
        print(f"Warning: could not cache {level}-colored image for section {section_label}: {e}")
    report(1.0)
    return rgba


def render_group_highlight_array(section_series, section_label, spatial, level, number, cached_layout, img_w, img_h, dpi=150):
    """Render `section_label` with the cells of one taxonomy group marked: those whose `level` (class, subclass, supertype or cluster)
    ID, the number a label such as '05 IT-ET Glut' starts with, is `number` are drawn in gold, every other cell dim grey, on black.
    Placed like render_gene_expression_array's picture (the axes exactly at cached_layout's pixel_bbox and data limits), so it can be
    swapped in for the others. Not cached on disk. Returns (RGBA uint8 array, number of cells in the group, the group's label, '' if
    this section has none of it). Raises ValueError if the level or spatial coordinates aren't available."""
    if spatial is None or 'x' not in spatial.columns or 'y' not in spatial.columns:
        raise ValueError("spatial x/y coordinates not available")
    if level not in spatial.columns:
        raise ValueError(f"'{level}' labels not available in the cell metadata")
    section_spatial = spatial[(section_series == section_label).to_numpy()]
    xs = pd.to_numeric(section_spatial['x'], errors='coerce').to_numpy()
    ys = pd.to_numeric(section_spatial['y'], errors='coerce').to_numpy()
    ids = extract_leading_numeric_id(section_spatial[level]).to_numpy()
    names = section_spatial[level].astype(str).to_numpy()
    valid = ~(np.isnan(xs) | np.isnan(ys))
    xs, ys, ids, names = xs[valid], ys[valid], ids[valid], names[valid]
    if len(xs) == 0:
        raise ValueError(f"no spatial coordinates for section {section_label}")
    in_group = ids == float(number)
    label = str(names[in_group][0]).strip() if in_group.any() else ''

    fig = Figure(figsize=(img_w / dpi, img_h / dpi), dpi=dpi)
    FigureCanvasAgg(fig)
    fig.patch.set_facecolor('black')
    px_x0, px_x1, px_y0, px_y1 = cached_layout['pixel_bbox']
    ax = fig.add_axes([px_x0 / img_w, px_y0 / img_h, (px_x1 - px_x0) / img_w, (px_y1 - px_y0) / img_h])
    ax.set_facecolor('black')
    ax.scatter(xs[~in_group], ys[~in_group], c=[[0.28, 0.28, 0.28]], s=3, linewidths=0)
    if in_group.any():
        ax.scatter(xs[in_group], ys[in_group], c=[[1.0, 0.84, 0.0]], s=10, linewidths=0)
    ax.set_xlim(cached_layout['data_xlim'])
    ax.set_ylim(cached_layout['data_ylim'])
    ax.set_xticks([])
    ax.set_yticks([])
    for spine in ax.spines.values():
        spine.set_visible(False)
    fig.canvas.draw()
    return np.asarray(fig.canvas.buffer_rgba()).copy(), int(in_group.sum()), label


GROUP_HIGHLIGHT_COLORS = [(1.0, 0.84, 0.0), (0.0, 0.85, 1.0), (1.0, 0.25, 0.85), (0.35, 1.0, 0.25), (1.0, 0.45, 0.1), (0.65, 0.5, 1.0),
                          (1.0, 0.2, 0.2), (0.0, 1.0, 0.7)]


# A group target of Specific group(s): one group's number (or name), or a tuple of them that are one group together, typed in parentheses.
def in_group(values, target):
    """Which of `values` (an array of group keys: numbers, or names) belong to `target`: one key, or a tuple of keys that are one group together."""
    return np.isin(values, list(target)) if isinstance(target, tuple) else values == target


def target_members(target):
    return target if isinstance(target, tuple) else (target,)


def key_text(target):
    """A group target as the legend and the file names write it: '888', or '888+890+891' for several together."""
    members = target_members(target)
    return str(members[0]) if len(members) == 1 else (" + " if any(isinstance(m, str) for m in members) else "+").join(str(m) for m in members)


def typed_text(target):
    """A group target as it is typed: '888', or '(888, 890, 891)'."""
    return "(" + ", ".join(str(m) for m in target) + ")" if isinstance(target, tuple) else str(target)


def target_row(targets, key):
    """The index of the target of `targets` that has `key` (one group's number or name) in it, or None."""
    for j, t in enumerate(targets):
        if key in target_members(t):
            return j
    return None


def group_id_value(target):
    """What a group target is called in an exported table's group_id column: its number, or '888+890+891' for several together."""
    return key_text(target) if isinstance(target, tuple) else target


def parse_group_numbers(text):
    """The group numbers in `text` ('12', or '12, 15 31': commas and/or spaces between). Returns (the numbers in order, without repeats; the
    pieces that are not whole numbers)."""
    numbers, bad = [], []
    for piece in text.replace(',', ' ').replace(';', ' ').split():
        if piece.isdigit():
            if int(piece) not in numbers:
                numbers.append(int(piece))
        else:
            bad.append(piece)
    return numbers, bad


def render_groups_highlight_array(section_series, section_label, spatial, level, numbers, cached_layout, img_w, img_h, dpi=150):
    """Like render_group_highlight_array, for several groups: each is drawn in its own color (GROUP_HIGHLIGHT_COLORS, in the order of
    `numbers`; they repeat past eight), every other cell dim grey. Returns (RGBA uint8 array, [(number, cells in this section, the group's
    label or '', its color)])."""
    if spatial is None or 'x' not in spatial.columns or 'y' not in spatial.columns:
        raise ValueError("spatial x/y coordinates not available")
    if level not in spatial.columns:
        raise ValueError(f"'{level}' labels not available in the cell metadata")
    section_spatial = spatial[(section_series == section_label).to_numpy()]
    xs = pd.to_numeric(section_spatial['x'], errors='coerce').to_numpy()
    ys = pd.to_numeric(section_spatial['y'], errors='coerce').to_numpy()
    ids = extract_leading_numeric_id(section_spatial[level]).to_numpy()
    names = section_spatial[level].astype(str).to_numpy()
    valid = ~(np.isnan(xs) | np.isnan(ys))
    xs, ys, ids, names = xs[valid], ys[valid], ids[valid], names[valid]
    if len(xs) == 0:
        raise ValueError(f"no spatial coordinates for section {section_label}")
    masks = [ids == float(n) for n in numbers]
    any_group = np.zeros(len(xs), dtype=bool)
    for m in masks:
        any_group |= m

    fig = Figure(figsize=(img_w / dpi, img_h / dpi), dpi=dpi)
    FigureCanvasAgg(fig)
    fig.patch.set_facecolor('black')
    px_x0, px_x1, px_y0, px_y1 = cached_layout['pixel_bbox']
    ax = fig.add_axes([px_x0 / img_w, px_y0 / img_h, (px_x1 - px_x0) / img_w, (px_y1 - px_y0) / img_h])
    ax.set_facecolor('black')
    ax.scatter(xs[~any_group], ys[~any_group], c=[[0.28, 0.28, 0.28]], s=3, linewidths=0)
    found = []
    for k, (n, m) in enumerate(zip(numbers, masks)):
        color = GROUP_HIGHLIGHT_COLORS[k % len(GROUP_HIGHLIGHT_COLORS)]
        if m.any():
            ax.scatter(xs[m], ys[m], c=[list(color)], s=10, linewidths=0)
        found.append((n, int(m.sum()), str(names[m][0]).strip() if m.any() else '', color))
    ax.set_xlim(cached_layout['data_xlim'])
    ax.set_ylim(cached_layout['data_ylim'])
    ax.set_xticks([])
    ax.set_yticks([])
    for spine in ax.spines.values():
        spine.set_visible(False)
    fig.canvas.draw()
    return np.asarray(fig.canvas.buffer_rgba()).copy(), found


def load_rois_csv(path):
    """Load a previously saved roi_coords.csv file. Returns (rois,
    whole_sections): rois is a list of ROI dicts ({'section','x_min',
    'x_max','y_min','y_max'}); whole_sections is a list of section labels
    for rows whose bounds were blank, meaning the entire section (not a
    sub-region) was selected — see the comment above the CSV-writing code
    in the main script. Raises ValueError if the file doesn't look like an
    ROI CSV."""
    df = pd.read_csv(path)
    required = {'section', 'x_min', 'x_max', 'y_min', 'y_max'}
    missing = required - set(df.columns)
    if missing:
        raise ValueError(f"missing expected column(s) {sorted(missing)}")
    df = df.copy()
    df['section'] = df['section'].astype(str)
    bounds_cols = ['x_min', 'x_max', 'y_min', 'y_max']
    is_whole_section = df[bounds_cols].isna().all(axis=1)
    rois = df.loc[~is_whole_section, ['section'] + bounds_cols].to_dict('records')
    whole_sections = df.loc[is_whole_section, 'section'].tolist()
    return rois, whole_sections


def generate_section_grid_image(adata, abc_cache, section_series):
    """Render the per-section spatial thumbnail grid (neuron-only) to a PNG,
    plus a JSON file mapping each section label to its pixel bounding box in
    that PNG. This is the expensive, one-time step; prompt_section_selection_gui()
    loads the cached result instead of re-rendering on every run."""
    spatial = load_section_spatial_coords(adata, abc_cache)
    if spatial is None:
        raise RuntimeError("spatial x/y coordinates not available")

    counts = section_series.value_counts()
    unique_sections = sorted_sections_descending(counts.index.tolist())
    n = len(unique_sections)
    if n == 0:
        raise RuntimeError("no sections found")

    ncols = min(10, max(1, math.ceil(math.sqrt(n))))
    nrows = math.ceil(n / ncols)

    fig = Figure(figsize=(ncols * 2.3, nrows * 1.5 + 0.5))     # (off-screen, not pyplot's: no window, no backend)
    FigureCanvasAgg(fig)
    axes = fig.subplots(nrows, ncols, squeeze=False)
    axes_flat = axes.ravel()

    section_values = section_series.to_numpy()
    xs_all = pd.to_numeric(spatial['x'], errors='coerce').to_numpy()
    ys_all = pd.to_numeric(spatial['y'], errors='coerce').to_numpy()

    # All cells are kept and plotted (not just neurons) — non-neurons are
    # drawn in gray underneath, with neurons colored by class on top, so the
    # tissue outline stays visible without competing for attention.
    class_ids_all = None
    if 'class' in spatial.columns:
        class_ids_all = extract_leading_numeric_id(spatial['class']).to_numpy()
    else:
        print("Warning: 'class' column not available; cannot distinguish neurons from non-neurons.")
    point_colors_all, neuron_mask_all = build_neuron_class_colors(class_ids_all)

    # A shared axis span (data units) — separate for x and y — and a
    # per-section centroid, so every thumbnail is drawn at the same
    # physical scale instead of each autoscaling to fill its panel with
    # just its own data — otherwise an anatomically small section (e.g. the
    # olfactory bulb) gets zoomed to look just as large as a full coronal
    # section. Same approach as save_group_spatial_maps's fix for the same
    # underlying issue. Width and height are sized independently (rather
    # than one isotropic span reused for both) because sections are
    # typically wider than tall — a single shared span would end up sized
    # to the width (the larger of the two for most sections), leaving a lot
    # of unnecessary blank margin above and below every panel even though
    # its horizontal fit was already tight. Each is sized to the
    # SPAN_PERCENTILE-th percentile of section extents (not the strict max)
    # plus 5% padding: using the single largest section would leave most
    # panels surrounded by a lot of blank margin. A percentile trades that
    # off deliberately: the few sections above it get their edges clipped
    # in this thumbnail grid only (the full data is still used everywhere
    # else — filtering, ROI picking, actual processing), in exchange for
    # noticeably less wasted space in the common case.
    SPAN_PERCENTILE = 100  # temporarily testing without percentile clipping — was 90
    section_centroids = {}
    half_widths, half_heights = [], []
    for section in unique_sections:
        sec_mask = section_values == section
        xs_sec, ys_sec = xs_all[sec_mask], ys_all[sec_mask]
        valid_sec = ~(np.isnan(xs_sec) | np.isnan(ys_sec))
        xs_sec, ys_sec = xs_sec[valid_sec], ys_sec[valid_sec]
        if len(xs_sec) == 0:
            continue
        x_min, x_max = xs_sec.min(), xs_sec.max()
        y_min, y_max = ys_sec.min(), ys_sec.max()
        section_centroids[section] = ((x_min + x_max) / 2, (y_min + y_max) / 2)
        half_widths.append((x_max - x_min) / 2)
        half_heights.append((y_max - y_min) / 2)
    shared_half_width = np.percentile(half_widths, SPAN_PERCENTILE) * 1.05 if half_widths else 1.0
    shared_half_height = np.percentile(half_heights, SPAN_PERCENTILE) * 1.05 if half_heights else 1.0

    for i, section in enumerate(unique_sections):
        ax = axes_flat[i]
        mask = section_values == section
        xs, ys = xs_all[mask], ys_all[mask]
        valid = ~(np.isnan(xs) | np.isnan(ys))
        xs, ys = xs[valid], ys[valid]

        if neuron_mask_all is not None:
            is_neuron = neuron_mask_all[mask][valid]
            colors = point_colors_all[mask][valid]
            scatter_gray_then_colored(ax, xs, ys, is_neuron, colors, gray_size=0.1, colored_size=0.3)
        else:
            ax.scatter(xs, ys, s=0.4, c='steelblue', linewidths=0)
        cx, cy = section_centroids.get(section, (0.0, 0.0))
        ax.set_xlim(cx - shared_half_width, cx + shared_half_width)
        ax.set_ylim(cy - shared_half_height, cy + shared_half_height)
        ax.set_aspect('equal')
        ax.invert_yaxis()  # match tissue orientation (image top/bottom vs. y-coordinate)
        ax.set_xticks([])
        ax.set_yticks([])
        ax.set_title(sanitize_section_token(section), fontsize=12, pad=1)
        for spine in ax.spines.values():
            spine.set_edgecolor('lightgray')
            spine.set_linewidth(1)

    for j in range(n, len(axes_flat)):
        axes_flat[j].axis('off')

    fig.subplots_adjust(top=0.98, bottom=0.02, hspace=0.05, wspace=0.05)
    fig.savefig(grid_cache_png(), dpi=GRID_CACHE_DPI)

    # Read the actual saved image back to get its exact pixel dimensions, so
    # the bounding boxes we store line up exactly with what gets displayed.
    img = imread(grid_cache_png())
    img_h, img_w = img.shape[0], img.shape[1]

    # Store both the pixel bounding box (for click-hit-testing and drawing
    # the whole-section selection highlight) and the data x/y limits each
    # thumbnail's axes actually ended up autoscaled to (for mapping an ROI's
    # data-space bounds into this section's little box in the grid image —
    # see map_data_to_pixel()).
    layout = {}
    for i, section in enumerate(unique_sections):
        ax = axes_flat[i]
        frac = ax.get_position()  # figure-fraction Bbox, y-up
        layout[str(section)] = {
            'pixel_bbox': [frac.x0 * img_w, frac.x1 * img_w, frac.y0 * img_h, frac.y1 * img_h],
            'data_xlim': list(ax.get_xlim()),
            'data_ylim': list(ax.get_ylim()),
        }
    with open(grid_cache_layout(), 'w') as f:
        json.dump(layout, f)

    print(f"Cached section grid image to {grid_cache_png()} ({img_w}x{img_h}px, {n} sections).")
    return img, layout


_expr_column_cache = {}


LOG2_E = float(np.log2(np.e))


def log2p1(values):
    """log2(1 + values): the 'Log' scale of the MERFISH (standard) genes, in the base the imputed genes are stored in."""
    return np.log1p(values) * LOG2_E


class _CsrColumnReader:
    """One gene's column of a CSR matrix in an .h5ad file (the atlas's raw counts: 4 million cells, the values of a cell together), read
    straight from the file through a memory map instead of through anndata, which reads the whole matrix (7.4 GB) into memory for a column.
    Every gene number of the file (its `indices`, 2.5 GB) is looked through for this gene's, then only its values are read: one by one
    where they are sparse, straight through where there is more than one per disk page. Only for the plain case: CSR, stored without
    compression or filters, in this machine's byte order; `reader_for` gives None otherwise (then anndata reads it, as before)."""

    _readers = {}           # (file, group) -> reader, or None (can't be read this way)

    @classmethod
    def reader_for(cls, path, group):
        key = (str(path), group)
        if key not in cls._readers:
            try:
                cls._readers[key] = cls(path, group)
            except Exception as e:
                if str(e) != "not a CSR matrix":        # (e.g. the imputed genes: a plain table, which anndata reads quickly)
                    print(f"Reading genes through anndata (not straight from {Path(path).name}: {e}).", flush=True)
                cls._readers[key] = None
        return cls._readers[key]

    def __init__(self, path, group):
        import h5py
        import os
        with h5py.File(path, "r") as f:
            g = f[group]
            if not isinstance(g, h5py.Group) or g.attrs.get("encoding-type") != "csr_matrix":
                raise ValueError("not a CSR matrix")
            self.n_rows = int(g.attrs["shape"][0])
            self.indptr = g["indptr"][:].astype(np.int64)
            self.indices = self._layout(g["indices"])
            self.data = self._layout(g["data"])
        self.nnz = int(self.indptr[-1])
        if len(self.indptr) != self.n_rows + 1:
            raise ValueError("indptr does not fit the shape")
        size = os.path.getsize(path)
        self.maps = {dt.str: np.memmap(path, dtype=dt, mode="r", shape=(size // dt.itemsize,))
                     for dt in (self.indices[0], self.data[0])}

    @staticmethod
    def _layout(ds):
        """(dtype, [(first element, element offset in the file, how many)]): the dataset's pieces that lie back to back in the file."""
        dt = ds.dtype
        if ds.id.get_create_plist().get_nfilters() or dt.byteorder not in "=|" + ("<" if np.little_endian else ">") or dt.kind not in "iuf":
            raise ValueError("compressed, filtered or not a plain number type")
        n = ds.shape[0]
        if ds.chunks is None:
            offset = ds.id.get_offset()
            if offset is None:
                raise ValueError("no storage")
            starts, addrs = np.array([0]), np.array([offset])
            size = n
        else:
            starts, addrs = [], []
            def visit(c):                   # (returns None: anything else stops chunk_iter)
                starts.append(c.chunk_offset[0])
                addrs.append(c.byte_offset)
            ds.id.chunk_iter(visit)
            starts, addrs = np.array(starts, np.int64), np.array(addrs, np.int64)
            order = np.argsort(starts)
            starts, addrs = starts[order], addrs[order]
            size = ds.chunks[0]
            if len(starts) * size < n or (len(starts) and (starts[0] != 0 or np.any(np.diff(starts) != size))):
                raise ValueError("chunks not all stored")
        if np.any(addrs % dt.itemsize):
            raise ValueError("pieces not aligned in the file")
        breaks = np.flatnonzero(np.diff(addrs) != size * dt.itemsize) + 1
        runs = []
        for run in np.split(np.arange(len(starts)), breaks):
            first = int(starts[run[0]])
            runs.append((first, int(addrs[run[0]] // dt.itemsize), min(int(starts[run[-1]]) + size, n) - first))
        return dt, runs

    def read(self, which, a, b):
        """Elements a..b-1 of `which` (self.indices or self.data), as an array."""
        dt, runs = which
        m = self.maps[dt.str]
        out = np.empty(b - a, dt)
        for first, at, count in runs:
            lo, hi = max(a, first), min(b, first + count)
            if lo < hi:
                out[lo - a:hi - a] = m[at + lo - first:at + hi - first]
        return out

    def column(self, col):
        dt_i, runs_i = self.indices
        m = self.maps[dt_i.str]
        found = [first + np.flatnonzero(m[at:at + count] == col) for first, at, count in runs_i]
        pos = np.concatenate(found) if found else np.zeros(0, np.int64)
        dt_d, runs_d = self.data
        m = self.maps[dt_d.str]
        vals = np.empty(len(pos), dtype=float)
        for first, at, count in runs_d:
            lo, hi = np.searchsorted(pos, [first, first + count])
            if hi == lo:
                continue
            where = pos[lo:hi] - first
            if (hi - lo) * (4096 // dt_d.itemsize) > count:       # dense: more than one value per 4 KB page: read straight through
                vals[lo:hi] = np.array(m[at:at + count])[where]
            else:
                vals[lo:hi] = m[at + where]
        out = np.zeros(self.n_rows)
        out[np.searchsorted(self.indptr, pos, side="right") - 1] = vals
        return out


class _H5CsrReader:
    """The same matrix as _CsrColumnReader reads, by blocks of cells through h5py: for a file that is stored compressed (the sequencing datasets). It has
    no `column`: looking for one gene would mean unpacking all of the file."""

    def __init__(self, path, group):
        import h5py
        self.file = h5py.File(path, "r")
        g = self.file[group]
        if not isinstance(g, h5py.Group) or g.attrs.get("encoding-type") != "csr_matrix":
            raise ValueError("not a CSR matrix")
        self.n_rows = int(g.attrs["shape"][0])
        self.indptr = g["indptr"][:].astype(np.int64)
        self.indices, self.data = g["indices"], g["data"]
        self.nnz = int(self.indptr[-1])
        if len(self.indptr) != self.n_rows + 1:
            raise ValueError("indptr does not fit the shape")

    def read(self, which, a, b):
        return which[a:b]


def csr_source(path, group="X"):
    """A reader (n_rows, indptr, nnz, read(indices or data, a, b)) of the CSR matrix `group` of an .h5ad file, compressed or not."""
    try:
        return _CsrColumnReader(path, group)
    except ValueError as e:
        if str(e) == "not a CSR matrix":
            raise
        return _H5CsrReader(path, group)


# ---- The by-gene copy of the raw counts. The raw counts file keeps each cell's values together, so one gene's values for all the cells means
# looking through every gene number in the file (2.5 GB: _CsrColumnReader), which is slow when the file is not in the computer's file cache (the
# first gene shown in a while, on a hard drive tens of seconds). The copy keeps each gene's values together instead (a column-ordered matrix,
# ~5 GB: the cells' numbers as int32, the counts as float32), so a gene is one read of a few MB. It is built once, in the background, beside
# the raw file (name.by_gene/<group>/: colptr.npy, rows.npy, vals.npy, info.json), by the browser at start-up when it is missing
# (start_by_gene_build in ABC_atlas_browser.py): right after the first download, and on an existing installation the first time it starts with
# this. Until it is there, genes are read from the raw file as before. info.json is written last, and the folder is built under another name
# and renamed when complete, so a copy cut short (the program closed) is never used: it is built again at the next start.

BY_GENE_VERSION = 1


def by_gene_folder(path, group="X"):
    """Where the by-gene copy of `group` of the .h5ad file `path` is (or would be)."""
    path = Path(path)
    return path.with_name(path.stem + ".by_gene") / group.replace("/", "_")


def by_gene_info(path, group="X"):
    """The by-gene copy's info.json if the copy is there, complete and made from this file as it is now; else None."""
    folder = by_gene_folder(path, group)
    try:
        with open(folder / "info.json", encoding="utf-8") as f:
            info = json.load(f)
        if info.get("version") != BY_GENE_VERSION or info.get("source_size") != os.path.getsize(path):
            return None
        return info
    except (OSError, ValueError):
        return None


class _ByGeneReader:
    """One gene's column from the by-gene copy (see BY_GENE_VERSION): the gene's own stretch of rows.npy and vals.npy."""

    _readers = {}           # (file, group) -> reader (only ones that opened: a copy still being built is looked for again next time)

    @classmethod
    def reader_for(cls, path, group):
        key = (str(path), group)
        r = cls._readers.get(key)
        if r is None:
            info = by_gene_info(path, group)
            if info is None:
                return None
            try:
                r = cls._readers[key] = cls(by_gene_folder(path, group), info)
            except Exception as e:
                print(f"Could not open the by-gene copy of {Path(path).name} ({e}); reading genes from the file itself.", flush=True)
                return None
        return r

    def __init__(self, folder, info):
        self.n_rows, self.n_cols = int(info["shape"][0]), int(info["shape"][1])
        self.colptr = np.load(folder / "colptr.npy")
        self.rows = np.load(folder / "rows.npy", mmap_mode="r")
        self.vals = np.load(folder / "vals.npy", mmap_mode="r")
        if len(self.colptr) != self.n_cols + 1 or int(self.colptr[-1]) != len(self.rows) or len(self.rows) != len(self.vals):
            raise ValueError("its pieces do not fit together")

    def column(self, col):
        a, b = int(self.colptr[col]), int(self.colptr[col + 1])
        out = np.zeros(self.n_rows)
        out[np.asarray(self.rows[a:b])] = self.vals[a:b]
        return out


def by_gene_size_needed(path, group="X"):
    """Bytes the by-gene copy takes (8 per stored value), from the file's own description; None if it is not a CSR matrix that can be read."""
    try:
        r = csr_source(path, group)
    except Exception:
        return None
    return r.nnz * 8 + 1_000_000


def build_by_gene_copy(path, group="X", progress=None, chunk=16_000_000):
    """Builds the by-gene copy of `group` of the .h5ad file `path` (see BY_GENE_VERSION). `progress(fraction)` is called as it goes.
    Two passes through the file: how many values each gene has (so where each gene's stretch starts), then the values, a block of cells at
    a time, each block's values sorted by gene (stably: the cells stay in order) and written to their genes' stretches. Returns the folder.
    Raises if the file can't be read this way (csr_source). The caller makes sure only one copy of the app builds it at a time."""
    import shutil
    path = Path(path)
    src = csr_source(path, group)
    n_rows, nnz = src.n_rows, src.nnz
    with __import__("h5py").File(path, "r") as f:
        n_cols = int(f[group].attrs["shape"][1])
    final = by_gene_folder(path, group)
    work = final.with_name(final.name + ".building")
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    indptr = src.indptr
    # blocks of whole cells, about `chunk` values each
    edges = [0]
    while edges[-1] < n_rows:
        edges.append(int(min(n_rows, max(edges[-1] + 1, np.searchsorted(indptr, indptr[edges[-1]] + chunk, side="right") - 1))))
    steps = 2 * (len(edges) - 1)
    done = 0

    counts = np.zeros(n_cols, np.int64)
    for r0, r1 in zip(edges[:-1], edges[1:]):
        cols = src.read(src.indices, int(indptr[r0]), int(indptr[r1]))
        counts += np.bincount(cols, minlength=n_cols)[:n_cols]
        done += 1
        if progress:
            progress(done / steps)
    colptr = np.zeros(n_cols + 1, np.int64)
    np.cumsum(counts, out=colptr[1:])
    if colptr[-1] != nnz:
        raise ValueError("the gene numbers do not add up")
    np.save(work / "colptr.npy", colptr)

    rows_out = np.lib.format.open_memmap(work / "rows.npy", mode="w+", dtype=np.int32, shape=(nnz,))
    vals_out = np.lib.format.open_memmap(work / "vals.npy", mode="w+", dtype=np.float32, shape=(nnz,))
    filled = colptr[:-1].copy()                         # (where each gene's next value goes)
    for r0, r1 in zip(edges[:-1], edges[1:]):
        a, b = int(indptr[r0]), int(indptr[r1])
        cols = src.read(src.indices, a, b)
        vals = src.read(src.data, a, b)
        rows = np.repeat(np.arange(r0, r1, dtype=np.int32), np.diff(indptr[r0:r1 + 1]))
        order = np.argsort(cols.astype(np.int16) if n_cols < 32_768 else cols, kind="stable")          # (16-bit numbers sort several times faster)
        cols, rows, vals = cols[order], rows[order], vals[order]
        per = np.bincount(cols, minlength=n_cols)[:n_cols]
        at = 0
        for g in np.flatnonzero(per):
            n = int(per[g])
            s = int(filled[g])
            rows_out[s:s + n] = rows[at:at + n]
            vals_out[s:s + n] = vals[at:at + n]
            filled[g] += n
            at += n
        done += 1
        if progress:
            progress(done / steps)
    rows_out.flush()
    vals_out.flush()
    del rows_out, vals_out
    with open(work / "info.json", "w", encoding="utf-8") as f:
        json.dump({"version": BY_GENE_VERSION, "source": path.name, "source_size": os.path.getsize(path), "group": group,
                   "shape": [n_rows, n_cols], "nnz": nnz}, f)
    shutil.rmtree(final, ignore_errors=True)
    os.replace(work, final)
    return final


# ---- Cell volumes (Allen 638850 only). Allen's cell table has none, but its log2 file of the panel genes is log2(1 + count x 1000 / volume um3)
# (Yao et al. 2023: "normalized by cell volume and log2 transformed"; the constant 1000 found from the data: the factors of the 4.3 million cells span
# exactly the paper's 100 to 3,000 um3 filter), so each cell's volume is 1000 x count / (2 ** log2 - 1), from any gene it has counts of. Both files
# must be on this computer: the browser downloads the raw counts only, and the log2 file (another 7 GB) is never downloaded just for this.
VOLUME_SCALE_UM3 = 1000.0


def cell_volume_files(abc_cache):
    """(raw counts file, log2 file) of the brain in use if it is one whose log2 file is volume-normalized and both are on this computer, else None."""
    ds = dataset()
    if ds.directory != 'MERFISH-C57BL6J-638850' or abc_cache is None:
        return None
    try:
        raw = Path(abc_cache.get_data_path(directory=ds.directory, file_name=ds.raw_file))     # (already here: the browser cannot run without it)
    except Exception:
        return None
    log2 = raw.with_name(raw.name.replace('-raw.h5ad', '-log2.h5ad'))
    return (raw, log2) if raw.is_file() and log2.is_file() and log2 != raw else None


def cell_volumes(abc_cache):
    """(cell labels as a pd.Index, volume in um3 for each as float32 (NaN for a cell with no counts)), or None (see cell_volume_files). Worked out
    from the two files the first time (some 15 seconds for 4.3 million cells) and kept in CACHE_DIR after that."""
    files = cell_volume_files(abc_cache)
    if files is None:
        return None
    raw, log2 = files
    st = log2.stat()
    signature = f"{raw.stat().st_size}|{st.st_size}|{int(st.st_mtime)}"
    saved = CACHE_DIR / f"cell_volumes_{dataset().cache_name}.npz"
    if saved.exists():
        try:
            with np.load(saved, allow_pickle=False) as z:
                if str(z["signature"]) == signature:
                    return pd.Index(z["labels"]), z["volume"]
        except Exception:
            pass                                    # (unreadable, or for other files: made again)
    import h5py
    with h5py.File(raw, "r") as fr, h5py.File(log2, "r") as fl:
        indptr = fr["X/indptr"][:]
        if not np.array_equal(indptr, fl["X/indptr"][:]):
            return None                             # (not the same cells and genes in the same order: not to be compared)
        labels = fr["obs"][fr["obs"].attrs["_index"]][:].astype(str)
        n = len(indptr) - 1
        first, has = indptr[:-1], np.diff(indptr) > 0
        volume = np.full(n, np.nan, dtype=np.float32)
        step = 20_000_000
        for a in range(0, int(indptr[-1]), step):    # (each cell's first entry: its factor is the same for every gene)
            b = min(a + step, int(indptr[-1]))
            rows = np.flatnonzero(has & (first >= a) & (first < b))
            if not len(rows):
                continue
            counts = fr["X/data"][a:b].astype(np.float64)[first[rows] - a]
            normed = np.exp2(fl["X/data"][a:b].astype(np.float64)[first[rows] - a]) - 1.0
            volume[rows] = (VOLUME_SCALE_UM3 * counts / normed).astype(np.float32)
    try:
        np.savez(saved, labels=labels, volume=volume, signature=np.array(signature))
    except Exception:
        pass
    return pd.Index(labels), volume


def raw_counts_file(abc_cache):
    """The raw counts file of the brain in use, if it is on this computer (it is: the browser cannot run without it), else None."""
    ds = dataset()
    if abc_cache is None:
        return None
    try:
        raw = Path(abc_cache.get_data_path(directory=ds.directory, file_name=ds.raw_file))
    except Exception:
        return None
    return raw if raw.is_file() else None


def cell_totals(abc_cache, progress=None):
    """(cell labels as a pd.Index, transcripts per cell (the sum of its raw counts over the panel's genes) as float32, genes detected per cell (genes
    with a count above 0) as int32), for every cell of the brain in use's raw counts file, or None. Worked out from the file the first time (a pass over
    it: tens of seconds) and kept in CACHE_DIR after that. `progress(fraction)` is called as it goes."""
    raw = raw_counts_file(abc_cache)
    if raw is None:
        return None
    st = raw.stat()
    signature = f"{st.st_size}|{int(st.st_mtime)}"
    saved = CACHE_DIR / f"cell_totals_{dataset().cache_name}.npz"
    if saved.exists():
        try:
            with np.load(saved, allow_pickle=False) as z:
                if str(z["signature"]) == signature:
                    return pd.Index(z["labels"]), z["transcripts"], z["genes"]
        except Exception:
            pass
    import h5py
    with h5py.File(raw, "r") as f:
        labels = f["obs"][f["obs"].attrs["_index"]][:].astype(str)
        X = f["X"]
        if isinstance(X, h5py.Dataset):            # (a plain table, as in the Zhuang brains)
            n = X.shape[0]
            transcripts, genes = np.zeros(n, np.float32), np.zeros(n, np.int32)
            step = 50_000
            for a in range(0, n, step):
                block = X[a:a + step].astype(np.float64)
                transcripts[a:a + step] = block.sum(axis=1)
                genes[a:a + step] = (block > 0).sum(axis=1)
                if progress is not None:
                    progress(min(a + step, n) / n)
        else:
            indptr = X["indptr"][:].astype(np.int64)
            n, total = len(indptr) - 1, int(indptr[-1])
            transcripts = np.zeros(n, np.float64)
            genes = np.zeros(n, np.int64)
            row_of = None
            step = 20_000_000
            for a in range(0, total, step):
                b = min(a + step, total)
                data = X["data"][a:b].astype(np.float64)
                # each entry's cell: the rows whose entries fall in a..b
                r0 = int(np.searchsorted(indptr, a, side="right") - 1)
                r1 = int(np.searchsorted(indptr, b, side="left"))
                row_of = np.repeat(np.arange(r0, r1), np.diff(np.clip(indptr[r0:r1 + 1], a, b)))
                transcripts += np.bincount(row_of, weights=data, minlength=n)
                genes += np.bincount(row_of, weights=(data > 0), minlength=n).astype(np.int64)
                if progress is not None:
                    progress(b / max(total, 1))
            transcripts, genes = transcripts.astype(np.float32), genes.astype(np.int32)
    try:
        np.savez(saved, labels=labels, transcripts=transcripts, genes=genes, signature=np.array(signature))
    except Exception:
        pass
    return pd.Index(labels), transcripts, genes


def open_raw_counts(path):
    """The raw counts of the brain in use, opened in backed mode. In a file that also holds cells that are not in the brain's metadata table (they failed
    its quality checks: a third of a Zhuang brain) those have no cell type and no position, and get no section here, so that nothing picks them."""
    adata = anndata.read_h5ad(path, backed='r')
    adata.uns['atlas_dataset'] = dataset().directory
    return adata


def drop_unplaced_cells(adata, abc_cache):
    """The second half of open_raw_counts (it reads the metadata table): takes the section off the cells that are not in that table."""
    if dataset().directory == DEFAULT_DATASET or SECTION_COL not in adata.obs.columns:
        return
    known = load_annotations_aligned(adata.obs.index, abc_cache)[SECTION_COL].notna().to_numpy()
    obs = adata.obs.copy()
    obs[SECTION_COL] = obs[SECTION_COL].where(known)
    adata.obs = obs


def dense_counts(adata):
    """Whether `adata` is a brain's raw counts file (open_raw_counts) that stores them as a plain table, not as a sparse matrix."""
    return bool(getattr(adata, 'isbacked', False) and not adata.is_view and 'atlas_dataset' in adata.uns
                and not hasattr(adata.X, 'format') and hasattr(adata.X, 'chunks'))


def read_dense_rows(adata, rows, block=32_768):
    """Rows `rows` (indices, ascending) of a dense_counts file, as a scipy CSR matrix. Read in whole blocks of rows: the table is compressed in tiles of
    thousands of cells, so picking scattered rows out of it one by one would unpack each tile over and over."""
    import scipy.sparse as sp
    rows = np.asarray(rows, dtype=np.int64)
    x, n = adata.X, adata.n_obs
    step = max(x.chunks[0] * max(block // x.chunks[0], 1), 1) if x.chunks else block
    parts = []
    for b in np.unique(rows // step):
        lo, hi = np.searchsorted(rows, [b * step, (b + 1) * step])
        mine = rows[lo:hi] - b * step
        first, last = int(mine[0]), int(mine[-1]) + 1
        parts.append(sp.csr_matrix(x[b * step + first:min(b * step + last, n)][mine - first]))
    return sp.vstack(parts, format='csr') if parts else sp.csr_matrix((0, adata.n_vars), dtype=np.float32)


def _get_full_gene_column(expr_adata, gene_col, layer=None):
    """The full expression column for var-index `gene_col`, across every
    cell in `expr_adata`, read once and cached in memory (keyed by the
    AnnData object's identity + gene index + layer — safe for the process
    lifetime, since callers always pass a persistent, already-loaded
    AnnData like imputed_state['adata'] or adata_backed, never a fresh one
    per call). `layer=None` reads .X (imputed values); `layer='counts'`
    reads that layer instead (raw counts, for adata_backed).

    Exists because backed-mode random-row access — `expr_adata[positions,
    gene_col].X` for an arbitrary, scattered `positions` array (as needed
    to line cells up with a particular section's cells by ID) — is
    drastically slower than one bulk read: each scattered row triggers its
    own separate HDF5 round trip, however small. A single `[:, gene_col]`
    slice reads every row in one sequential-ish pass instead, and once
    that's cached here, every section's (and every later section's) lookup
    for the same gene becomes plain in-memory numpy indexing — instant."""
    key = (id(expr_adata), gene_col, layer)
    cached = _expr_column_cache.get(key)
    if cached is not None:
        return cached
    reader = None
    if getattr(expr_adata, "isbacked", False) and not expr_adata.is_view and expr_adata.filename is not None:
        group = "X" if layer is None else f"layers/{layer}"
        reader = _ByGeneReader.reader_for(expr_adata.filename, group)           # (the by-gene copy, once built: a few MB per gene)
        if reader is not None and (reader.n_rows != expr_adata.n_obs or reader.n_cols != expr_adata.n_vars):
            reader = None
        if reader is None:
            reader = _CsrColumnReader.reader_for(expr_adata.filename, group)
        if reader is not None and reader.n_rows != expr_adata.n_obs:
            reader = None
    if reader is not None:                  # (the raw counts: from the by-gene copy, or straight from the file, see _CsrColumnReader)
        col = reader.column(int(gene_col))
        _expr_column_cache[key] = col
        return col
    sliced = expr_adata[:, gene_col]
    col = sliced.X if layer is None else sliced.layers[layer]
    if hasattr(col, 'toarray'):
        col = col.toarray()
    col = np.asarray(col).ravel().astype(float)
    _expr_column_cache[key] = col
    return col


def find_gene_index(adata, query):
    """Case-insensitive lookup of `query` in adata.var['gene_symbol']. Returns the
    index of the matching var or None if there's no match."""
    query = (query or '').strip()
    if not query:
        return None

    gene_name_list = adata.var['gene_symbol'].tolist()
    query = query.casefold()
    return next((i for i, item in enumerate(gene_name_list) if item.casefold() == query), None)


def parse_gene_names(text):
    """The non-empty, stripped, comma-separated names in `text`, in order."""
    return [g.strip() for g in (text or '').split(',') if g.strip()]


def resolve_gene_names(gene_source, names):
    """Look up each of `names` (case-insensitively) in gene_source.var.
    Returns (cols, canonical_names, missing): cols[i] is names[i]'s var index
    or None, canonical_names[i] its spelling from var['gene_symbol'] (or the
    name as typed if not found), and missing the names that weren't found, in
    order. A None gene_source (dataset not loaded) finds nothing."""
    if gene_source is None:
        return [None] * len(names), list(names), list(names)
    cols = [find_gene_index(gene_source, name) for name in names]
    canonical = [
        str(gene_source.var['gene_symbol'].iloc[col]) if col is not None else name
        for name, col in zip(names, cols)
    ]
    missing = [name for name, col in zip(names, cols) if col is None]
    return cols, canonical, missing


def rank_gene_suggestions(symbol_list, query, limit):
    """Autocomplete matches for `query` (case-insensitive): names starting
    with it first, then names merely containing it, capped at `limit`."""
    query = (query or '').casefold()
    if not query:
        return []
    starts = [g for g in symbol_list if g.casefold().startswith(query)]
    contains = [g for g in symbol_list if query in g.casefold() and not g.casefold().startswith(query)]
    return (starts + contains)[:limit]


def gene_symbol_list(adata, imputed_state, use_imputed):
    """The gene names to autocomplete against: the imputed dataset's (much
    larger) panel when that view is active and loaded, else `adata`'s."""
    if use_imputed and imputed_state is not None and imputed_state['adata'] is not None:
        return imputed_state['adata'].var['gene_symbol'].tolist()
    return adata.var['gene_symbol'].tolist()


_gene_render_inputs = {}     # (section, gene, cell type selection, dataset) -> (xs, ys, expression, grey mask) of the last renders (see color_range)


def render_gene_expression_array(adata, section_series, section_label, get_spatial, gene_name,
                                  cached_layout, img_w, img_h, dpi=150, on_progress=None,
                                  cell_type_selection='All', color_scale='log',
                                  expr_adata=None, dataset='standard', color_range=None):
    """Render `gene_name`'s expression across `section_label`'s cells as an
    RGBA array, transparently cached to disk per section+gene+cell-type
    +color-scale (see gene_expression_cache_paths()) so re-showing one
    already rendered in an earlier session is instant. Positioned and sized
    to align pixel-for-pixel with that cached background: rather than
    letting matplotlib re-derive an axes box from figsize/aspect/data-
    limits (and hoping it reproduces the original exactly), the new axes'
    position is set directly from cached_layout['pixel_bbox'] (converted to
    figure fractions) and its data limits directly from
    cached_layout['data_xlim'/'data_ylim'] — so this image can be swapped
    in via the same imshow artist, over the same ROI overlays, with no
    separate coordinate mapping needed. Returns (rgba_array,
    resolved_gene_name, max_expression, color_vmin, color_vmax) —
    color_vmin/color_vmax are the actual range the colormap was scaled
    to (post color_scale transform, see below), for building a matching
    colorbar; max_expression is always in raw units regardless.

    `get_spatial` is a zero-arg callable returning the spatial coordinates
    dataframe (e.g. a lazy loader around load_section_spatial_coords()),
    not the dataframe itself — it's only actually called on a disk-cache
    miss, so a cache hit never pays for loading it (that load can take
    several seconds the first time, and callers may already have it cached
    from an earlier call anyway).

    `cell_type_selection`: the picker always has every cell type available
    at this stage (see prompt_section_selection_gui's own note — the
    Neurons/NonNeurons/All choice at the very start of the pipeline isn't
    applied to `adata` until well after the picker session ends), so this
    doesn't change *which* cells are plotted, only how — 'Neurons' greys
    out non-neuron cells (dimgray, ignoring their actual expression) rather
    than excluding them, so section outlines stay visible via the excluded
    type the way NON_NEURON_CLASS_IDS classification defines them;
    'NonNeurons' greys out neurons the same way; 'All' (the default)
    colors every cell by expression as before.

    `color_scale`: meaning depends on `dataset`. For 'standard' (the
    default `adata`/raw-count path), 'linear' colors cells by their raw
    expression value — not log-transformed here (log1p/normalize_total
    don't run until well after the picker session, on the filtered/
    subsampled adata — see around Step 3); 'log' colors by log2(1 +
    expression) instead, compressing the (often heavily right-skewed,
    zero-inflated) raw count range so both dim and bright cells stay
    visible — chosen over a LogNorm on the raw values specifically to
    sidestep LogNorm's requirement that every value be strictly positive,
    which raw counts (mostly zeros) aren't. For any other `dataset` (e.g.
    'imputed'), `expr_adata`'s values are already log2-transformed on disk
    — log1p'ing them again would double-transform (and can even yield NaN,
    since log1p needs x > -1 while log2 values can be negative) — so the
    toggle flips instead: 'log' shows those on-disk values as-is, 'linear'
    undoes the presumed log2(x + 1) transform (2**x - 1) back to
    approximate linear-scale expression.

    `on_progress`, if given, is called with a fraction in [0, 1] at each
    stage boundary — coarse (fixed checkpoints, not time-weighted) but
    enough for a live status readout during the slower steps (pulling the
    expression column and rasterizing the scatter).

    `expr_adata`, if given (e.g. the imputed-gene-expression dataset — see
    load_imputed_adata), is used instead of `adata` for the gene lookup and
    expression values themselves, while `adata`/`section_series`/`spatial`
    still supply which cells belong to this section and where they sit —
    `expr_adata` is a separate AnnData that isn't guaranteed to share
    `adata`'s cell order (or even its full cell set), so cells are matched
    between the two by ID (obs_names), not by position; any of this
    section's cells missing from `expr_adata` get NaN expression (plotted,
    but effectively invisible at viridis's low end) rather than raising.
    `dataset` should describe `expr_adata` (e.g. 'imputed') for the on-disk
    cache key (see gene_expression_cache_paths) — a given gene name means
    different values in a different dataset, so they can't share a cache
    entry. Omit both (the defaults) to look up and plot straight from
    `adata`, as before.

    `color_range`, if given, is (vmin, vmax) in the units of the color bar
    (after the color_scale transform): the colormap is scaled to that instead
    of to the cells' own range (the black and white levels of the section
    window's slider). Such a picture is neither read from nor written to the
    disk cache, and the cells' positions and values, kept in memory by the
    first render of this section and gene, are reused so that it is quick.

    Raises ValueError if the gene isn't found, spatial coordinates aren't
    available, or there's no data to plot."""
    def report(frac):
        if on_progress is not None:
            on_progress(frac)

    report(0.0)
    gene_source = adata if expr_adata is None else expr_adata
    gene_col = find_gene_index(gene_source, gene_name)
    if gene_col is None:
        raise ValueError(f"gene '{gene_name}' not found in this dataset")

    resolved_gene = gene_source.var['gene_symbol'].iloc[gene_col]

    cache_png, cache_json = gene_expression_cache_paths(
        section_label, resolved_gene, cell_type_selection, color_scale, dataset,
    )
    if color_range is None and cache_png.exists() and cache_json.exists():
        try:
            rgba = np.asarray(Image.open(cache_png).convert('RGBA'), dtype=np.uint8)
            with open(cache_json) as f:
                cached_json = json.load(f)
            report(1.0)
            return (rgba, resolved_gene, cached_json['max_expr'],
                    cached_json['color_vmin'], cached_json['color_vmax'])
        except Exception:
            pass  # corrupt/partial cache — fall through and regenerate

    memo_key = (section_label, resolved_gene, cell_type_selection, dataset)
    inputs = _gene_render_inputs.get(memo_key)
    if inputs is None:
        mask = (section_series == section_label).to_numpy()
        if not mask.any():
            raise ValueError(f"no cells found for section {section_label}")

        report(0.15)
        spatial = get_spatial()
        if spatial is None:
            raise ValueError("spatial coordinates not available")
        xs = pd.to_numeric(spatial['x'], errors='coerce').to_numpy()[mask]
        ys = pd.to_numeric(spatial['y'], errors='coerce').to_numpy()[mask]
        valid = ~(np.isnan(xs) | np.isnan(ys))
        xs, ys = xs[valid], ys[valid]
        if len(xs) == 0:
            raise ValueError(f"no spatial coordinates for section {section_label}")

        row_indices = np.where(mask)[0][valid]
        report(0.3)
        if expr_adata is None:
            expr = adata[row_indices, gene_col].X  # slowest step for backed data — a disk read
            if hasattr(expr, 'toarray'):
                expr = expr.toarray()
            expr = np.asarray(expr).ravel().astype(float)
        else:
            # expr_adata doesn't necessarily share adata's cell order/set (see
            # this function's own docstring) — matched here by cell ID rather
            # than by position. Cells adata has but expr_adata doesn't get NaN
            # expression rather than raising.
            cell_ids = adata.obs_names[row_indices]
            expr_positions = expr_adata.obs_names.get_indexer(cell_ids)
            found = expr_positions >= 0
            expr = np.full(len(cell_ids), np.nan, dtype=float)
            if found.any():
                # See _get_full_gene_column's own docstring: this reads (and
                # caches) the whole gene's column once, up front, instead of
                # the scattered per-cell backed reads that made this line
                # extremely slow — expr_positions[found] then just indexes an
                # in-memory numpy array.
                expr[found] = _get_full_gene_column(expr_adata, gene_col)[expr_positions[found]]
        report(0.6)

        # See this function's own docstring: the picker still has every cell
        # type at this point, so 'Neurons'/'NonNeurons' don't exclude anything
        # here — they grey out the *other* type instead, ignoring its actual
        # expression, while leaving it in place (as opposed to actually
        # excluding it, which was the original ask — but non-neurons are what
        # keep section outlines filled in where neurons alone leave gaps, so
        # dropping them here would have undone that).
        grey_mask = np.zeros(len(xs), dtype=bool)
        if cell_type_selection in ('Neurons', 'NonNeurons') and 'class' in spatial.columns:
            class_ids = extract_leading_numeric_id(spatial['class']).to_numpy()[row_indices]
            is_non_neuron = np.isin(class_ids, list(NON_NEURON_CLASS_IDS))
            grey_mask = is_non_neuron if cell_type_selection == 'Neurons' else ~is_non_neuron
        inputs = _gene_render_inputs[memo_key] = (xs, ys, expr, grey_mask)
        while len(_gene_render_inputs) > 6:                    # (a few sections' worth: each is a section's cells, not the atlas)
            _gene_render_inputs.pop(next(iter(_gene_render_inputs)))
    xs, ys, expr, grey_mask = inputs

    fig = Figure(figsize=(img_w / dpi, img_h / dpi), dpi=dpi)
    FigureCanvasAgg(fig)
    # Black rather than the usual white — viridis's low end is a dark
    # purple, which all but disappears against white, making low-expressing
    # cells look like background rather than data. Both the figure's own
    # patch and the axes' facecolor need setting: the axes box only covers
    # pixel_bbox (a couple percent smaller than the full canvas, matching
    # the cached background image's own small margin), so leaving the
    # figure white would show through as a thin white border around an
    # otherwise-black plot.
    fig.patch.set_facecolor('black')
    px_x0, px_x1, px_y0, px_y1 = cached_layout['pixel_bbox']
    ax = fig.add_axes([px_x0 / img_w, px_y0 / img_h, (px_x1 - px_x0) / img_w, (px_y1 - px_y0) / img_h])
    ax.set_facecolor('black')
    if grey_mask.any():
        # Drawn first/underneath — greyed-out cells are context, not data.
        ax.scatter(xs[grey_mask], ys[grey_mask], c=[[0.15, 0.15, 0.15]], s=6, linewidths=0)
    colored = ~grey_mask
    color_values = expr[colored]
    if dataset == 'standard':
        if color_scale == 'log':
            color_values = log2p1(color_values)
        # else 'linear': raw counts as-is.
    else:
        # expr_adata's values (e.g. the imputed dataset) are already log2-
        # transformed on disk — see this function's docstring on
        # `color_scale` for why the toggle's meaning flips here instead of
        # just log1p'ing on top of that (which would double-transform).
        if color_scale == 'linear':
            color_values = np.exp2(color_values) - 1.0
        # else 'log': on-disk log2 values as-is.
    order = np.argsort(color_values)  # plot highest-expressing cells last/on top
    color_vmin = float(np.nanmin(color_values)) if len(color_values) else 0.0
    color_vmax = float(np.nanmax(color_values)) if len(color_values) else 1.0
    if color_range is not None:
        color_vmin, color_vmax = color_range
    ax.scatter(xs[colored][order], ys[colored][order], c=color_values[order],
               s=6, cmap='viridis', vmin=color_vmin, vmax=color_vmax, linewidths=0)
    ax.set_xlim(cached_layout['data_xlim'])
    ax.set_ylim(cached_layout['data_ylim'])
    ax.set_xticks([])
    ax.set_yticks([])
    for spine in ax.spines.values():
        spine.set_visible(False)
    report(0.75)
    fig.canvas.draw()  # rasterizing the scatter — the other slow step, for large point counts
    rgba = np.asarray(fig.canvas.buffer_rgba()).copy()
    max_expr = float(np.nanmax(expr)) if len(expr) else 0.0
    report(1.0)

    if color_range is None:
        try:
            Image.fromarray(rgba, mode='RGBA').save(cache_png)
            with open(cache_json, 'w') as f:
                json.dump({'max_expr': max_expr, 'color_vmin': color_vmin, 'color_vmax': color_vmax}, f)
        except Exception as e:
            print(f"Warning: could not cache gene expression image for '{resolved_gene}': {e}")

    return rgba, resolved_gene, max_expr, color_vmin, color_vmax


_multi_gene_render_inputs = {}     # as _gene_render_inputs, for the overlays: (section, genes joined by '+', cell type selection, dataset) -> (xs, ys, [expression], grey mask)


def render_multi_gene_expression_array(adata, section_series, section_label, get_spatial, gene_names,
                                        cached_layout, img_w, img_h, dpi=150, on_progress=None,
                                        cell_type_selection='All', color_scale='log',
                                        expr_adata=None, dataset='standard', color_ranges=None, hidden=()):
    """Multi-gene (2 or 3) overlay variant of render_gene_expression_array:
    gene_names[0] drives red, [1] green, [2] (if given) blue, blended via
    multi_gene_rgb (module-level, shared with the interactive UMAP viewer's
    own multi-gene mode — same MULTI_GENE_BRIGHT_BLUE convention) from a
    black baseline toward each channel's own full saturation as that gene's
    own normalized expression rises. Otherwise mirrors render_gene_
    expression_array's structure closely — same disk-cache pattern (see
    gene_expression_cache_paths, keyed on the genes joined together), same
    section/background/cell-type-grey handling — kept as its own function
    rather than folded into that one since there's no single scalar value/
    colormap to reuse once colors come from up to three values apiece.

    Returns (rgba_array, resolved_gene_names, max_expressions, color_vmins,
    color_vmaxes) — the last three are lists, one entry per gene, in the
    same order as gene_names (already-normalized [0,1] vmin/vmax, i.e. the
    actual data range each channel was scaled from — same meaning as
    normalize_expression's own return in the interactive UMAP viewer).

    `color_ranges`, if given, is one (vmin, vmax) per gene, in the units of
    the legend (after the color_scale transform): each channel is scaled
    from that range instead of from its genes's own (the black and white
    levels of the section window's sliders). As for render_gene_expression_
    array's `color_range`, such a picture bypasses the disk cache and reuses
    the cells' positions and values kept in memory by an earlier render.

    `hidden`: the numbers (0, 1, 2) of genes whose channel is left out (the
    legend's colored squares switch a gene off and on); such a picture also
    bypasses the disk cache.

    Raises ValueError if any gene isn't found, spatial coordinates aren't
    available, or there's no data to plot."""
    custom = color_ranges is not None or bool(hidden)
    def report(frac):
        if on_progress is not None:
            on_progress(frac)

    report(0.0)
    gene_source = adata if expr_adata is None else expr_adata
    gene_cols = [find_gene_index(gene_source, name) for name in gene_names]
    missing = [name for name, col in zip(gene_names, gene_cols) if col is None]
    if missing:
        raise ValueError(f"gene(s) not found in this dataset: {', '.join(missing)}")
    resolved_genes = [str(gene_source.var['gene_symbol'].iloc[c]) for c in gene_cols]

    cache_png, cache_json = gene_expression_cache_paths(
        section_label, '+'.join(resolved_genes) + '+grey', cell_type_selection, color_scale, dataset,      # ('+grey': pictures made on the old black background are not reused)
    )
    if not custom and cache_png.exists() and cache_json.exists():
        try:
            rgba = np.asarray(Image.open(cache_png).convert('RGBA'), dtype=np.uint8)
            with open(cache_json) as f:
                cached_json = json.load(f)
            report(1.0)
            return (rgba, resolved_genes, cached_json['max_exprs'],
                    cached_json['color_vmins'], cached_json['color_vmaxes'])
        except Exception:
            pass  # corrupt/partial cache — fall through and regenerate

    memo_key = (section_label, '+'.join(resolved_genes), cell_type_selection, dataset)
    inputs = _multi_gene_render_inputs.get(memo_key)
    if inputs is None:
        mask = (section_series == section_label).to_numpy()
        if not mask.any():
            raise ValueError(f"no cells found for section {section_label}")

        report(0.15)
        spatial = get_spatial()
        if spatial is None:
            raise ValueError("spatial coordinates not available")
        xs = pd.to_numeric(spatial['x'], errors='coerce').to_numpy()[mask]
        ys = pd.to_numeric(spatial['y'], errors='coerce').to_numpy()[mask]
        valid = ~(np.isnan(xs) | np.isnan(ys))
        xs, ys = xs[valid], ys[valid]
        if len(xs) == 0:
            raise ValueError(f"no spatial coordinates for section {section_label}")

        row_indices = np.where(mask)[0][valid]
        report(0.3)

        def gene_expr(gene_col):
            # Same per-gene extraction as render_gene_expression_array's own
            # single-gene branch, just factored out so it can run once per gene.
            if expr_adata is None:
                e = adata[row_indices, gene_col].X
                if hasattr(e, 'toarray'):
                    e = e.toarray()
                return np.asarray(e).ravel().astype(float)
            cell_ids = adata.obs_names[row_indices]
            expr_positions = expr_adata.obs_names.get_indexer(cell_ids)
            found = expr_positions >= 0
            e = np.full(len(cell_ids), np.nan, dtype=float)
            if found.any():
                e[found] = _get_full_gene_column(expr_adata, gene_col)[expr_positions[found]]
            return e

        exprs = [gene_expr(c) for c in gene_cols]
        report(0.5)

        grey_mask = np.zeros(len(xs), dtype=bool)
        if cell_type_selection in ('Neurons', 'NonNeurons') and 'class' in spatial.columns:
            class_ids = extract_leading_numeric_id(spatial['class']).to_numpy()[row_indices]
            is_non_neuron = np.isin(class_ids, list(NON_NEURON_CLASS_IDS))
            grey_mask = is_non_neuron if cell_type_selection == 'Neurons' else ~is_non_neuron
        inputs = _multi_gene_render_inputs[memo_key] = (xs, ys, exprs, grey_mask)
        while len(_multi_gene_render_inputs) > 6:
            _multi_gene_render_inputs.pop(next(iter(_multi_gene_render_inputs)))
    xs, ys, exprs, grey_mask = inputs
    colored = ~grey_mask

    def transform(values):
        # Same dataset-dependent scale-toggle meaning as render_gene_
        # expression_array's own docstring explains for `color_scale`.
        if dataset == 'standard':
            return log2p1(values) if color_scale == 'log' else values
        return (np.exp2(values) - 1.0) if color_scale == 'linear' else values

    def normalize(values):
        # Same min-max-to-[0,1] convention as the interactive UMAP viewer's
        # own normalize_expression (NaN preserved — multi_gene_rgb treats
        # that as "0 expression" for that channel).
        vmin = float(np.nanmin(values)) if len(values) else 0.0
        vmax = float(np.nanmax(values)) if len(values) else 1.0
        if vmax > vmin:
            return (values - vmin) / (vmax - vmin), vmin, vmax
        return np.zeros_like(values), vmin, vmax

    def normalize_to(values, vmin, vmax):
        return (np.clip((values - vmin) / (vmax - vmin), 0.0, 1.0) if vmax > vmin else np.zeros_like(values)), vmin, vmax

    if color_ranges is None:
        normalized = [normalize(transform(e[colored])) for e in exprs]
    else:
        normalized = [normalize_to(transform(e[colored]), lo, hi) for e, (lo, hi) in zip(exprs, color_ranges)]
    norms = [np.zeros_like(n[0]) if i in hidden else n[0] for i, n in enumerate(normalized)]
    color_vmins = [n[1] for n in normalized]
    color_vmaxes = [n[2] for n in normalized]
    report(0.65)

    rgb = np.clip(np.nan_to_num(multi_gene_rgb(norms, (0.0, 0.0, 0.0)), nan=0.0), 0.0, 1.0)

    fig = Figure(figsize=(img_w / dpi, img_h / dpi), dpi=dpi)
    FigureCanvasAgg(fig)
    # Dark grey, as the interactive UMAP viewer's multi-gene plots (its MULTI_BG): a zero-expression cell is black (the baseline multi_gene_rgb
    # was given above), so on a black background it would melt into it; on this grey it shows.
    background = (26 / 255, 26 / 255, 26 / 255)
    fig.patch.set_facecolor(background)
    px_x0, px_x1, px_y0, px_y1 = cached_layout['pixel_bbox']
    ax = fig.add_axes([px_x0 / img_w, px_y0 / img_h, (px_x1 - px_x0) / img_w, (px_y1 - px_y0) / img_h])
    ax.set_facecolor(background)
    if grey_mask.any():
        ax.scatter(xs[grey_mask], ys[grey_mask], c=[[0.15, 0.15, 0.15]], s=6, linewidths=0)
    # Brightest-overall-last/on-top (sum of channels), same "don't let a dim
    # cell drawn later hide a bright one drawn earlier" reasoning as the
    # single-gene version's own `order` — there's no single value to sort
    # by here, so overall brightness stands in for it.
    order = np.argsort(rgb.sum(axis=1))
    ax.scatter(xs[colored][order], ys[colored][order], c=rgb[order], s=6, linewidths=0)
    ax.set_xlim(cached_layout['data_xlim'])
    ax.set_ylim(cached_layout['data_ylim'])
    ax.set_xticks([])
    ax.set_yticks([])
    for spine in ax.spines.values():
        spine.set_visible(False)
    report(0.85)
    fig.canvas.draw()
    rgba = np.asarray(fig.canvas.buffer_rgba()).copy()
    max_exprs = [float(np.nanmax(e)) if len(e) else 0.0 for e in exprs]
    report(1.0)

    if not custom:
        try:
            Image.fromarray(rgba, mode='RGBA').save(cache_png)
            with open(cache_json, 'w') as f:
                json.dump({'max_exprs': max_exprs, 'color_vmins': color_vmins, 'color_vmaxes': color_vmaxes}, f)
        except Exception as e:
            print(f"Warning: could not cache multi-gene expression image for {resolved_genes}: {e}")

    return rgba, resolved_genes, max_exprs, color_vmins, color_vmaxes


# A third gene's fully-saturated color, instead of pure (0, 0, 1) — plain
# blue reads noticeably darker than saturated red or green on most
# monitors (perceived luminance of blue is much lower than red/green at the
# same numeric intensity), so the "blue" channel targets this lighter,
# slightly desaturated blue instead. Also used by draw_multi_gene_legend's
# swatch/label for the 3rd gene, so the legend matches what's actually
# on screen.
MULTI_GENE_BRIGHT_BLUE = (64 / 255, 64 / 255, 1.0)


def multi_gene_rgb(norms, baseline_rgb):
    """RGB color(s) for simultaneous multi-gene expression display: each
    array in `norms` (2 or 3 already-normalized-to-[0, 1] values — a
    min-max scaling of that gene's own log-expression values, see callers)
    drives one color channel directly, in order — red, green, and (for
    three genes) blue. Each channel is a plain per-channel blend from
    `baseline_rgb`'s own component up to fully saturated:

        channel_c = baseline_c * (1 - norm) + 1 * norm

    With this window's own black baseline (MULTI_GENE_LOW_EXPRESSION_COLOR /
    MULTI_GENE_UMAP_FACECOLOR) that reduces to channel_c == norm directly —
    each gene's own normalized value *is* its channel's brightness — and
    genes mix additively: two genes both near 1 read as bright yellow,
    three as white, the standard multi-channel-fluorescence-overlay
    convention. (`baseline_rgb` need not be black in principle — a 2-gene
    call's unused blue channel, for one, still fades toward baseline_rgb's
    own blue component rather than always toward 0 — but a non-black
    baseline does mean a single highly-expressed gene not saturate to a
    *clean* red/green the way it would against black, since every other
    channel would sit at its own baseline value instead of dropping to 0.)

    The third gene (blue channel) is the one exception to "fully saturated
    == (0, 0, 1)": it instead blends toward MULTI_GENE_BRIGHT_BLUE (a
    lighter, slightly desaturated blue — see its own comment), combined via
    max() with red/green's own independent contribution so it never dims
    out whatever genes 1/2 already put into those channels — a cell bright
    in gene 1 (red) and gene 3 (blue) alone still saturates red fully; it
    just also gets a little lighter/pinker from blue's own brightening,
    rather than turning a harsh, pure magenta.

    Broadcasts over arrays of any shape. NaN in any input (a cell missing
    from that gene's own source — e.g. present in the MERFISH panel but
    not the imputed dataset, or vice versa) is treated as 0 expression for
    that gene, same as it simply not having been detected, rather than
    propagating to a NaN (and hence invisible/erroring) color."""
    channels = [np.nan_to_num(np.asarray(n, dtype=float), nan=0.0) for n in norms]
    while len(channels) < 3:  # a 2-gene call leaves blue undriven by any gene
        channels.append(np.zeros_like(channels[0]))
    stacked = np.stack(channels[:3], axis=-1)
    baseline = np.asarray(baseline_rgb, dtype=float)
    plain = baseline * (1.0 - stacked) + stacked
    blue_norm = stacked[..., 2]
    bright_blue_target = np.asarray(MULTI_GENE_BRIGHT_BLUE, dtype=float)
    brightened = baseline * (1.0 - blue_norm[..., None]) + bright_blue_target * blue_norm[..., None]
    return np.maximum(plain, brightened)


def map_data_to_pixel(section_layout, x, y):
    """Map a data-space (x, y) point for a section into pixel coordinates
    within its thumbnail box in the cached grid image, using that section's
    stored pixel bounding box and the data x/y limits its subplot was
    plotted with. Works regardless of axis direction (the y axis is
    inverted) since it's pure proportional interpolation, not dependent on
    which of each limit pair is numerically larger."""
    px_x0, px_x1, px_y0, px_y1 = section_layout['pixel_bbox']
    dx0, dx1 = section_layout['data_xlim']
    dy0, dy1 = section_layout['data_ylim']
    frac_x = 0.5 if dx1 == dx0 else (x - dx0) / (dx1 - dx0)
    frac_y = 0.5 if dy1 == dy0 else (y - dy0) / (dy1 - dy0)
    return px_x0 + frac_x * (px_x1 - px_x0), px_y0 + frac_y * (px_y1 - px_y0)


def map_pixel_to_data(section_layout, px, py):
    """Inverse of map_data_to_pixel(): given pixel coordinates within a
    section's box, recover the original data-space (x, y)."""
    px_x0, px_x1, px_y0, px_y1 = section_layout['pixel_bbox']
    dx0, dx1 = section_layout['data_xlim']
    dy0, dy1 = section_layout['data_ylim']
    frac_x = 0.5 if px_x1 == px_x0 else (px - px_x0) / (px_x1 - px_x0)
    frac_y = 0.5 if px_y1 == px_y0 else (py - px_y0) / (px_y1 - px_y0)
    return dx0 + frac_x * (dx1 - dx0), dy0 + frac_y * (dy1 - dy0)


def load_valid_section_roi_cache(section_label):
    """Return the cached layout dict for section_label if a valid,
    current-format cache exists on disk, else None (this covers both 'no
    cache yet' and 'cache exists but is an older format missing pixel_bbox,
    needs regenerating'). Used by both handle_double_click() — to decide
    whether the slow regeneration path (and its processing dialog) is about
    to run — and prompt_subregion_selection() — to decide whether to trust
    it. Checking file existence alone isn't enough: an old-format cache
    passes that check but still needs regenerating, which previously meant
    the processing dialog got skipped for a section that was, in fact,
    about to take several seconds to redraw."""
    cache_png, cache_json = section_roi_cache_paths(section_label)
    if not (cache_png.exists() and cache_json.exists()):
        return None
    try:
        with open(cache_json) as f:
            layout = json.load(f)
    except Exception:
        return None
    if 'pixel_bbox' not in layout:
        return None
    return layout


def section_coordinates_ready():
    """True once the table has been read (or reading it failed, so nothing more will come)."""
    return section_coords_state['table'] is not None or section_coords_state['error'] is not None


STATISTICS_FILE_NAME = 'statistics.txt'


def run_statistics_text(run_folder, adata, abc_cache, rois=None, whole_sections=None, cells_selected=None, note=""):
    """The text of a run's statistics.txt: what the run covers (the cell types, the brain sections, the ROIs and whole sections picked) and how
    many cells there are (in the run, in the ROIs, of each class), as counted from the run's own cells `adata` now. `rois` (dicts with
    'section' and 'x_min'..'y_max') and `whole_sections` are read from the run's roi_coords.csv when not given. `cells_selected` is the number
    of cells the selection had before a random subset was taken, when that is known. `note` goes under the title."""
    import datetime
    run_folder = Path(run_folder)
    if rois is None or whole_sections is None:
        roi_csv = run_folder / 'roi_coords.csv'
        if roi_csv.exists():
            file_rois, file_whole = load_rois_csv(roi_csv)
            rois = file_rois if rois is None else rois
            whole_sections = file_whole if whole_sections is None else whole_sections
    rois = list(rois or [])
    whole_sections = list(whole_sections or [])
    obs = adata.obs
    n = int(adata.n_obs)
    name = run_folder.name
    lower = name.lower()
    subset = ("neurons only" if lower.startswith('umap_neurons_') else "non-neurons only" if lower.startswith('umap_nonneurons_')
              else "all cells (neurons and non-neurons)" if lower.startswith('umap_all') else "not recorded")
    sub = re.search(r'_sub(\d+)(?:_|$)', name)
    sections = sorted_sections_descending(obs[SECTION_COL].dropna().unique().tolist()) if SECTION_COL in obs.columns else []

    out = ["Statistics of this run", "=" * 22, f"Run folder:    {name}",
           f"Written:       {datetime.datetime.now().strftime('%Y-%m-%d %H:%M')}" + (f"  ({note})" if note else ""),
           f"Atlas dataset: {dataset().cache_name}", ""]
    out += ["Selection", "---------", f"Cell types:       {subset}",
            f"Brain sections:   {len(sections)}" + (f"   ({', '.join(str(s) for s in sections)})" if 0 < len(sections) <= 40 else ""),
            f"ROIs drawn:       {len(rois)}", f"Whole sections:   {len(whole_sections) if rois else len(sections)}"
            + ("" if rois else "   (no ROIs: every cell of the sections is in the run)"),
            ""]

    out += ["Cells", "-----", f"Cells in this run:                 {n:,}"]
    if sub:
        out.append(f"Pseudorandom subset:               limited to {int(sub.group(1)):,} cells (the limit set for this run)"
                   + (f"; the selection had {cells_selected:,} cells" if cells_selected else ""))
    elif cells_selected and cells_selected != n:
        out.append(f"Cells in the selection:            {cells_selected:,}")
    roi_lines = []
    if rois:
        spatial = load_section_spatial_coords(adata, abc_cache) if SECTION_COL in obs.columns else None
        if spatial is None or 'x' not in spatial or 'y' not in spatial:
            out.append("Cells inside the ROIs:             not available (the cells' positions in their sections could not be read)")
        else:
            x = pd.to_numeric(spatial['x'], errors='coerce').to_numpy()
            y = pd.to_numeric(spatial['y'], errors='coerce').to_numpy()
            section_token = obs[SECTION_COL].astype(str).map(sanitize_section_token).to_numpy()
            inside_any = np.zeros(n, bool)
            for k, roi in enumerate(rois, 1):
                m = ((section_token == sanitize_section_token(str(roi['section']))) & (x >= roi['x_min']) & (x <= roi['x_max'])
                     & (y >= roi['y_min']) & (y <= roi['y_max']))
                inside_any |= m
                roi_lines.append(f"  ROI {k}: section {sanitize_section_token(str(roi['section']))}, x {roi['x_min']:.2f} to {roi['x_max']:.2f} mm, "
                                 f"y {roi['y_min']:.2f} to {roi['y_max']:.2f} mm: {int(m.sum()):,} cells")
            out.append(f"Cells inside the ROIs:             {int(inside_any.sum()):,}"
                       + (f"   ({100 * inside_any.sum() / n:.1f}% of the run)" if n else ""))
            out.append(f"Cells outside them:                {n - int(inside_any.sum()):,}   (from the whole sections picked)")
    else:
        out.append("Cells inside the ROIs:             no ROIs (every cell of the sections is in the run)")
    if 'class' in obs.columns:
        ids = extract_leading_numeric_id(pd.Series(obs['class'].astype(str).to_numpy())).to_numpy()
        non_neuron = np.isin(ids, list(NON_NEURON_CLASS_IDS))
        out.append(f"Neurons / non-neurons:             {n - int(non_neuron.sum()):,} / {int(non_neuron.sum()):,}")
    if roi_lines:
        out += ["", "Per ROI (cells of the run whose position lies in it; ROIs that overlap count a cell in each)"] + roi_lines

    levels = [(lvl, int(obs[lvl].nunique())) for lvl in ('class', 'subclass', 'supertype', 'cluster') if lvl in obs.columns]
    if levels or 'leiden' in obs.columns:
        out += ["", "Cell types in this run", "----------------------"]
        names = {'class': 'Classes:', 'subclass': 'Subclasses:', 'supertype': 'Supertypes:', 'cluster': 'Clusters:'}
        out += [f"{names[lvl]:<17}  {count:,} groups" for lvl, count in levels]
        if 'leiden' in obs.columns:
            out.append(f"{'Leiden clusters:':<17}  {int(obs['leiden'].nunique()):,}")
    if 'class' in obs.columns:
        counts = obs['class'].astype(str).value_counts()
        out += ["", "Cells per class"] + [f"  {label}: {int(c):,}  ({100 * c / n:.1f}%)" for label, c in counts.items()]
    out += ["", "Genes", "-----", f"Genes measured:   {int(adata.n_vars):,}", f"Raw counts kept:  {'yes' if 'counts' in adata.layers else 'no'}"]
    return "\n".join(out) + "\n"


def write_run_statistics(run_folder, adata, abc_cache, rois=None, whole_sections=None, cells_selected=None, overwrite=True, note=""):
    """Write statistics.txt into the run's folder (see run_statistics_text). With overwrite=False an existing file is left as it is: it is only
    made for a run that has none. Returns the file's path, or None if it was left alone. A problem is printed and does not stop the caller."""
    path = Path(run_folder) / STATISTICS_FILE_NAME
    if path.exists() and not overwrite:
        return None
    try:
        text = run_statistics_text(run_folder, adata, abc_cache, rois, whole_sections, cells_selected, note)
        path.write_text(text, encoding='utf-8')
        print(f"Wrote {path}.", flush=True)
        return path
    except Exception as e:
        print(f"Could not write {path} ({type(e).__name__}: {e}).", flush=True)
        return None


CACHE_DIR.mkdir(parents=True, exist_ok=True)

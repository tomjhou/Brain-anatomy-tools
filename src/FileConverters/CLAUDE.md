# FileConverters

- `LifClass.py`, `LifConverterGUI.py`, `reader.py`, `basic_gui.py`, `LifConverterConsole.py`:
  the Leica .LIF to TIFF/JPG converter (copied from github.com/tomjhou/LIFconverter).
- `tifs_to_jp2.py`: per-channel Leica TIFFs to NeuroInfo JP2 (notes below).
- `tools/jp2_boxdump.py`: prints a JPEG2000 file's boxes, XMP and codestream header.
  Use it to compare our output with NeuroInfo's own files.
- `neuroinfo_stack.py` + `jpx_aligner.py` (GUI): re-align NeuroInfo serial section assembler
  stacks (stage 1 only; stage 2 atlas registration is edited in NeuroInfo). See below.

- Launch: `run-assembler.bat` runs `assembler_packages.py --check` (find_spec only, ~0.3 s); if anything is missing it installs every
  library (required + optional h5py/czifile/rasterio/tkinterdnd2) in the console, then starts `SerialAssembler.py` with pythonw.exe and
  closes. Windowless, SerialAssembler calls `app_identity.use_windowless_log` (log + error box). The modules' own lazy installs remain
  as a fallback. On a Microsoft Store Python, AppData writes land in the package's LocalCache: `app_identity.visible_path` names the real file.
- `SerialAssembler.py` (start window) -> `section_loader.py` + `section_project.py` (step 1: find sections on .czi scans:
  threshold, outlines, order; project file `*_project.json` (older `*.sections.json` still open)) -> `jpx_aligner.py` with an in-memory Stack
  (`jpx_path == ""`, `Stack.unsaved`, sections rendered from the scans with `czi_origin = (0, 0)`; first export uses
  `write_jpx_new`). `j2k_partial.py` reads only the needed packets of NeuroInfo's JPEG 2000 frames. `section_order.py` is the thumbnail
  grid for ordering sections by dragging, shared by step 1's third tab and the aligner's "Thumbnails..." window.
  A `.jpx` can be added in step 1 on its own: a single-row "JPX project" (`Project.is_jpx`; `jpx_order` = frames in section order,
  `jpx_sections`), outlines tab skipped, order-tab thumbnails read from the JPX's own frames (`jpx_crop`, lazily, cached as `jt_*.npz`),
  Done -> `ns.open_stack(..., alignment=project.alignment)` + `sp.apply_jpx_order`. `stack_json` records each section's `frame`. The
  aligner's menu "Back to step 3" (`go_back_to_ordering`) saves the project and HIDES the aligner window (it keeps its pictures, edits, view,
  and keeps loading); `SerialAssembler.detect_and_align` shows the loader at the order tab (`SectionLoader.resume`), and its Next brings the
  same window back (`Aligner.show_again`, order from `sp.reuse_order`) unless the outlines/JPX/pixel size changed (then `shutdown()` + a new one).
  Images are created with `master=self.root` (two Tk roots live at once).
  A .czi section whose position on its scan is only the scan's shared origin has `czi_assumed`; that flag is saved in the alignment
  (`stack_json`), restored on load, the check (`ns.verify_czi_origins`) runs whenever any section still has it, and `export_dialog`
  refuses to export until none do (it asks "Export anyway?" only if the check can't run). `neuroinfo_dialogs.py` holds the "which NeuroInfo file?" dialog.
  Outlines edited in the aligner are written back into the project's step-2 polygons (`sp.write_back_outlines`, called from `save_project_state`
  for scan-based projects): the polygon a section came from is found by its `origin_key`, replaced by the section's outline in slide pixels
  (rounded as the project file rounds), and `origin_key` and the window's `reuse_info` are renewed so the hidden window still stands for the
  project. A section whose outline was deleted keeps its polygon. JPX projects have no step-2 polygons (their outlines come from NeuroInfo's files).
  Step 1 on a .xml: `ns.read_reconstruction_xml`, `ns.find_jpx_for_xml` (the XML's recorded name) and `ns.find_case_file` (GUIDs) find the
  JPX and case file; `SectionLoader.jpx_from_reconstruction_xml` then adds the JPX as usual with the XML/.h5 preset in `neuro_presets`.
  Placeholders (NeuroInfo's blank frames that keep the spacing even): in reconstruction.xml a contour with an EMPTY GUID, in the .h5 a gap
  ("Blank") in the OrderedSections chain, so `_load_neuroinfo` takes the order from the XML when it has one; they load as `Section.placeholder`
  (no source, no outline, shown from the frame). One inserted (right-click > "Insert placeholder before this section", in step 3 or the
  aligner's Thumbnails window, any kind of project) is a section whose `frame` is `ns.PLACEHOLDER_FRAME_BASE` + n: for a JPX project kept in
  `project.jpx_order` (made again by `sp.apply_jpx_order`), for a project of scans/images as an entry `[-1, n]` in `project.order` (`sp.
  PLACEHOLDER_SLIDE`; `_order_items` gives it as `(None, n, "Placeholder")`, `build_stack` makes the section). Export
  writes a blank frame for it (`export_stack`), `write_jpx_like` can now add frames (header boxes copied, XMP entries added by
  `patch_xmp_frames`), and the alignment JSON written into the file gets `frame` = the section's place (the frames of the file written).
  The aligner writes its order back into a scan project's `order` (`sp.order_from_stack`, from `save_project_state`), so step 3 shows what was
  done there; a section is told by its source image AND its `origin_key` (`sp.polygon_of`), since images of one size can have identical outlines.
  `order_editor.OrderEditor` is the shared editor of both order windows (grid, Reverse/Reset/Undo, sizes, right-click menu, history): each
  window is its "host" (`order_caption`, `order_new_placeholder`, `order_reset_keys`, ... see the module's docstring). Deleting a section
  takes it out of the order (JPX: `apply_jpx_order` drops the frames not named, counted in `stack.deleted`). The thumbnail size resets each run.
- Leica LAS X projects (.xlef), built in stages (2026-12-01: stages 1-3 done; stage 4's render is in, the export untested). `leica_images.py` is the one place
  the assembler reads Leica data: it calls src/xlef_viewer.py's reading (load_experiment / load_entry / pyramid_level /
  read_plane_whole / pyramid_to_original), so that code can be moved into it later. A Leica image is a slide known by its own
  .xlif path (`sp.is_leica`; `sp.is_single` = .jp2 or Leica: one section, no scenes); the project's folder is the .xlef's
  (`li.project_root`), slide paths are relative below it, the project file is `<brain folder>_project.json`. `leica_picker.py`
  chooses the images in the project's tree (tick boxes, thumbnails, order "as listed" or "by number": LAS X may list images in
  scan order, e.g. BF452 S1: section 1, 8, 2, 9...). Overviews come from LAS X's pyramid (~0.2-3 s); brightfield RGB (thionin)
  gets an inverted gray for detection (`sp.leica_overview`). Only stitched, single-z images are taken (`li.why_not`). No mixing
  with other file types. Aligner: Leica sections are `renderable` (ns.LEICA_EXTENSIONS) and take the .jp2 route:
  jpx_aligner.load_preview builds the preview from LAS X's pyramid (li.preview, ~0.3 s), ns.render_section reads the image whole
  (li.read_image: 3 s fluorescence, ~33 s for a 12-bit RGB thionin scan over OneDrive). Brightfield sections are masked to their
  outline at render, like .czi (li.is_brightfield: R, G, B in one file); fluorescence ones are not. `sp.match_alignment` still groups
  by file basename.

# jpx_aligner / neuroinfo_stack

- NeuroInfo only reads the .jpx (confirmed by the user); .xml/.h5 are used only to recover
  NeuroInfo's alignment from a fresh NeuroInfo stack.
- Alignment recovery: fit case-file outline (source um) -> reconstruction.xml outline (stack um),
  matched by contour GUID and point index; exact (~0.004 um). Do NOT decode the CaseFile ITK
  transform chain: its Reflection2D steps don't match the real mirroring.
- Pixel convention, verified by rendering (corr ~0.997, offset < 0.4 px vs NeuroInfo frames):
  source (col,row) = (px*col, -px*row) um; canvas (u,v) = (px*u, -px*v) um; px = 0.575.
- Edit = rotation/shift/flip in stack um about the outline's AREA centroid (the pivot, stored per section
  in the JSON; files written earlier keep the pivot they stored, the mean of the outline's vertices), on top of the base
  transform. Exports carry a JSON description in a private 'uuid' box (ALIGNER_UUID) appended at
  the end of the file; all other boxes are copied verbatim from the opened file. Only sections whose
  edit changed are re-rendered (default 60 dB); others' codestreams are copied byte for byte.
- Canvas is fixed (NeuroInfo's size); export warns if a section extends past it.
- Previews are cached in %LOCALAPPDATA%\JhouLab\jpx_aligner_cache (keyed by path, size, mtime).
- Test GUI changes headless: build `Aligner()`, `root.withdraw()`, patch `canvas.winfo_width/height`
  and the dialogs, then grab `ImageTk.getimage(app.photo)`. Never show windows unannounced.
- CONFIRMED (2026-10-16): NeuroInfo 2026.1.1 opens JPX files written this way, including the
  aligner's uuid box at the end and OpenJPEG codestreams in place of Kakadu's.

# tifs_to_jp2 — NeuroInfo JP2 converter

Merges per-channel Leica TIFFs (`<name>--C0N.tif`) into one multi-channel JPEG2000
per section that NeuroInfo (MBF Bioscience) can open with channel colors, layer
names and pixel size. Replaces NeuroInfo's own converter, which is buggy.

## NeuroInfo JP2 format (worked out from Microfile+ 2024.1.1 output)
- Boxes: `jP  `, `ftyp` (jp2), `jp2h` (ihdr + colr), `uuid` (XMP), `jp2c`.
- colr: sRGB (16) only for exactly 3 channels; greyscale (17) otherwise, with NO cdef box.
- XMP lives in a `uuid` box (UUID be7acfcb97a942e89c71999491e3afac), padded to exactly
  131072 bytes after the UUID. Layer name = `xmp:GroupName`; color = ColorMap WhiteColor;
  BitsUsed/WhitePoint match bit depth (8 -> 255, 16 -> 65535).
- Codestream (theirs: Kakadu 6.4): single tile, no MCT, 6 decomposition levels, RPCL,
  precincts, COM markers "MBF Bioscience", "MBF_DIMT:1", "MBF_DIMZ:1".
- NeuroInfo's own output is NOT ground truth: it duplicated channels ("Vgat_copy") and
  wrote 0.575 um for half-resolution pyramid data that is really 1.15 um.
- CONFIRMED (2026-10-15): NeuroInfo 2026.1.1 reads our layer names and colors. It built a
  Reconstruction.jpx from our 2-channel JP2s (Tyler, Sequence 001) and kept "gad2"/"foxp1"
  and green/red.

## NeuroInfo Reconstruction.jpx / .xml (aligned section stack)
- JPX (`ftyp` jpx, `rreq`), one `uuid` XMP for the whole stack, then per section a
  `jpch` + `jplh` (both empty) and a `jp2c` codestream. Every frame has the same canvas size
  (sections padded with zeros), 16-bit, Kakadu 20:1. Extract by walking the top-level boxes
  and passing each `jp2c` payload to `imagecodecs.jpeg2k_decode`.
- XMP `xmp:Images` has one entry per frame (Rotation/Translation 0: alignment is baked into
  the pixels; PixelWidth; SizeZ = section spacing in um). Application="NeuroInfo".
- Reconstruction.xml (MBF XML, appname NeuroInfo): `<images>` points at the .jpx (path may use
  a different drive letter); one `SectionOutline` `<contour>` per section, points in um with
  `sid="S<n>"`; `<filefacts>` lists sections with `top` (z, um) and cut thickness. Sections are
  renumbered 1..N, so they don't map by name to the source files.

## Source data facts
- Leica TIFFs are 12-bit values (max 4095) in 16-bit files, so they look dark;
  the converter scales x16. Metadata/*.xlif confirms (`Resolution="12"`, `LUTName`).
- Pixel size comes from standard TIFF XResolution/ResolutionUnit (Leica writes
  numerator 4294967295, unit cm -> round to 5 decimals). ImageJ uses unit=1 plus
  `unit=micron` in ImageDescription. Values outside 0.05-50 um are rejected.
- "Pyramid" exports (`_pmd_0`...`_pmd_7`) are reduced-resolution 8-bit copies; even
  `_pmd_0` is 2x downsampled. Use the full-resolution folder instead.

## Encoder (imagecodecs / OpenJPEG)
- Single tile, single quality layer only. Quality is target PSNR in dB relative to
  full scale, so the same dB compresses 8-bit far less: defaults 50 dB (16-bit) and
  45 dB (8-bit) give ~20-25:1. No compression-ratio control; if tiling, multiple
  layers or a target ratio is needed, switch to glymur or Kakadu.

## Working with the data — IMPORTANT
- Data folders are OneDrive/SharePoint and most files are online-only placeholders.
  Opening ANY byte (even a TIFF header) downloads the whole file (200 MB-1.2 GB).
  Check the attribute first (`os.stat().st_file_attributes & 0x400000`, see
  `is_online_only`); never scan, preview or convert real folders casually.
  Free space again with `attrib -P +U <file>`. A careless test once pulled ~40 GB.
- Prefer small synthetic TIFFs (tifffile.imwrite) for tests.
- Don't open GUI windows during automated tests: construct `Jp2Gui`, call
  `root.withdraw()`, and drive it with `root.update()`.
- `gather_inputs()` saves `~/.tifs_to_jp2_settings.json`, the user's remembered GUI
  settings. Tests must not overwrite or delete it.

## Environment
- Windows; several Pythons installed, and `python` may be 3.15. The script
  auto-installs numpy/tifffile/imagecodecs (wheels only) into whichever Python runs it.

# Step 6: sections in the atlas (atlas_alignment, atlas_view3d, atlas_step5)

- `atlas_alignment.py`: NeuroInfo's stage-2 atlas registration, one ITK file per section (`<stack>sNNNNNNNN.txt` in each
  `*_transforms` folder NeuroInfo writes beside a detection run; all of G3's were identical). The transform (NOT ITK's usual
  ScaleVersor3D) is in the module docstring; checked against marker exports (*_points.csv) to 0.07 um; written back byte for byte.
  Atlas um = CCF um (x ML, y DV down, z AP), verified: G3's cells fall in the CCF annotation_25 as they are.
- `atlas_view3d.py`: serves the page on 127.0.0.1 with server-sent events: `/` is `atlas_page/index.html` (title filled in),
  `/page/<path>` the rest of `atlas_page/` (`page_file`: only inside that folder, known types). The page: `page.css`,
  `nowebgl.js`, and ES modules in `atlas_page/js/` (no build step): `state.js` (what modules share: selected section, plane
  frame, editOK; modules cannot assign each other's exports), `scene3d.js`, `gpucut.js`, `view2d.js`, `edit.js`, `main.js`
  (startup, keyboard, events). While any of A/B/C is open, the 3D picture is drawn shifted right by half the left panel's width
  (scene3d shiftForPanel, on resize and each fold's toggle: camera.setViewOffset, at most a quarter of the view; all
  folded: centred), so the brain sits clear of the open panel while the orbit
  centre stays the brain's centre (turning still turns it in place; picking follows). The modules import each other in a circle: module top level only builds its own things and
  adds listeners; cross-module calls start from main.js. New features get their own module. Packaged: assembler.spec copies
  the folder (`datas`), and `--selftest` checks it is there. Three.js r160 is a local copy in `atlas_page/vendor/three`
  (three.module.js + addons/controls/OrbitControls.js from cdn.jsdelivr.net/npm/three@0.160.0, MIT LICENSE; `* -text` so git
  keeps the bytes), so the page works offline. Import-map values must start with `./` (a bare `page/...` is ignored).
  A section = its preview as a texture (alpha = its outline) + one 4x4 matrix (texture unit square -> atlas um, through the
  aligner's edit and NeuroInfo's transform), so edits send matrices only. Brain shell: 100 um voxel surface of annotation_25,
  Taubin-smoothed, cached in jpx_aligner_cache.
- `atlas_step5.py`: the aligner's "Step 6" button and menu (`open_atlas_view`), `after_redraw` (called by `Aligner.redraw`), `close_atlas_view`.
  NeuroInfo section n = the stack's n-th section; a reordered stack or a different section count is warned about.
  `StandaloneAtlasView` (`run_standalone`) is the start window's "Step 6" card: a JPX as it is (no aligner, no source images,
  no slide locating); its own frames decoded at ~600 px, 4 at a time, coarse to fine (every 16th first), cached as *_small.npz.
  Sections without an outline (read-only JPX) show where the picture is brighter than NO_OUTLINE_THRESHOLD.
  Its open dialog's recent list is the aligner's, so section projects (.json) are in it: ask_jpx shows each as the JPX it
  exports to (project_jpx: planned_jpx, relative to the project; left out until that exists), each stack once; Remove
  from list forgets the stack and the projects shown as it. A .json path still given directly (start(path)) opens its
  JPX the same way, or says it has none yet. A recent project renamed in its folder is found again
  (section_project.resolve_recent_project, from the Assembler's, Step 4's and Step 6's dialogs): projects carry a `uid`
  (made at first save; a copy saved under another name while the original exists gets a new one), and each listed
  project's identity (uid + a key of its images and order) is kept in the settings ("project_ids", by path); a missing
  one is matched among the unlisted project files of its folder (uid; for uid-less ones the images key, only if exactly
  one matches), every recent list is changed to it, and the dialog's row follows (details may return "moved_to").
- Project files and drives: Project.save drops each alignment section's `source_absolute` only when it has a
  `source_relative` (a scan on another drive than the project has none, and would otherwise lose its path; then
  match_alignment fell back to names, which it now strips). Step 4 treats any .json it was shown with as its project
  (not only *_project.json): before, a project named otherwise was never autosaved, and only the close asked to
  discard. A failed project save is written to the crash log with its traceback.
- Export renders several sections at once (neuroinfo_stack.export_workers: the Settings' "Sections encoded at once",
  jpx_aligner.export_parallel / settings key "export_parallel", 1-6, default EXPORT_PARALLEL = 4; fewer if free memory
  is short, 1 if it cannot be told). OpenJPEG keeps only a few cores busy per encode, which is why. The export log says
  how many were used. HTJ2K was tried as a faster encoder (2026-12-02): NeuroInfo hung opening it, so it is not used.
- "Fit the canvas to the sections" (neuroinfo_stack.fitted_copy) keeps the old vertical centre line as the centre (the
  canvas is symmetric about it across; fitted tightly top to bottom): the midline is aligned on the crosshair, and the
  atlas alignment counts on it. Edit > Shift all sections across... (start/finish_midline_pick): a click on the current
  section's midline moves every renderable section by the same edit.dx_um so the point lands on the centre line; one
  undo step; warns when Step 6 has work for the stack.
- After an export the window continues from the exported file, whose frames are the sections' places (frame k = place
  k): export_finished re-files the loaded previews (and frame_previews) under the new numbers. Before, a stack reordered
  since it was opened showed other sections' pictures under the outlines after an export. Then a dialog reports the
  export's time (report_export_time).
- Export's suggested file: the opened JPX's; else the JPX named in Step 6 (planned_jpx); else, for a stack made from a
  project, atlas_step5.suggested_jpx_name (the project's folder's OUTPUT_FOLDER "JhouSectionAssembler", so the JPX and
  Step 6's transforms beside it stay apart from the scans; the project .json stays at the top; for Leica the name is the
  .xlef's stack name). The folder is made only for the save dialog (make_folder_for_dialog) and removed again if the
  dialog is canceled or the file is put elsewhere while it is still empty. Not Stack.folder,
  which for an in-memory stack is its first image's folder (Leica: .../<scan>/Metadata, beside the .xlif files).
- The export's time-remaining estimate (ExportProgressDialog.estimate, every 0.5 s): work = each section's weight
  (export_weights: re-rendered 0.7 + 0.3 x outline area over the mean; copied 0.02; placeholder 0); work done = the
  sections finished (export_stack's `finished` callback) plus the part of those under way that their time so far makes
  of a section's measured duration; rate = work done / time; + FINISH_S for the file write. Counting sections as they
  started ran short; counting only finished ones jumped up by up to ~2 min at each bunch of completions (several run at
  once and finish together). Replayed on the sox-98D log: within ~2 s, no jumps.
  A project renamed before its identity was recorded cannot be found: Browse for it once. open_file_dialog's recent list (every program's open dialog): a right-click
  on a row offers Open folder (open_enclosing_folder: Explorer with the file selected, Finder on macOS). poll() reports an error in a "call"
  (status line + traceback to the crash log) instead of swallowing it, and calls queued from an except block bind their
  text first: `lambda: self.fail(f"...{e}")` ran after Python had deleted `e` (NameError, swallowed: a window stuck for good).
  Which transforms (both entry points): `find_transform_folders` lists every `*_transforms` folder beside the JPX (and one
  level down) holding this stack's section files, with their newest file's date; `transform_chooser.py` asks when there
  are 2+ (newest first, sortable headings, the folder used last time preselected and listed even if not found; Step 6's own
  `_edited_transforms` marked), uses a single one without asking, and browses when there are none.
- `atlas_slice.py`: the 2D view's atlas cut. Samples annotation_25 (labels = ABC parcellation indices, names at division /
  structure / substructure from the ABC's parcellation_to_parcellation_term_membership_*.csv) over a section's texture square
  through its current matrix; /cut/<id>.png draws borders (optionally filled), /region names the point under the pointer.
  The page refetches the cut at most every 60 ms while matrices arrive (a throttle: a debounce never fires during a drag).
  2D modes (checkbox "Aligned to the atlas", the default): the atlas held still in one plane frame for all sections
  (atlas_slice.plane_frame: mean normal of the sections' planes, u = left-right, v = ventral; `frame` in scene.json with its
  window `box` = the brain shell's extent), each picture drawn by its 2D affine (atlas_slice.plane_affine), the cut sampled
  over the fixed window ON each section's own plane (window_matrix; exact for per-section tilts too, the picture then seen
  along the frame's normal). Unchecked: the picture as in the JPX, the cut over its square. /cut sends the matrix it used in
  X-Cut-Matrix; the 3D borders are placed with it. Each mode keeps its zoom while stepping (Fit: the brain / all outlines).
  GPU cut (default once loaded): /labels.json + /labels.bin (atlas_slice.gpu_payload: the volume cropped to the brain, 5 MB
  gzip, cached on disk) become an R16UI 3D texture; a GLSL3 shader samples it per pixel (toAtlas: quad -> atlas um) and draws
  borders where the region code differs from the next screen pixel's (dFdx/dFdy), 1 px at any zoom. 2D: its own WebGL
  canvas (#cutGL) over the picture's canvas, full 25 um volume; 3D borders: a 50 um copy (stepv 2) in the main renderer.
  Hover names are read from the volume in the page. Without WebGL2 or the volume, the server's PNG cuts (/cut) are used.
  Three r160 GLSL3: declare `out`/`in` and the fragment output yourself (no gl_FragColor / varying).
- `atlas_edit.py`: editing NeuroInfo's registration from the page (POST /edit -> StackInAtlas.edit -> RegistrationEditor).
  Only the ITK transforms change, never the JPX; saved to a NEW folder `<stack>_edited_transforms` beside the JPX (NeuroInfo's
  folders are never written), remembered as the stack's transforms. Page: Save transforms as… dialog (name; `_transforms` fixed, so
  find_transform_folders finds it; op save_check as typed, then save {name, replace}); folders Step 6 saved are listed in settings
  `atlas_saved_folders` (`atlas_edit.is_ours`: may be replaced, shown as "Step 6 (your edits)" in the chooser); others refused. Shared: altitude/azimuth (vx = sin(-alt/2)), scale x/y,
  AP shift and spacing (both written into each section's t_z; the middle section keeps its place). Per section: in-plane
  rotation about its outline centre, shift solved from a move in the 2D frame. Anchors (stage 1 of the anchor mode): sections
  marked ★ Anchor (2D bar, or stage B; "Anchors hold" there too; "Interpolate between anchors" was removed: it
  erased leveling and hand adjustments) set a straight-line baseline of each
  section's (rotation, pivot shift q); moving an anchor carries the sections up to the next anchors along (offsets kept,
  never stored: file minus baseline); "anchors hold" re-places the anchors in the 2D frame after an angle or scale change;
  saved as `step6_anchors.json` beside the ITK files (NeuroInfo ignores it), read back by read_anchor_file. Per-anchor AP
  (stage B's anchor table, um from the atlas front; op anchor_ap {number, value}): `_depth` gives each section's t_z offset from
  places along the stack (section z + t_z): anchors' own, a straight line between (even spacing), the end pair's spacing on
  beyond; no anchors: spacing about the middle. Depths are relative to tz0 (the loaded files; all 0 on reload). Page
  stages A-C in the left panel (A View, B Anchors & atlas alignment: the anchors, then the shared settings under a
  sub-heading; C Cell detection; leveling is not a stage: the top bar's Level sections…, see below): no anchors until
  B's "Choose automatically" (default_anchors: 1/6, 1/2, 5/6; under 8 sections 1/4, 3/4; symmetric rounding), the 2D
  bar's ☆ Anchor, or a saved anchor file. The anchors own AP once there are any (table of anchor AP fields,
  Per-anchor scale (only scale: tilt stays shared, varying it would make sections non-parallel and the 2D view's one
  frame wrong): anchor_scale {a: [fx, fy]} factors on scale_global (the Scale sliders); a section's factor is linear
  between anchors, the end anchor's beyond (_scale_factor); _set_scales() resizes changed sections about their own
  pivots (_move back in the 2D frame), the sliders use keep_centres=False (as before: about the transform centre, hold
  re-places anchors). New anchor = its current factor; Clear = all back to 1; op anchor_scale {number, key, value %
  of the setting; or absolute: the anchor's own %, with all: every anchor by the same amount (_set_anchor_scales)};
  saved in ANCHOR_FILE "scale" (read_anchor_scales), autosave anchor_scale + scale_global, undo snapshot. Page (edit.js
  scaleMode / showScaleMode; no per-anchor boxes): the Scale sliders are blue = the global setting (no anchors, or "Same
  scale for all anchors" checked); orange = the selected anchor's own scale (unchecked; sends anchor_scale absolute,
  Shift-drag adds all); grey, read-only = a section between anchors, showing its interpolated scale (section_state
  "scale"; pointer-events off so the row's tooltip shows). The box shows unchecked whenever a factor is not 1; checking it
  asks, and op anchors_same_scale makes the global the anchors' average and every factor 1. "Move all anchors along AP"
  (op anchors_ap_shift) was removed.
  The "µm apart each" between anchors (anchor_gaps -> section_thickness) is the section thickness, measured square to the
  (parallel) sections, as the cryostat was set: not the AP gap between centres (= thickness x cos of the cutting angle,
  plus in-plane centre offsets). The Section spacing setting is the same measure. The "Before / after ... (continued)"
  line under the anchor list (beyond_spacing) was removed.
  Clear = _clear_to_uniform: drop anchors, AP back to even spacing at the spacing setting about the middle section,
  in-plane nothing moves; Choose automatically still uses _bake_depths first: replacing anchors moves nothing); beyond the end anchors the end pair's spacing continues (one anchor:
  the spacing setting). The shared settings hide Move all along AP with anchors, and spacing with 2+. Hold keeps
  anchors' AP too. Start from
  scratch (the transforms chooser's button, also when none are found; the page's Load transforms… too): transform_chooser.SCRATCH
  -> atlas_step5.scratch_folder ('<stack> (from scratch)' beside the JPX, never made: the autosave key) and
  aa.scratch_registration (NeuroInfo's form: F = diag(1,-1,-1), c = stack centre, t = 0, f = ATLAS_CENTRE_UM - F c; no tilt,
  100% scale; section 1 at the front); saved like any edits (default name '<stack>_scratch'). Level the sections
  (`section_symmetry.py`, page level.js, before anchors): each section resampled into the 2D frame about its pivot; mirror
  search over turn and left-right line (FFT row self-convolution; 0.6 picture band 80-400 um, skipping tile seams + 0.4
  outline Dice), confidence; neighbours registered (ECC); corrections solved along the chain (robust IRLS on both) so torn
  sections follow neighbours; anchors held. POST /level/estimate (background, {"kind": "level"} events), strip charts,
  Apply = /edit op level: [n, deg, du, dv, pu, pv], turned about the estimate-time frame pivot (pu, pv), so it composes on
  top of any edits made since exactly as the preview shows (the estimate is NOT dropped by edits; only Apply, a new
  estimate or other transforms end it). Undo of the Apply restores it (_level["applied"] vs editor.undo_count). The
  waiting estimate (with hand adjustments) is kept in <autosave stem>_level.json and reloaded by start_editing.
  Step 4 has the same leveling (`step4_level.py`, the aligner's "Level the sections..." (second row under the list, beside a second Undo), a Tk Toplevel
  with three Canvas strip charts, no Interpolate, no hand tweaks): frame = the stack canvas (u = x um, v = -y um),
  midline = canvas_w/2; st_to_uv from the aligner's warp_section chain (canvas px <- source px <- preview px).
  Corrections go into the section's Edit (rotation -= deg, dx += du, dy -= dv: a turn about centre+shift composes
  exactly), Apply = one undo step. Sections with frame previews / not renderable are passed as `fixed`. The preview is
  Aligner.level_preview {frame: row}, drawn through Aligner.shown(sec) (picture, outline, pivot cross only). Closing
  the window (or quitting the aligner) with an estimate not applied asks: Apply / close without / stay.
  Aligner undo steps: [(frame, Edit), ...] (placement), ("outline", frame, points), ("order", [sections], cur frame,
  deleted count) pushed by move_to and OrderDialog.apply (undo brings back what Thumbnails took out, drops its new
  placeholders). Delete stays permanent: it strips its section from every step. show_again (back from step 3) drops the
  order steps. The list's drag starts only if left_button_down() (GetAsyncKeyState) still holds: motions queued while
  a click's redraw kept Tk busy are not a drag.
  Aligner drawing: redraw warps each section's display_layer (its preview coloured once into uint8 RGB, or luminance
  for overlay mode, by 16-bit lookup tables; cached per frame and kind, keyed by the brightness settings, DISPLAY_CACHE
  layers). Compare modes (var_mode): "color_grey" (the default: this section in true colours cross-faded with the
  other's luminance in grey, as Blend does), "blend" (both in true colours), "overlay" (red and grey) and blends with cv2.addWeighted: ~4 ms for two sections instead of ~300 ms. Drag, pan and wheel call
  request_redraw (after_idle, coalesced). warp_section (raw float values) is kept for the Thumbnails dialog.
  Up / Down in the section list and Page Up / Down (step_section) are paced, not coalesced: each moves one section and
  puts it on the screen (update_idletasks) before the next key; key repeats whose event.time falls within the last
  step's drawing time (if over KEY_STEP_SLOW_MS, + KEY_STEP_SLACK_MS) are dropped, so a held key shows every section at
  the drawing's pace instead of piling up and jumping. Step 4's open dialog (open_dialog -> ask_stack, also File > Open)
  is open_file_dialog's two-panel one over the File > Recent list (stacks and section projects). The aligner's window
  opens maximized (state "zoomed"; -zoomed on X11) on the home monitor; un-maximized it is open_on_home's 1500x950.
  Step 6 page <-> aligner selection: the page POSTs /select, the aligner selects it and broadcasts 'select' back.
  main.js routes those through scene3d.selectFromServer, which ignores echoes of sections the page told in the last
  2 s other than the latest (a fast slider drag otherwise jumped back to the sections passed over).
  B's anchor table (edit.js showAnchors): rows rebuilt only when the anchor list changes, else updated in place (a
  slider being dragged is not replaced). Each row has an AP slider (op anchor_ap with a gesture: one Undo step),
  limited to between the neighbouring anchors (AP_MIN_GAP um per section between) and 0..AP_MAX (2 x ATLAS_CENTRE
  AP). The selected anchor's row is highlighted (scene3d.select dispatches 'sectionselected'). The strip charts are
  leveling itself: closing them (✕, or Level sections… again) ends leveling; the estimate is kept and shown on reopening. The section slider sits over a canvas of ticks (#secTicks, scene3d
  drawSliderTicks: one per step at the thumb-centre positions, blue; anchors orange and longer; not loaded, dim).
  Export with "Fit the canvas" (in-memory stacks) moves every section by d (ns.fitted_copy) and the canvas centre by dc.
  Step 6 work made before the export (planned JPX) is then off by d in the atlas, so export_finished closes Step 6, renames,
  and calls atlas_step5.shift_step6_work(out, d, dc): each transform's shift t -> t - Rz d (exact: e' = e + d), scratch-
  based autosaves t - Rz (d - dc) (their scratch centre moves with the canvas). d of an earlier export can be recovered:
  JPX base t - old canvas centre (the scratch transforms' centre) + R pivot_src, the same for every section.
  Export quality: ns.encode_frame encodes at effective_quality_db = quality + 20 log10(65535 / frame peak) (capped 100):
  the dB are of the frame's own range. Plain 60 dB of 65535 flattened 12-bit-valued Leica frames (peak ~3500) into blocks
  (RMS error ~62 counts, files of a few MB); full-range frames are unchanged. Exports made before this need exporting again.
  Reduced JPEG 2000 decodes (skipres=k): reduced pixel j IS full pixel 2**k j (index convention), and the width is
  ceil(W / 2**k). Everything that then takes kx = W / width (corner convention: decode_frame_reduced -> load_frame_preview,
  load_small_frame; frame_tiles' quarter frames; section_loader.jpx_crop) must pass it through ns.reduced_as_blocks, or the
  picture sits (2**k - 1) / 2 px right/down (15.5 px = 9 um at 1/32 for sox-98H: "sections moved after export" in
  standalone Step 6). Code that maps reduced j -> 2**k j itself (cell_detect, reduced_mean/CZI locating, section_project's
  jp2 overview geo (0, 0, 2**r)) is already right: don't add it there. Cache keys were bumped (frame2, atlas3d2, jpxcrop3).
  The aligner remembers each stack's brightness/channels in settings "display_levels" (normcase JPX or planned JPX path;
  save_display, 1.5 s after the last change); standalone Step 6 uses them (atlas_step5.remembered_levels), else auto.
  tiles.js: frame tiles are read whenever the screen is finer than the section's picture (the starting view too: a 512 px
  picture of a 21504 px canvas looked pixelated), clipped to the section's outline (the canvas background's noise showed).
  Chart layout: #levelChart and #sectionBar span the page (z-index over the 2D panel); the 2D panel and divider end at
  --dock (66px, or above the chart when shown: level.js updateDock). Each row's x = its slider step's thumb centre
  (scene3d.sliderSteps), so chart and slider line up. Shift-click selects rows; Interpolate = monotone cubic (PCHIP over
  slider step) of deg/du/dv between the first and last selected, anchors skipped, marked tweaked, one Undo entry
  ({rows: [...], after}); level_tweak takes rows: [...] in one request. While sections load (scene3d 'sectionsloading'
  event) the chart is greyed but for its ✕ (.busy), preview/hand-levelling off, no blank estimate. With leveling open (and aligned)
  view2d.paintCut draws the cross hair, and the atlas cut only once anchors are chosen (else hideGpuCut clears
  the GPU cut canvas, which sits over the 2D one); the cross hair: vertical at the atlas midline (ATLAS_CENTRE ML at the picture's
  depth, through planeFrame.m), horizontal at the frame box's middle.
  Per correction: each chart row has its own Estimate (POST /level/estimate {"params": ["deg"|"du"|"dv"]}) and
  Interpolate; B's "Estimate all" and the header's "Interpolate all" do all three. level_stack(params): deg/du need the
  symmetry scan; dv = chain solve of the ECC links' v (mv + pivot v difference) with a weak pull to 0 (DV_PULL 0.03:
  removes section-to-section jitter, keeps the course; G4: a second pass after Apply leaves median 6 um, max jump 18 um).
  _merge_level puts the new params into the existing rows (others, and their pivot, kept; tweaked rows kept with keep).
  Page version = server version: atlas_view3d.PAGE_SNAPSHOT reads atlas_page/ once at import and page_file serves
  only that (a page edited on disk while the program ran once sent level_tweak batches an older server ignored, and a
  whole leveling session was silently lost). Restart the program (or the test harness) to see page changes.
  level_tweak answers {ok: taken, sent}; level.js tweaksLost() on any shortfall: red status, an alert, Apply blocked
  until the chart is the server's again (showResult). Apply first waits for queued tweaks (drainTweaks).
  Leveling (the top bar's Level sections… toggles #levelChart; state.js levelOpen = chart shown; any time, any stage open:
  the user levels mostly in step 4 and touches up here, usually after the anchors) adjusts each section on its own, anchors
  too: the estimate holds nothing fixed, level_tweak and Apply include anchors, atlas_edit._level never propagates. The
  page sends move/rotate/set_section/reset_section with "alone": true (apply() then skips _propagate) whenever
  state.js movesAlone(): leveling open, or the 2D bar's Adjust alone (#secAlone, shown for an anchor only; state.alone = its
  id; off by itself when another section is selected or it stops being an anchor). Positions are what is kept, the
  anchors' baseline is derived, so the sections between keep their places (and toggling ★ off/on would NOT do the same:
  it drops the anchor's AP, the sections between re-spaced). Otherwise moving an anchor carries its neighbours. The 2D
  bar's #modeBadge says what a drag moves (view2d showMode: green "Level: this section only" with leveling open, green
  "Anchor: adjusted alone", orange "Anchor: carries neighbours" otherwise). Preview and drag-adjusting the estimate only
  while leveling is open (previewOn). The chart only marks
  where the anchors are (isAnchorNow = current anchors).
  3D anchor arrows: scene3d placeAnchorArrows (orange Lambert, lit by a camera light; only they use lit materials).
  Each arrow group holds an invisible hit cylinder (userData.arrowHit, radius 2.2 x headR) so a click on the arrow
  selects its section; pointerup raycasts the arrows before the sections. An empty 3D click selects nothing.
  Hover (pointermove, no button down): the arrow under the pointer swaps to arrowHoverMaterial (paler, brighter) and
  the cursor becomes a hand.
  Stop-glide: a left pointerdown within 120 ms of an OrbitControls 'change' (and not mid-drag) calls stopGlide, which
  zeroes the damping momentum (an undamped controls.update, camera restored) and skips that click's selection.
  Redo: atlas_edit keeps a redo stack (undo pushes the state to it, redo back; any new undo step clears it; state
  can_redo). The page's Undo/Redo interleave the sections' edits with Level's hand adjustments: edit.js redoKinds
  remembers which kind each Undo took back, level.js keeps tweakRedo; a new edit of either kind forgets all redo.
  Redo of a Level Apply removes the estimate again (_level["unapplied"]). Keys: Ctrl+Y, Ctrl+Shift+Z.
  Unsaved scratch work: transform_chooser shows a "From scratch (unsaved edits)" row (unsaved_edits key ending
  " (from scratch)", not a dir); choosing it returns the scratch folder, the Start from scratch button returns SCRATCH.
  atlas_step5._from_chooser -> (folder, restore): restore unless SCRATCH; start_editing(restore=True) restores a pending
  autosave at once (editor.auto_restored/_undo; the page's #restoredNote until the next edit). _remember_folder records
  scratch too, so "(used last time)" is honest; _remembered_folder accepts is_scratch paths.
  Page Close (#closeBtn, top right; shown when GET /transforms says can_close): POST /close -> sia.on_close_request,
  set by the aligner's _with_folder -> _close_from_page (unsaved-edits question in the aligner's window, then
  close_atlas_view; the aligner stays) and by StandaloneAtlasView -> close_from_page on the Tk thread = ask_close (the X's own unsaved-edits question),
  the window raised to ask and iconified again on Cancel. The page's banner then says "Closed" (state.closingOnPurpose).
  Opening leveling with no estimate: POST /level/blank makes rows of zeros (blank: True, own_* None) so sections can be levelled
  by hand and applied without estimating (also again after an Apply while it is open). Estimate {"keep": true} keeps the
  tweaked rows as they are; a stopped/failed estimate puts back what there was. Page lost (SSE error > 1.5 s): main.js
  greys everything out under #disconnected and swallows input until the news reconnects. G4: 16 s, re-estimate after Apply ~0. Preview (on by
  default): view2d.displayTransform = level.previewTransform (turn about the result's frame pivot, du) composed with
  pictureTransform, for the picture, previous overlay and detect tiles/cells only (the cut and hover keep pictureTransform);
  skipped for sections that are anchors now. While the preview shows a non-anchor section, 2D drags adjust its row
  (deg += turn about the shown centre pivot+(du,dv); du/dv += pan) instead of the section: /edit op level_tweak stores it
  (no editor change, no version bump), the page's Undo interleaves tweaks with section edits by state.undo_count. Undo per gesture; autosave in the picture
  cache (atlas_edits_<key>.json), offered back on the next opening. Page: drag = move, Shift-drag = turn, Ctrl/right = pan
  (atlas-aligned 2D view only); state requests are merged so stepping fast does not queue them.
- Load transforms… (page, beside Save): POST /transforms/load -> `sia.on_load_transforms` (set by both hosts) ->
  `atlas_step5.load_other_transforms` on the Tk thread: find folders (worker), `choose_transform_folder(always_ask=True)`
  (comes to the front), read (worker), `StackInAtlas.use_registration(reg, folder)`: new reg + frame, fresh editor (a dirty
  one's edits autosaved first; the page confirms), matrices sent, then {"kind": "transforms", folder, frame} (page: planeFrame,
  cut, state). Pictures are not re-read. `registration_listeners`: DetectionSession re-places its cells (its `reg` is a
  property of sia's). GET /transforms -> {available, folder, path}.
- `cell_detect.py`: cell detection, no interface (also a command line for one frame). One channel; signal = channel
  smoothed (smooth_um) minus a rolling-ball background (morphological opening, background_um wide; a plain blur made the
  rims of dark holes into "cells"); brightness peaks (find_peaks: maxima of the signal smoothed to min_um/4, at least
  min_um/2 apart); every pixel above a floor belongs to the peak its steepest uphill path reaches (prepare_basins:
  8-neighbour argmax + pointer jumping, unkept maxima to the nearest peak by a labelled distance transform), so touching
  cells part along their valley (dense CTB regions are touching cells); a cell = a peak's pixels above `threshold`
  (cells_at: bincount over the pixels, milliseconds), size gate min_um..max_um (equivalent diameter); strength = its
  brightest pixel. A run's find_cells = prepare_basins at floor = threshold + cells_at, so a preview prepared with a lower
  floor gives exactly a run's cells.
  Works in strips (STRIP_ROWS + margins) so a full-size G3 frame (15780 x 11488 x 3, 1.1 GB) fits. Frames are read whole
  (read_payload): over the network one large read is quicker, and partial reads were starved of Python by the finders.
  Checked on G3 section 131 against NeuroInfo's CTB / GFP detections (matched within 8 um): 93/125 CTB and 49/58 GFP
  found at threshold 5000 in EGFP (the earlier blob-and-split method: 75 and 42; it dropped bright regions over 300 um); NeuroInfo's positions map to the frame exactly (frame px = experiment um / 0.65, y negated).
- `frame_tiles.py`: the normal 2D view sharpens as it zooms (start window's Step 6 only). GET /frame/info, GET
  /frame/tile?id&level&x&y: TILE px tiles of the JPX frame, all channels through sia.colorize (exactly the section
  picture's colours), alpha where the frame is non-zero; 202 while the frame is read (one reader thread, newest request
  first), then event frame_ready (the page re-asks its waiting tiles). Levels >= 2 from the frame read at quarter size
  (a partial read), 0-1 from the full frame (whole read); QUARTER_KEEP / FULL_KEEP frames kept, PNGs in TILE_CACHE. The
  page (atlas_page/js/tiles.js, shared with detection's tiles) asks only below the level of the section's own picture
  (log2(frame width / picture width)), drawing the picture underneath meanwhile ("Loading sharper image…").
- `detect_session.py`: the page's cell detection (start window's Step 6 only: it searches the JPX's own frames).
  Routes on `view.routes` (POST /detect ops state/preview/run/cancel/export; GET /detect/tile?id&gen&channel&level&x&y:
  a TILE (512) px tile of the previewed channel at level L = frame shrunk 2**L, PNG, kept in TILE_CACHE; `gen` names
  the decoded frame; optional &lo&hi = the page's own black / white levels, else the section's automatic ones; GET
  /detect/results.json; POST op histogram {id, gen, channel, show: picture | signal} -> {range, counts[HIST_BINS],
  auto}: the tissue's brightness for the panel's black / white sliders (detect.js showLevels: shown with the detail
  tiles only; levels kept per channel and per picture / signal in localStorage atlas3d.detectLevels, for every section,
  until Auto; while new-level tiles come, the last complete layer is drawn under them: drawTileLayer ask:false)), events detect / detect_cells / detect_clear. Preview keeps the decoded
  frame, signal, peaks and their pixels (prepare_basins with floor = FLOOR_FRACTION x the threshold; a lower threshold
  prepares again, never below MIN_THRESHOLD_16BIT = 1000, scaled to the bits the pictures use (the JPX's bit depth, or fewer
  once a decoded frame's brightest value shows them, with PEAK_SLACK for lossy overshoot: Leica's 12-bit values in 16 bits
  -> 62; peak_seen; a preview's threshold is held to it only after its frame is decoded, and the page raises a saved one only
  once min_known, so a 12-bit stack's low saved threshold is not lost to the 16-bit floor at load), which the slider, the page and the
  session all enforce): a threshold or size change is then milliseconds (the page sends the slider up to 10 times a
  second; its status shows "Finding…" only after 0.3 s). Outdated work stops: prepare_basins(should_stop=) raises
  Stopped when a newer request waits, an outdated answer is not sent, and the page drops answers whose `params` are not
  its current ones (and states older than one it has shown: each state carries seq + boot, as a request's "busy" reply can
  arrive after the worker's own "done") and redraws once per frame; the run is read -> decode -> FINDERS find
  threads. Kept cells: `results` + `result_params` (id -> Params.as_dict). "Keep this section's cells" (op keep) stores
  the preview's cells as shown (pv cells_p, cells_at with img for channel means, atlas). A run keeps the sections whose
  result_params equal its own and finds only the rest (run.reused; detect_clear carries `keep`); sections kept with other
  settings are dropped. The page warns when kept sections mix settings (results.by_params, #dMixed). Caches: `frames`
  (FRAME_KEYS of pv per (id, skip), no count limit: oldest dropped while ns.available_memory() < 2 frames + reserve,
  reserve = max(FRAME_CACHE_RESERVE_MIN 4 GB, FRAME_CACHE_RESERVE 10% of ns.total_memory()); FRAME_CACHE_UNKNOWN = 4
  sections when memory cannot be told; cleared when a run starts) makes a return to a recent section skip read/decode (0.3 s vs 4 s,
  sox half size); `cell_cache` ((id, _pkey) -> cells, CELL_CACHE_MAX) plus kept results are broadcast at once on a
  preview with the same settings. gen / sig_gen come from gen_count (never reused: a restored section brings its own
  back), and server tile keys include the id. Export = NeuroInfo's _points.csv exactly (two header rows, CRLF,
  latin-1; experiment um, strength = peak signal, every channel's mean, atlas um, region at the ABC substructure (its
  "-unassigned" ones as their structure), Allen id from an ontology*.csv beside the CCF browser's atlas, hemisphere left
  when atlas x > 5700). `export_folder` = beside the JPX. "Export for NeuroInfo (.xml)" (op export_xml,
  export_neuroinfo / neuroinfo_xml) writes the set NeuroInfo's own detection saves: `<name>.xml` (header copied from
  G12's NeuroInfo 2024.1.1 files, CRLF, ISO-8859-1, all-black thumbnail, images = the JPX's name, scale, z0 and spacing,
  slices = the JPX's frames; one Cross marker, points x = px u, y = -px v, z = section_z(n), d = strength, no section
  number, as NeuroInfo's), `<name>_transforms` (write_transforms of the current reg, files named by the JPX stem; byte
  identical to G12's on a round trip; no summary.csv) and `<name>_points.csv`. In `<name>_transforms` only the
  `<jpx stem>sNNNNNNNN.txt` files are written (others left alone). NeuroInfo's own files are never written over
  (_foreign_neuroinfo, refused even with overwrite): an .xml without EXPORT_MARK in its description, or a _transforms
  folder holding transform files that atlas_edit.is_ours does not know; each export's folder is added to
  atlas_saved_folders (ae._add_saved_folder) so a later export under that name may replace it after the page asks
  (the exists reply lists only what is there, one path per line). NeuroInfo links a data file to its
  transforms only by that folder name (nothing in the XML points at it); whether it loads them on open is untested. Markers (detect_session): kept cells are per marker, results[mid][sid] / result_params[mid][sid]; markers = [{id, name, color, symbol, params}], active = the one C's Keep and run fill (the run's own marker is run['marker']; the others' cells stay); a preview records its settings into the active marker's params; ops marker_add {params} / _select / _edit {name | color | symbol} / _delete (not the last; not while its run goes); names unique; symbols MARKER_SYMBOLS (NeuroInfo's own names, seen in the lab's XMLs: Cross, OpenCircle, Dot, Plus, OpenUpTriangle, ...), colours MARKER_COLORS in turn. Exports write every marker with cells: an XML <marker type=symbol color name> each, the CSV's first column = its name. results.json is {markers: {mid: {sid: cells}}}; detect_cells / detect_clear carry marker. Page: C's #dMarkSel + #dMarkAdd (adoptMarker: a newly active marker's params fill C and preview); D's #dMarkers rows (shown checkbox: hiddenMarkers, page-only; colour; symbol; name; count; delete), rebuilt only when a marker changes and not while one of its boxes has focus (a refused edit forces it); keptCells: marker -> Map(section -> cells); 2D draws each shown marker in its colour, the preview (yellow) instead of the active marker's; 3D one cloud per marker (markerPoints). Page side: `atlas_page/js/detect.js` (two panels: C "Cell detection" finds (channel, histogram, threshold, sizes, More settings, Preview, Keep, the run); D "Cells" (#cellsBox) reviews what is kept: totals (#dKeptStatus) and the selected section's (#dSecKept, from runCells), export, 3D dots, loaded .csv. Opening one folds the other (main.js cellsPanelToggled), so stepping through sections with D open runs no detection; fill is off while either is open; C's panel; Preview is a toggle:
  on, every section or setting change is previewed, the threshold slider at most 4 times a second; the threshold slider is square-root (position = sqrt of the place in its range: thrToSlider), the box beside it exact; the slider is labelled "Detection threshold", with the "Show brightness above surround" checkbox (dSignal) under it; Image size (full / half, #dSizes) sits in More settings, whose heading says "(half size on)" when it is (More settings is boxed); also there: "2D picture" radios (name d2d, channelOnly()): this channel at full resolution (the decoded tiles, with the histogram) or all channels as elsewhere in Step 6 (no tiles, histogram hidden, #d2dNote says why); black / white have no sliders: the histogram (#dLevels, just under the channel) is dragged, and its values sit in boxes under the lines (placeLevelValues; typed values apply); the channel picker (#dChanPick, colour swatches) sets the hidden #dChannel select and fires its change; a 3D click on no section changes nothing (only the 2D panel's ✕ deselects); the detail as tiles:
  the level matching the screen, TILE_KEEP kept (LRU), the whole-frame tile first, coarser tiles in hand drawn in place
  of missing ones with "Loading sharper image…", else "Loading…"; 2D cells; the round measuring cursor: view2d.js passes it wheel / pointer events first; 3D dots: the run's and loaded .csv cells as a density cloud (AdditiveBlending, opacity dotOpacity(bright) = 0.004 x 250^(k/100), size and brightness sliders #dDotStyle, localStorage atlas3d.detectDots; default 2 px, 60), the preview's solid yellow; 2D cell circles: true size but at least cellMinPx() = Dot size + 1 CSS px radius (default 3), so they show zoomed out; the Dot size slider redraws 2D too; loaded .csv sets also show in 2D, in their colours: addCsv draws the 3D dots at once, then placeOnSections (in the page, no server trip; state.section_z gives each section's z) puts each row on the section whose z is nearest its Experiment z, within half the smallest spacing, s = x/(px W), t = -y/(px H); others are unplaced, 3D only, and an alert says how many (300k rows: 3D 0.4 s, 2D +0.06 s); drawn last and over
  everything; any _points.csv loaded in the browser, grouped by marker).

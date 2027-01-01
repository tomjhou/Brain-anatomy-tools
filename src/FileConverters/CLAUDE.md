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
- .jpg/.jpeg/.png section images (2026-12-08) are single-section files like a .jp2 (`sp.is_plain_image`, `sp.is_single`; `ns.IMAGE_EXTENSIONS`
  are `renderable`; `ns.read_section_image` decodes every kind; a PNG's alpha is dropped). Pixel size: "pixel_um=" in a JPEG's comment or a
  PNG's "pixel_um" text chunk (the ABC browser's folder export writes them; `sp.image_header`), else 0 and step 1 asks (dpi is never used).
  Channels: red/green/blue, or one gray. A brightfield image (`ns.is_brightfield_picture`: light edge band) gets an inverted gray for
  detection (`sp.image_overview`) and is
  masked to its outline at render, like a Leica brightfield scan.
- .tif/.tiff section images (2026-12-14): `tiff_images.py` is the one place the assembler reads TIFFs (tifffile; ImageJ composites, OME, LAS X):
  `describe` (size, channels, colors, pixel size; ValueError for z / time stacks, several pictures, pixels not 8/16-bit), `read_image`, `reduced`
  (the 2500 px copy both step 1 and the aligner use: a 4 GB file on a share is read once, a channel at a time). Single-section files like a .jp2
  (`sp.is_tiff`, `ns.TIFF_EXTENSIONS`). LAS X's one-file-per-channel exports (`<name>--C0N.tif`) are ONE section, known by the first file
  (`first_of`, applied in `add_slides`); its channels are whatever such files are in the folder now (`channel_files`), so caches are keyed by
  `stamp` (all of them) and `render_section` refuses a channel count unlike the stack's. Pixel size: OME, ImageJ's unit, or per cm; never dots
  per inch. Bit depth and values are kept. TIFFs may each be in a folder of their own (`sec_1/Composite.tif`): the project's folder is then the
  one they are all in (`sp.tiff_home`), and `match_alignment` tells same-named images apart by path. A refused TIFF is taken off step 1's list.
- Half-resolution export (2026-12-14; Export settings, only for stacks in memory with no .czi: `ns.can_halve`): the encoder takes at most 4 GB
  per frame (`ns.ENCODE_LIMIT`; a 20x 4-channel composite is more), so `ns.half_resolution` makes a copy with pixel_um x 2, half the canvas and
  `source_reduction` 2; everything in um is unchanged. Wherever source pixels are read for such a stack they are the reduced image's
  (`render_section`, the aligner's previews' kx, ky). The JPX's alignment JSON has `source_reduction` (version 4); a section project keeps the
  alignment in full-resolution pixels (`ns.full_resolution` in `save_project_state`).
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
- Export fetches sources ahead from OneDrive (neuroinfo_stack.SourcePrefetcher, 2026-12-07). Source files of
  sections not yet started are read through in the background, `workers` sections ahead, on 2 threads, so their
  download overlaps the encoding of earlier sections. Without it a Leica project (about 1 GB of channel TIFFs per
  section) waited about 30 s per section to download. Only online-only files are fetched (attribute 0x400000,
  `_online_only`); it never pins files or changes OneDrive settings. Files come from section_source_files: a
  Leica image's plane-0 channel TIFFs, else source_path (a CZI shared by many sections is fetched once). render
  calls started(); the finally block calls close(). The log says "fetched ahead: ...". A failed read is ignored,
  because the render then reads the file itself and reports the error (xlef_viewer.read_plane_whole names
  OneDrive).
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
  on a row offers Open folder (open_enclosing_folder: Explorer with the file selected, Finder on macOS)
  and, where the caller passes on_rename (steps 1 and 4), Rename: section_project.rename_project renames the project file (its _project.json ending stays; not
  JPX stacks, whose companion files go by their name), changes the recent lists, and tells every window in sp.open_windows (project_renamed), so that the autosave
  of an open or hidden window does not bring the old file back. Another running copy of the program is not told. poll() reports an error in a "call"
  (status line + traceback to the crash log) instead of swallowing it, and calls queued from an except block bind their
  text first: `lambda: self.fail(f"...{e}")` ran after Python had deleted `e` (NameError, swallowed: a window stuck for good).
  Which transforms (both entry points): `find_transform_folders` lists every `*_transforms` folder beside the JPX (and one
  level down) holding this stack's section files, with their newest file's date; `transform_chooser.py` asks when there
  are 2+ (newest first, sortable headings, the folder used last time preselected and listed even if not found; Step 6's own
  `_edited_transforms` marked), and asks even for a single one (so Start from scratch is always offered; 2026-12-04), and browses when there are none.
- `atlas_slice.py`: the 2D view's atlas cut. Samples annotation_25 (labels = ABC parcellation indices, names at division /
  structure / substructure from the ABC's parcellation_to_parcellation_term_membership_*.csv) over a section's texture square
  through its current matrix. The "standard" atlas is Step 6's OWN copy (`ccf_download.py`, 2026-12-14: annotation_25 + the two
  name tables, ~3.7 MB, in %LOCALAPPDATA%\JhouLab\ccf_atlas, release layout kept; downloaded when first needed, checked against
  Allen's latest release weekly in the background; stdlib only), deliberately NOT the ABC browser's cache. /cut/<id>.png draws borders (optionally filled), /region names the point under the pointer.
  The page refetches the cut at most every 60 ms while matrices arrive (a throttle: a debounce never fires during a drag).
  2D modes (checkbox "Aligned to the atlas", the default): each section seen straight on, in its OWN plane's frame
  (view2d.js sectionFrame = atlas_edit.view_frame = atlas_slice.plane_frame of its one normal, recomputed at every draw:
  a cutting-angle change turns/stretches the atlas cut, never foreshortens the picture), u = left-right, v = ventral; the
  window is the shared `frame`'s `box` in scene.json (brain shell's extent, from the stack's mean normal; only the box is
  used). Each picture drawn by its 2D affine (atlas_slice.plane_affine), the cut sampled over the window ON the section's
  plane (window_matrix; the server's /cut?frame=atlas uses the section's own frame too). Moves/turns from the 2D view,
  the pivot sent to the page and Level's estimates are in view_frame(n); holding sections in place through a global
  change (_set_global etc.) uses the editor's fixed self.frame, before and after alike. Unchecked: the picture as in the JPX, the cut over its square. /cut sends the matrix it used in
  X-Cut-Matrix; the 3D borders are placed with it. Each mode keeps its zoom while stepping (Fit: the brain / all outlines).
  GPU cut (default once loaded): /labels.json + /labels.bin (atlas_slice.gpu_payload: the volume cropped to the brain, 5 MB
  gzip, cached on disk) become an R16UI 3D texture; a GLSL3 shader samples it per pixel (toAtlas: quad -> atlas um) and draws
  borders where the region code differs from the next screen pixel's (dFdx/dFdy), 1 px at any zoom. 2D: its own WebGL
  canvas (#cutGL) over the picture's canvas, full 25 um volume; 3D borders: a 50 um copy (stepv 2) in the main renderer.
  Hover names are read from the volume in the page. Without WebGL2 or the volume, the server's PNG cuts (/cut) are used.
  Three r160 GLSL3: declare `out`/`in` and the fragment output yourself (no gl_FragColor / varying).
- `atlas_edit.py`: editing NeuroInfo's registration from the page (POST /edit -> StackInAtlas.edit -> RegistrationEditor).
  Only the ITK transforms change, never the JPX; saved to a NEW folder `<stack>_edited_transforms` beside the JPX (NeuroInfo's
  folders are never written), remembered as the stack's transforms. Page: Save as… dialog (name; `_transforms` added, so
  find_transform_folders finds it; op save_check as typed, then save {name, replace}); folders Step 6 saved are listed in settings
  `atlas_saved_folders` (`atlas_edit.is_ours`: may be replaced, shown as "Step 6 (your edits)" in the chooser); others refused. Shared: altitude/azimuth (vx = sin(-alt/2)), scale x/y,
  AP shift and spacing (both written into each section's t_z; the middle section keeps its place). Per section: in-plane
  rotation about its outline centre, shift solved from a move in the 2D frame. Anchors (stage 1 of the anchor mode): sections
  marked ★ Anchor (2D bar, or stage B; "Anchors hold position when changing cutting angle" there too (a scale change always holds them); "Interpolate between anchors" was removed: it
  erased leveling and hand adjustments) set a straight-line baseline of each
  section's (rotation, pivot shift q); moving an anchor carries the sections up to the next anchors along (offsets kept,
  never stored: file minus baseline); the anchors are re-placed in the 2D frame after a scale change, and with "anchors hold" an angle change;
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
  "scale"; pointer-events off so the row's tooltip shows). The box (editor.same_scale, same_angle likewise: in the state
  and the undo snapshots; not saved) is unchecked by itself whenever a factor is not 1; checking it then asks, and op
  anchors_same_scale {on} makes the global the anchors' average and every factor 1. "Move all anchors along AP"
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
  exactly), Apply = one undo step. Sections with frame previews / not renderable are passed as `fixed`.
  Both levelings measure a section as repaired in Step 4: moved pieces where they are now, deleted ones left out
  (atlas_view3d.room_for_pieces, then pieces_on_texture; a section deleted whole is left out). The preview is
  Aligner.level_preview {frame: row}, drawn through Aligner.shown(sec) (picture, outline, pivot cross only). Closing
  the window (or quitting the aligner) with an estimate not applied asks: Apply / close without / stay.
  Step 4 pieces (`step4_pieces.py`, the Pieces box under Current section): `ns.Piece` = outline in source um + its own
  turn/move in stack um about its pivot_src, after the section's placement (Section.piece_effective / piece_points), or
  hidden. `ns.place_pieces` blanks moved/hidden pieces where the section has them and warps each moved one from the source
  into its box (out = canvas, a view, or any out_to_canvas; src_to_image for previews; optional alpha): used by
  render_section (export), Aligner.warp_display (draw_into), and atlas_view3d.pieces_on_texture (Step 6 from source
  previews; frames already have them). Step 6's outline = ns.union_outline of the section's and moved pieces' outlines
  (atlas_view3d.outline_polys). Saved in stack_json (version 3 only with pieces; `pieces`, `pieces_changed_at`), carried
  by section_project.build_stack's matched sections; Section.dirty includes pieces_dirty. Undo step ("pieces", frame,
  [Piece copies]). Step 6: atlas_view3d.pieces_out_of_date compares pieces_changed_at with each section's transform file
  and the folder's _points.csv dates -> GET /transforms and the 'transforms' event carry `pieces` -> #piecesNote and red
  slider ticks (scene3d.setStaleSections); StackInAtlas._refresh re-sends a section's picture 0.4 s after its pieces change.
  Split outline (2026-12-30; outline_split.py, geometry only; PiecesTool.split_outline): one outline around two things cut in two, the
  parts Pieces (both, Edit pieces on or off; what older splits left is made one by a click, PiecesTool.rest_clicked): at the narrowest point (length across / sqrt of the smaller part's area; refused above MAX_RATIO), or
  through the pair of lines selected (Aligner.cut_lines: two clicked, sel_lines, or two runs from a dragged box). case_points stays
  the one whole outline (saved, edited, masks a .czi; saved_points locates its source box: never shrink it); what is shown,
  leveled with and sent to Step 6 is Section.rest_points (without pieces moved or hidden). Delete tissue = Piece.hidden,
  Unsplit = the piece removed; the Delete key hides (it used to remove the piece).
  A merge's bridge is two edges on each other (76 in G5): a click selects both (outline_split.same_line).
  With Edit pieces off (user: remove part of the outline without touching pixels) the parts are pieces too (PiecesTool.parts: each piece in
  the outline, and REST, what is in none), drawn where they are, each selected, edited (Aligner.edited_points / set_edited_points; case_points
  = the parts joined, outline_split.join: along shared cuts, else by a bridge of no width), split again or taken out (remove_part). A split
  is never only a view: that lost it whenever something else was done (user, three times on 2026-12-30). "pieces" undo steps hold case_points too.
  Redo: do_undo keeps the opposite of each step it applies (Aligner.opposite); valid while undo's newest step is redo_mark.
  Redraw outline... (2026-12-31; step4_redraw.py, Aligner.redraw_window): the current section's outline found again with a threshold of its
  own, traced on the aligner's preview (up to 4x finer than step 2's overview, its brightness fitted to that one's so the threshold numbers
  agree; the overview itself if the fit fails) with up to 600 points (step 2: 80); settings start as the slide's; only its scene (.czi) or the whole image, with
  the other sections' outlines blanked. Regions on the present outline are taken, a click on the picture toggles one; Apply = one undo step
  (outline, or pieces too, asked first). A threshold in step 2 replaces the outlines of the whole slide, and resets step 3's order.
  Autosave (2026-12-30): the project file is made on the Tk thread but written by a thread (section_project.FileWrite, one write, in order);
  every other save, load, rename waits for it. Written by json.dump on the Tk thread (~130 small writes), 1 MB froze Step 4 for most of a
  minute while the server was busy. Never write to a project's folder from a timer on the Tk thread.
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
  A 3D click outside the brain's surface (scene3d outsideBrain) only hides the selected section's highlight (highlightOn),
  until any select() or a press on the section in 2D; it never deselects, which would close the 2D view (that was removed: it happened by accident).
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
  Distance between sections changed after Step 6 work (aligner Tools > "Change the distance between sections...",
  atlas_step5.change_spacing(app, new=None), or the distance field for a stack that is a JPX: typing changes nothing
  (on_spacing), Enter / FocusOut calls commit_spacing -> change_spacing(app, new), which asks with a warning icon, default
  No, "MODIFIED IN PLACE" up front; refused or canceled, the field shows the old value again): the
  JPX is patched in place (jpx_spacing_patches + patch_jpx: every xmp:SizeZ and our aligner JSON's "z_spacing_um",
  same-length strings, old bytes backed up to CACHE_DIR/respace_backup_*.json; refused for a JPX without our aligner JSON
  or with a <stem>.xml beside it), the project's z_spacing_um set, and respace_step6_work(jpx, old, new) keeps every
  section in place in the atlas: Rz turns about the stack axis, so only e_z + t_z counts; section n's z moves by
  dn = -(new - old)(n - 1), t_z -> t_z - dn in each Step 6 folder (step6_work_of: NeuroInfo's are listed, not changed);
  autosaves the same for sections' shift and tz0, spacing setting + (new - old); scratch-based ones t_z - (dn - d_middle)
  (the scratch centre is the middle section's z). An export over a JPX with another SizeZ (export_old_spacing, read before
  the export) calls respace_step6_work too. Checked on a made-up stack: atlas moves < 1e-11 um, only the 20 value bytes change.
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
  The aligner's Auto1 / Auto2 / first-picture levels (1st / 99.7th percentile) count only each section's tissue
  (tissue_mask, cached in level_hist per picture + outline): inside its outline (outline_mask), else the tissue found in
  the preview (step4_pieces.found_tissue: channels scaled by their own percentiles, Otsu, refused below MIN_SEPARATION 0.75
  (sections 0.84-0.94, blank noise ~0.65) or outside 5-98 % cover; holes filled), else every non-empty pixel: a Leica
  scan's slide background is never 0. Full and the sliders' top = max_level from the bits the pictures use
  (update_level_top: brightest value so far / 1.1, no more than the stack's bit depth): 4095 for 12-bit in 16 bits.
  Step 6's channel Auto (atlas_step5.auto_levels) stays on non-empty pixels on purpose (user, 2026-12-06: adjusts by hand
  there); Step 6's Channels window always opens at the start (not remembered).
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
  depth, through the section's own frame, sectionFrame), horizontal at the frame box's middle.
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
  3D anchor arrows: scene3d placeAnchorArrows (orange Lambert, lit by a camera light; only they use lit materials),
  their tips ARROW.gap above the brain's top in the section's plane or the tissue's, whichever is higher (shownEdge: the picture's
  alpha, as a read-only JPX has no outlines).
  Each arrow group holds an invisible hit cylinder (userData.arrowHit, radius 2.2 x headR) so a click on the arrow
  selects its section; pointerup raycasts the arrows before the sections. An empty 3D click selects nothing.
  Hover (pointermove, no button down, once a frame): pickHere (the same pick as a click: arrow first, else the nearest
  shown section where it is not see-through) gives the section a click would select; it gets setHoverSection's look (the
  one B's anchor rows use), its arrow (an anchor) arrowHoverMaterial, and the cursor a hand; pointerleave clears.
  Stop-glide: a left pointerdown within 120 ms of an OrbitControls 'change' (and not mid-drag) calls stopGlide, which
  zeroes the damping momentum (an undamped controls.update, camera restored) and skips that click's selection.
  Redo: atlas_edit keeps a redo stack (undo pushes the state to it, redo back; any new undo step clears it; state
  can_redo). The page's Undo/Redo interleave the sections' edits with Level's hand adjustments: edit.js redoKinds
  remembers which kind each Undo took back, level.js keeps tweakRedo; a new edit of either kind forgets all redo.
  Undo/Redo show what they change (2026-12-29): edit.js runSteps selects the section the step is on if another is on show, waits
  LOOK_MS with #stepNote ("Undoing: move of section 3..."; any click or key ends the wait), then does it. Each snapshot's LAST item
  is the step (section number or None = all sections, words: atlas_edit._step_of; carried between undo and redo), state
  next_undo / next_redo ({number, id, what, how}; id null = no jump; how = by how much, atlas_edit._amount: the
  buttons' tips say both, edit.js stepTips). Same for Level (level.js nextLevelTweak) and cells (detect_session
  cell_next). A new kind of edit needs its words in STEP_WORDS / STEP_WORDS_ALL.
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
  Every close asks through atlas_step5.ok_to_leave_edits (save / discard / cancel; no Keep for later: dropped 2026-12-30), the aligner's
  and the loader's quit too, as the LAST question; Load transforms (load_other_transforms) as well, once the new ones are read. Its save dialog (save_as_from_window) copies the page's #saveDlg: change both.
  Opening leveling with no estimate: POST /level/blank makes rows of zeros (blank: True, own_* None) so sections can be levelled
  by hand and applied without estimating (also again after an Apply while it is open). Estimate {"keep": true} keeps the
  tweaked rows as they are; a stopped/failed estimate puts back what there was. Page lost (SSE error > 1.5 s): main.js
  greys everything out under #disconnected and swallows input until the news reconnects. Two pages of one Step 6 ("Open in new
  browser tab"): tabs.js, BroadcastChannel 'step6-page' (per origin = per Step 6 port); the newest says "in-use" on start
  and older ones pause under #otherTab (preview off via detect.stopPreview, keydown swallowed in capture), "Use this tab
  instead" takes over and pauses the other. Cell editing (C or D open: state.cellsMode): edit.startEditDrag refuses, so
  the section never moves and a drag off a cell pans; #secEdit / #anchorGroup hidden and the badge off; opening C or D
  folds B and closes leveling, opening B or Level folds C and D. detect.js: hover (cellAt: nearest middle within the
  drawn circle, at least 6 px) drawn brighter ('lighter'), click selects (filled at 45% in its colour inside a white
  ring), Shift-click toggles, a left press on no cell (or Alt-press anywhere) drags a dashed rectangle (rubber, drawn in screen px by drawRubber) and selectInRect selects the editable cells whose middles are inside (Shift adds; a press hardly moved clears instead), cursor crosshair; right- or Ctrl-drag pans; drag on a cell moves every selected cell (page copy moved live, one cell_edit "move" per marker on
  release), Delete / Backspace deletes, Esc or a click on no cell unselects; only shown markers' kept cells, not the
  preview's or loaded 3D-only sets. Server: detect_session.cell_edit (kind move / delete / undo / redo; "count" must
  match or it is refused; a run going refuses), stacks cell_undo / cell_redo (state cell_undo / cell_redo counts), an
  entry forgotten when its marker's section's cells are replaced (Keep, a run, import, marker delete); broadcast
  detect_cells with "edit" (a move keeps the page's selection, anything else clears it). Undo / Redo buttons and
  Ctrl+Z / Ctrl+Y go to state.cellEdits while cellsMode (edit.showUndo swaps titles and enabled states; 'celledits'
  event after each detect state). A moved cell keeps its strength, size and channels as found. G4: 16 s, re-estimate after Apply ~0. Preview (on by
  default): view2d.displayTransform = level.previewTransform (turn about the result's frame pivot, du) composed with
  pictureTransform, for the picture, previous overlay and detect tiles/cells only (the cut and hover keep pictureTransform);
  skipped for sections that are anchors now. While the preview shows a non-anchor section, 2D drags adjust its row
  (deg += turn about the shown centre pivot+(du,dv); du/dv += pan) instead of the section: /edit op level_tweak stores it
  (no editor change, no version bump), the page's Undo interleaves tweaks with section edits by state.undo_count. Undo per gesture; autosave in the picture
  cache (atlas_edits_<key>.json), offered back on the next opening. Page: drag = move, Shift-drag = turn, Ctrl/right = pan
  (in both 2D views; Atlas aligned to images: the picture is still and the atlas follows the pointer, the section going the
  opposite way in the atlas: view2d.sectionMotion; Level's estimate is adjusted in the atlas-aligned one only); state requests are merged so stepping fast does not queue them.
- Load transforms… (page, beside Save): POST /transforms/load -> `sia.on_load_transforms` (set by both hosts) ->
  `atlas_step5.load_other_transforms` on the Tk thread: find folders (worker), `choose_transform_folder`
  (comes to the front), read (worker), `StackInAtlas.use_registration(reg, folder)`: new reg + frame, fresh editor (a dirty
  one's edits autosaved first; the page confirms), matrices sent, then {"kind": "transforms", folder, frame} (page: planeFrame,
  cut, state). Pictures are not re-read. `registration_listeners`: DetectionSession re-places its cells (its `reg` is a
  property of sia's). GET /transforms -> {available, folder, path}.
- Cells when sections move (2026-12-29): in Step 6 they follow: the page places the 3D dots by each section's own matrix
  (detect.js placesOf, cellsFollow on 'matrices'), and exports work out atlas places afresh from one copy of the
  registration (_export_groups(reg)); results' own "atlas" may be old, don't export it. saved_places / moved_since_saved:
  the exported file is out of date (told on the page, and asked about on closing). A change in Step 4 redraws the
  frames, so cells do not fit: export_dialog asks (atlas_step5.cells_outdated_by_export).
- `cell_detect.py`: cell detection, no interface (also a command line for one frame). One channel; signal = channel
  smoothed (smooth_um) minus a rolling-ball background (morphological opening, background_um wide; a plain blur made the
  rims of dark holes into "cells"; fill_um > 0, default 0: dark gaps narrower than it closed first, for the background only, as
  a subtracted channel's dark vessels otherwise make the tissue between them bright patches, 2027-01-01;
  signal_image's `filled` keeps the level filled to, which the 2D view draws over the channel's picture in stripes: show=fill tiles, detect.js drawStriped;
  until a section's tiles come, its small picture in the searched channel stands in (small_png, detect.js smallPicture); the black outside an outline (_blank) is left out of the blurs,
  or rows of cells appear along the edge); brightness peaks (find_peaks: maxima of the signal smoothed to min_um/4, at least
  min_um/2 apart); basins are made for base_um(min_um) = min(BASE_MIN_UM = 5, min_um) and, for a larger min_um, each base
  peak's pixels go to the nearest min_um peak (regroup, nearest_peak: exact, numpy grid; basins_for; preview and run
  alike, so a smallest-diameter change costs a find_peaks + regroup, ~2 s, not a prepare; checked 2026-12-06 against
  per-size basins: within 1 % at 6 um, at 8-10 um differing only in how process tangles are cut). Detection mode
  (Params.mode; Step 6's Detection mode select, detect.js MODES, which also sets the diameters): nuclear (7-20 um) and
  both (15-30 um) need a cell's pixels connected above the threshold, cytoplasmic (9-30 um) does not.
  Params.min_peak (0: off): a cell's brightest pixel must reach it; the preview sends the ones it drops as `dim` (grey). Zoomed in, the 2D view
  outlines the preview's cells along their pixels instead of circles (outlines, detect.js drawOutlines). While C is open the other markers are hidden, unless its "Show other markers" is ticked
  (detect.js isHidden; hiddenMarkers, what the user hid, alone decides "Export shown markers"). Connected:
  unit_edges gives each pair of touching base units its saddle (the most of min(signal) over touching pixel pairs: they
  touch above t iff saddle > t), merge_tree joins units within a regrouped group brightest-link-first (Kruskal; binary
  lifting tables), and cells_at takes each unit's highest tree ancestor above the threshold as its cell (_units_at), so a
  group's pieces apart below the threshold are cells of their own, each judged by size (2026-12-06, Sox83A: 1-3 % fewer
  cells at 8-20 um, the dropped ones specks merged across gaps); every pixel above a
  floor belongs to the peak its steepest uphill path reaches (prepare_basins:
  8-neighbour argmax + pointer jumping, unkept maxima to the nearest peak by a labelled distance transform), so touching
  cells part along their valley (dense CTB regions are touching cells); a cell = a peak's pixels above `threshold`
  (cells_at: bincount over the pixels, milliseconds), size gate min_um..max_um (equivalent diameter); strength = its
  brightest pixel. A run's find_cells = prepare_basins at floor = threshold + cells_at, so a preview prepared with a lower
  floor gives exactly a run's cells.
  Works in strips (STRIP_ROWS + margins) so a full-size G3 frame (15780 x 11488 x 3, 1.1 GB) fits. Frames are read whole
  (read_payload): over the network one large read is quicker, and partial reads were starved of Python by the finders.
  Checked on G3 section 131 against NeuroInfo's CTB / GFP detections (matched within 8 um): 93/125 CTB and 49/58 GFP
  found at threshold 5000 in EGFP (the earlier blob-and-split method: 75 and 42; it dropped bright regions over 300 um); NeuroInfo's positions map to the frame exactly (frame px = experiment um / 0.65, y negated).
- 2D pixel mode (tiles.js PIXEL_ZOOM = 16, as the xlef viewer): from 16 device px per picture pixel, tiles (and the
  section's own picture when there are no frame tiles) are drawn unsmoothed, and drawPixelGrid draws #484848 lines on the
  finest picture's pixel edges (detection tiles: pv.dims; else finestPicture = frame or section picture), clipped to the outline.
  The wheel stops zooming in at MAX_PIXEL_ZOOM = 32 (view2d's wheel handler, on finestPicture).
- `frame_tiles.py`: the normal 2D view sharpens as it zooms (where Step 6 shows the JPX's frames: see detect_session). GET /frame/info, GET
  /frame/tile?id&level&x&y: TILE px tiles of the JPX frame, all channels through sia.colorize (exactly the section
  picture's colours), alpha where the frame is non-zero; 202 while the frame is read (one reader thread, newest request
  first), then event frame_ready (the page re-asks its waiting tiles). Levels >= 2 from the frame read at quarter size
  (a partial read), 0-1 from the full frame (whole read); QUARTER_KEEP / FULL_KEEP frames kept, PNGs in TILE_CACHE. The
  page (atlas_page/js/tiles.js, shared with detection's tiles) asks only below the level of the section's own picture
  (log2(frame width / picture width)), drawing the picture underneath meanwhile ("Loading sharper image…").
- Step 6 "Set distance between sections" (stage B; atlas_step5.attach_respace, GET/POST /spacing; edit.js #respaceDlg): rewrites
  the JPX's distance in place while Step 6 is open (only a JPX exported here, no NeuroInfo .xml beside it), offering the
  average as placed now (RegistrationEditor.average_spacing: first-to-last section z + t_z) or a typed value. Every section
  stays put: patch_jpx, respace_step6_work (saved folders + unsaved-edit files), RegistrationEditor.respace (live: t_z,
  original, undo/redo, pivots; the spacing SETTING is kept and the change folded into tz0/anchor_depth; from scratch, c and f
  move by D(middle) as a reopened scratch would), then the aligner's field + project on the Tk thread. Exports with no
  distance write 0 (padded: SPACING_ROOM) so it can be patched in later; Step 6 asking for a missing one writes it too
  (record_spacing).
- `atlas_page/js/sagittal.js` (2026-12-30; Horizontal 2027-01-01): A's "2D view: Coronal | Sagittal | Horizontal" (state.ribbons: null, 'sagittal'
  or 'horizontal'; body.ribbons). One code for both, KINDS holding what differs; each keeps its own cut and zoom. Horizontal: cut at one
  atlas y (labelled DV, the atlas's own), x across, z down (anterior up), ribbons lying across the view, within each down is y. The rest
  is as for Sagittal (read "the cut" for the axis cut; ribbon_tiles.py serves both, its bands being wide and low here): Sagittal draws,
  on its own canvas (#sag, over #cut, under #cutGL), a ribbon of EVERY section (not A's interval: that thins the 3D only) at
  its place along AP: across the view is atlas z, down it y, but WITHIN a ribbon across is atlas x (left-right, 1:1), its
  middle line being the cut; atlas borders are the true sagittal plane's (gpucut.drawGpuPlane), so they fit a ribbon only at
  that line. Width: #sagWidth, a share of the median section spacing (a missing section stays a wide gap). No blending between
  sections (user's choice). #sagSlider replaces #secSlider (25 um steps, labelled from detect_session's MIDLINE_UM); arrows /
  PgUp / PgDn / the bar's ◄ ► move the cut; a click on a ribbon selects its section; view only (nothing is edited). C or
  leveling opened go back to Coronal; D stays open (which markers show; its Add goes back to Coronal). The shown markers' kept cells
  are drawn in the ribbons (detect.js drawRibbonCells, 2027-01-01): those whose middles are in the strip, dots until the symbols are
  large enough; every cell is looked at each time (300 000: about 5 ms), so nothing is sorted or cached. Drawn from the 3D view's pictures (TEXTURE_MAX_PX); zoomed in, `ribbons.js` + `ribbon_tiles.py` add
  the JPX's own frames (only where frame_tiles runs): the page posts the bands in view at the screen's level once it rests, zoomed in 1.8x or more
  (/ribbon/want, those with nothing sharp yet first, then middle first, replacing the list before), the server decodes 3 frames at a time, keeps a band around the cut
  (MARGIN_UM; at most 6 GB in all, or a quarter of the free memory) and says ribbon_ready; Step 5's JPX has no packet index, so each frame is read whole; a band is shrunk from a finer one in hand where
  that reaches far enough (_finer). Of each frame read a small whole copy (level 4) stays too, and the zoomed-out view is
  drawn from those in hand (it asks for none, as that would read the whole JPX: sections never zoomed into stay soft). Slow
  bands are noted in %LOCALAPPDATA%/JhouLab/ribbon_timing.log (waited / read / decoded). Borders need WebGL2;
  cells are not drawn on the ribbons.
- `atlas_page/js/floatwin.js` (2026-12-07): floatWin({win, head, btn, close, key, defaultOpen, corner, shownWith}), a
  shared floating window over the 2D view (drag by its title; open state and place kept in localStorage key+'Open' /
  key+'Pos'). poswin.js makes two: Position (below) and Atlas (#atlasWin, open by default). Until dragged, they sit along the top of the 2D view:
  Atlas at the left, Position just right of it (floatWin's `after`). Atlas holds #level, #cutOp, #fill ("Fill
  regions", under Opacity), and two radios: #aligned "Images aligned to atlas"
  (what view2d.aligned() reads) / #alignAtlas "Atlas aligned to images". These replace the toolbar's Atlas fieldset
  and its "Aligned to the atlas" checkbox. #gpuWarn stays in the toolbar, beside the Atlas button.
- `atlas_page/js/poswin.js` (2026-12-07): the selected section's Rotation / Shift boxes and Reset are in a floating
  "Position" window (#posWin, styled like #chanWin), not the 2D toolbar, which keeps only the #posBtn button in
  #secEdit. The boxes keep their ids and are still wired in edit.js. The window shows only while #secEdit is shown
  (a MutationObserver on its hidden attribute). Open state and place are kept in localStorage atlas3d.posWinOpen /
  atlas3d.posWinPos; it is closed by default. It also holds #secOffset ("Off the anchors' line by ...", hidden when empty),
  moved from the toolbar's #anchorGroup.
- `channel_levels.py` + `atlas_page/js/channels.js`: Step 6's own channel display (2D toolbar "Channels…": a floating
  window, moved to <body> and position:fixed so it can be dragged over the 3D view too; starts at the 2D view's top right,
  hidden with the 2D panel (body:not(.split)); see-through until hovered; place/open in localStorage atlas3d.chanWin*).
  When cell detection (#detectBox) is opened with exactly one channel shown here (channels.soleShownChannel),
  detection switches to that channel before its preview starts (user, 2026-12-07). Otherwise it keeps its own
  remembered channel.
  The button has a fold-style triangle (▶ closed, ▼ open). Per channel: shown (checkbox first; EVERY channel starts
  shown, the remembered shown flags are ignored) + colour (click the circle: #chanPick, 8 preset swatches + "Other…" =
  <input type=color>, which re-colours the sections only once its dot rests OTHER_SETTLE_MS or the picker closes; Step 6 only, kept per JPX under step6_colors; stack.channel_info, which the export writes, is untouched;
  Reset restores levels AND colours) + black/white levels, ONE set for all sections, for every colour picture (3D textures, 2D picture,
  frame tiles). Kept per JPX in the settings file (SETTINGS_KEY step6_levels), separate from Step 4's on purpose (user,
  2026-12-05): Step 4's levels (or, standalone, the aligner's remembered ones / auto_levels) are only the default (Reset).
  ChannelLevels(sia, default) sets sia.colorize (and sia.channel_levels; atlas_step5._build then keeps it). A change
  (POST /channels set | auto | reset) re-colours: frame_tiles' PNG cache cleared and its key carries the page's `g`
  (= gen, broadcast as {"kind": "levels"}; tiles.js setFramesGen), and every sent section is made again (sia.add), the one
  in 2D first, one pass at a time, a newer gen stopping the older. GET /channels/hist?id: 128-bin histograms of that
  section's preview. Greyed while the 2D view shows C's picture (detect.showsOwnPicture: preview on, one channel or above surround), which has
  its own levels, in C; not with C's preview off or its "All channels" chosen (then these colour the 2D picture).
  Sections scanned with different exposures (2026-12-30): the levels are in a reference section's units; each section is coloured by
  sia.colorize_of(frame) (textures, tiles), which turns them into its own by the black / white levels saved in its .xlif
  (leica_images.saved_levels -> section_scales; a white level cut short at the slider's end: the recorded exposures' ratio).
  Histogram and Auto are turned to the reference's units. #chanMatch turns it off (step6_match_sections; shown only
  if they differ). Display only: Step 4's pictures, the JPX's pixels and cell detection's one threshold do NOT make up for exposure.
- `detect_session.py`: the page's cell detection (start window's Step 6 only: it searches the JPX's own frames).
  It runs where Step 6 shows the JPX's own frames: the start window's Step 6, and Step 6 opened from Step 4 when the
  stack is a JPX exported (or opened) and not changed since (atlas_step5._frames_as_exported: then _build_frames reads
  the frames as the standalone load does, instead of _build's source previews, and no _check_rebuild timer). There
  frames_stale(app, stack) = {all: reordered / deleted / pixel size relabelled / another stack, sections: numbers of
  sections dirty in Step 4} is told in state()["stale"] (after_redraw re-tells it when it changes): preview of a stale
  section and run while any is stale are refused (stale_error), C shows #dStale and greys Find; cells found stay.
  Export dialogs from there: _ask_save_in_aligner (Step 4's window). Step 4's window is minimized once Step 6 is open (atlas_step5._minimize_aligner, end of _with_folder and when shown again; user 2026-12-06: it can't close, Step 6 runs in it); its dialogs bring it up while they ask (the Save dialog minimizes it again after), and the page's Close restores it (_restore_aligner). close_atlas_view calls close() on the detector and
  frame_tiles (frees the decoded frames, ends their threads): opened and closed repeatedly from Step 4.
  #cellsBusy (banner mid 3D view, a line per job: progress.js say / unsay; saving, exporting, the run, loading transforms; critical progress must be there, not only in the side panel: user 2027-01-01). "Drawing cells…": detect.js cellsBusy(fn), counted, around reloadRunCells, the folder's
  cells load and placeOnSections.
  D has one Export… (#dSave): #exportDlg picks ".xml for NeuroInfo + .csv" (op export_xml, which writes the csv too) or
  ".csv only" (op export); last choice in localStorage atlas3d.exportKind (default the .xml).
  Save against Export (user, 2027-01-01): Save as… writes the whole set, `<name>_transforms` + `<name>_points.csv` (every marker, hidden
  too) + `<name>_detection_settings.json` (names as typed, colours, symbols), which opens again together (folder_cells). Editor.save ->
  detect_session save_check / save_prepare (refuses before anything is written) / save_write. Export is for other programs; only an .xml
  export of every marker counts as saved (_in_set, editor.mark_saved), a .csv or some markers don't. DetectionSession.unsaved: differs
  from the set (the page's status, #alignStatus); .unexported: closing would lose it (not for cells of a loaded .csv); .homes: sets
  loaded or written here (a save over another set's cells, or with none left, warns with the count; cells never loaded here are kept).
  Closing asks once for transforms and cells: atlas_step5.ok_to_leave_edits; ok_to_stop_detection asks only about a run, or settings tuned by hand and not used by a run or Keep since (detect_session.tuned_unused) (and, for
  Step 4's export, cells). When the JPX's canvas, distance or name changes, the set's cells go along (_refit_points, rename_step6_work).
  Routes on `view.routes` (POST /detect ops state/preview/run/cancel/export; GET /detect/tile?id&gen&channel&level&x&y:
  a TILE (512) px tile of the previewed channel at level L = frame shrunk 2**L, PNG, kept in TILE_CACHE; `gen` names
  the decoded frame; optional &lo&hi = the page's own black / white levels, else the section's automatic ones; GET
  /detect/results.json; POST op histogram {id, gen, channel, show: picture | signal} -> {range, counts[HIST_BINS],
  auto}: the tissue's brightness for the panel's black / white sliders (detect.js showLevels: shown with the detail
  tiles only; levels kept per channel and per picture / signal in localStorage atlas3d.detectLevels, for every section,
  until Auto; while new-level tiles come, the last complete layer is drawn under them: drawTileLayer ask:false)), events detect / detect_cells / detect_clear. Preview keeps the decoded
  frame, signal, peaks and their pixels (prepare_basins with floor = the signal FLOOR_TISSUE_PCT = 10 % (the 90th percentile) of the tissue's
  pixels pass (levels.prepare_floor, from the measuring step's sample), or the threshold if lower. The page's threshold
  (slider, box, histogram line) stops at that level for the selected section (detect.js lowestThreshold; More settings
  "Allow thresholds below the 90th percentile", localStorage atlas3d.detectAllowLow, lets it go lower; its label and tip are set in show() from state floor_pct, min_threshold and pic_bits); a lower threshold
  prepares again. Allowed lower, the limit is the lowest of: the level LOW_TISSUE_PCT = 25 % of the tissue pass (levels.low_floor; with
  dark gaps filled both levels are often under 1000, 2027-01-01) and MIN_THRESHOLD_16BIT = 1000 (min_threshold), scaled to the bits the pictures use (the JPX's bit depth, or fewer
  once a decoded frame's brightest value shows them, with PEAK_SLACK for lossy overshoot: Leica's 12-bit values in 16 bits
  -> 62; peak_seen; a preview's threshold is held to it only after its frame is decoded, and the page raises a saved one only
  once min_known, so a 12-bit stack's low saved threshold is not lost to the 16-bit floor at load). The session itself only enforces
  hard_min (HARD_MIN_16BIT = 50, scaled likewise), as does the page on a saved threshold: a threshold or size change is then milliseconds (the page sends the slider up to 10 times a
  second; its status shows "Finding…" only after 0.3 s). Outdated work stops: prepare_basins(should_stop=) raises
  Stopped when a newer request waits, an outdated answer is not sent, and the page drops answers whose `params` are not
  its current ones (and states older than one it has shown: each state carries seq + boot, as a request's "busy" reply can
  arrive after the worker's own "done") and redraws once per frame; the run is detect_pool.FindPool's helper processes, a whole section each
  (pool_size: cores // 2, and memory), same cells as in threads; frozen .exe, little memory or a dead helper: _run_here's read -> decode ->
  FINDERS find threads. Kept cells: `results` + `result_params` (id -> Params.as_dict). op keep (no longer a button in Step 6, since 2026-12-06) stores
  the preview's cells as shown (pv cells_p, cells_at with img for channel means, atlas). A run keeps the sections whose
  result_params equal its own and finds only the rest (run.reused; detect_clear carries `keep`); sections kept with other
  settings are dropped. The page warns when kept sections mix settings (results.by_params, #dMixed). Caches: `frames`
  (FRAME_KEYS of pv per (id, skip), no count limit: oldest dropped while ns.available_memory() < 2 frames + reserve,
  reserve = max(FRAME_CACHE_RESERVE_MIN 4 GB, FRAME_CACHE_RESERVE 10% of ns.total_memory()); FRAME_CACHE_UNKNOWN = 4
  sections when memory cannot be told; cleared when a run starts) makes a return to a recent section skip read/decode (0.3 s vs 4 s,
  sox half size); `cell_cache` ((id, _pkey) -> cells, CELL_CACHE_MAX) plus kept results are broadcast at once on a
  preview with the same settings. gen / sig_gen come from gen_count (never reused: a restored section brings its own
  back), and server tile keys include the id. Export = NeuroInfo's _points.csv exactly (the Export dialog's #exportSummary checkbox, localStorage atlas3d.exportSummary, adds <name>_summary.csv: detect_session.summary_csv, NeuroInfo's Map Experiment to Atlas layout checked on G3's CTB files: Outside, then the ontology's regions the atlas has plus their ancestors in graph order, left then right, counts rolled up to parents, strength / channels means, commas in names -> '/'; with G3's own per-cell regions every value matched but ~30 midline cells: NeuroInfo's midline is ~5695.2 um, ours MIDLINE_UM 5700; rename_set also takes _summary.csv and _output.xml) (two header rows, CRLF,
  latin-1; experiment um, strength = peak signal, every channel's mean, atlas um, region at the ABC substructure (its
  "-unassigned" ones as their structure), Allen id from an ontology*.csv beside the CCF browser's atlas, hemisphere left
  when atlas x > 5700). No name box: each Export button posts op export_ask, the server calls `ask_save` (set by atlas_step5's Step 6 window: ask_save_from_page, a Tk asksaveasfilename on the Tk thread via put('call'), the window deiconified/topmost while it asks and iconified again; the server thread waits) with `export_folder` (beside the JPX, then the last folder chosen) and `last_export[kind]` (else '<stem> cells_points.csv' / '<stem> cells.xml'); then op export / export_xml with the full `path` and confirmed (the dialog asked about the chosen file itself: overwrite if it exists; the XML's other two still asked about on the page). Before writing anything, `_check_not_open` renames each existing target to `.probe` and back (Windows: a file another program has open, e.g. the .xml NeuroInfo has loaded, can't be renamed or replaced: WinError 5 "Access is denied") and opens it r+b; a refusal says which file and to close it in NeuroInfo, nothing written. `_write_replacing` writes `.partial` then os.replace, deleting the .partial if that fails.
  Cells that came with the transforms folder (2026-12-04): state `folder_cells` = transform_chooser.points_file_of(sia.transforms_folder) ({name, path, size, too_big > 600 MB}, looked at once per folder) until handled (`folder_cells_done`, survives a page reload); GET /detect/folder_cells.csv serves it. Page `folderCells()` (end of startDetect, and after a 'transforms' event's reloadRunCells) loads it via addCsv(..., {folder, replaceAll}) → import with replace_all (every marker, its cells and the cell undo stacks go) and folder (marks handled; saved_to = the csv, saved_loaded true: "As loaded from:"). Only when kept cells exist AND saved_to is "" (changed since export/load) the #cellsAsk dialog asks Replace mine / Export mine first… (exportCells('export_xml'), then asked again unless saved) / Keep mine (op folder_cells_skip). A folder without a points file leaves the cells (they follow the transforms: _new_registration). Test stub: sox_serve.py's det._folder_points override and POST /test_offer. Note: browser-tool scripts that await page dialogs see the page's close handlers run only after the script returns.
  Transform chooser right-click (transform_chooser): Show in Explorer (`explorer /select,"path"`; Mac `open -R`), Rename… (_ask_rename → rename_set: the folder plus `<name>.xml` and `<name>_points.csv` beside it, all or none with rollback, NeuroInfo's sets too (user OK'd 2026-12-04); `_follow_rename` re-keys autosaves atlas_edits_<key>{,_earlier,_level}.json by autosave_key(jpx, new folder), atlas_transforms remembered values, atlas_saved_folders, and the points-count cache). Disabled for the scratch row and for `open_folder` (the folder Step 6 has open: load_other_transforms passes it). "Export for NeuroInfo (.xml)" (op export_xml,
  export_neuroinfo / neuroinfo_xml; its `<name>_transforms` also gets ANCHOR_FILE from the Step 6 editor's anchors as
  they are then, editor.anchor_doc, so Step 6 opening that folder shows them; none: an old one is removed) writes the set NeuroInfo's own detection saves: `<name>.xml` (header copied from
  G12's NeuroInfo 2024.1.1 files, CRLF, ISO-8859-1, all-black thumbnail, images = the JPX's name, scale, z0 and spacing,
  slices = the JPX's frames; one Cross marker, points x = px u, y = -px v, z = section_z(n), d = strength, no section
  number, as NeuroInfo's), `<name>_transforms` (write_transforms of the current reg, files named by the JPX stem; byte
  identical to G12's on a round trip; no summary.csv) and `<name>_points.csv`. In `<name>_transforms` only the
  `<jpx stem>sNNNNNNNN.txt` files are written (others left alone). NeuroInfo's own files are never written over
  (_foreign_neuroinfo, refused even with overwrite): an .xml without EXPORT_MARK in its description, or a _transforms
  folder holding transform files that atlas_edit.is_ours does not know; each export's folder is added to
  atlas_saved_folders (ae._add_saved_folder) so a later export under that name may replace it after the page asks
  (the exists reply lists only what is there, one path per line). NeuroInfo links a data file to its
  transforms only by that folder name (nothing in the XML points at it); whether it loads them on open is untested. Markers (detect_session): kept cells are per marker, results[mid][sid] / result_params[mid][sid]; markers = [{id, name, color, symbol, params}], active = the one C's Keep and run fill (the run's own marker is run['marker']; the others' cells stay); a preview (or op settings, without one: detect.js settingsChanged) records its settings into the active marker's params; those are remembered per JPX (marker_settings.py, own file step6_detection_settings.json beside the shared settings one; a marker without cells comes back with them), and each export writes `<name>_detection_settings.json` beside its _points.csv, tied to it by SHA-256: loading that .csv gives its markers the settings their cells were found with (m.file_params; also by the SHA-256 kept on this computer, as the page knows only a picked file's name). A replace_all load keeps the markers named in the file, and empty ones that have settings; Find cells in all sections asks only when the marker would lose cells (#runAsk, 2027-01-01): New marker (marker_add with restore: the old one gets back the settings its cells were found with) or Replace; the main button is New marker unless the cells are from the same channel; ops marker_add {params} / _select / _edit {name | color | symbol} / _delete (not the last; not while its run goes); names unique; symbols MARKER_SYMBOLS (NeuroInfo's own names, seen in the lab's XMLs: Cross, OpenCircle, Dot, Plus, OpenUpTriangle, ...), colours MARKER_COLORS in turn. Exports write the markers with cells that the Export markers dialog picks (2026-12-07: radios "Export all markers" / "Export shown markers", kept in localStorage atlas3d.exportWhich; the export ops carry skip = [] or the hidden markers; the button greys only when no marker has cells): an XML <marker type=symbol color name> each, the CSV's first column = its name. Import (op import {file, groups: [{name, replace, sections: {sid: {x, y (experiment um), strength, channels|null}}}]}, import_cells): a loaded _points.csv's placed cells as markers, one per marker name (empty: the file's stem); a marker never used (no cells, no params) is dropped first so the file's take the first colours/symbols; a same-named marker with cells is replaced if the page's confirm said so, else a new "<name> (2)"; u = x/px - 0.5, v = -y/px - 0.5, atlas from the registration now shown, diameter_um / area_um2 0 (a _points.csv has no size: 2D draws them at the Marker size slider's size), channels kept only if their count is the stack's; result_params = {"imported": file} (so _pkey takes strings; a run or Keep finds them again: the page confirms first) and the marker gets "imported": file. results.json is {markers: {mid: {sid: cells}}}; detect_cells / detect_clear carry marker. Points placed by hand (2026-12-07): D's per-marker "+ Add" toggle (detect.js addingTo / setAdding; Esc, folding D, or the marker's deletion stops it) makes a left click on the section in 2D post cell_edit {kind: "add", marker, id, count, s, t} (detect_session._add_points; a section with none of that marker's cells gets _no_cells() and result_params {"manual": True}, left out of _results_by_params). The rows: diameter/area/strength 0, channels NaN (points_csv writes "", summary_csv leaves them out of channel sums). Undo/redo like delete (_insert_rows / _delete_rows; a key one side lacks is filled by _blank). A run or Keep ERASES them with the rest of the marker's cells (user, 2026-12-07: a run is redone hoping it needs no hand corrections; an earlier version kept them). Any hand edit (add, move, delete, undo/redo) marks the section's result_params "edited": True, so start_run finds it again rather than reusing it; _results_by_params leaves "manual" and "edited" sections out (so the page's Find-all estimate counts them as to do). #dRun's tooltip and confirm say it erases everything in the marker type. D's #dMarkNew "+ New marker" posts marker_add {select: false} (an empty marker, params None; C's active marker unchanged), then turns + Add on for it and focuses its name box. C's #dMarkAdd still makes the new marker the active one. An empty marker (no cells, no params) is still dropped when a .csv is loaded (import_cells). The 2D toolbar's Fit button was removed the same day (zooming all the way out fits anyway). Page: C's #dMarkSel + #dMarkAdd (adoptMarker: a newly active marker's params fill C and preview); D's #dMarkers rows (shown checkbox: hiddenMarkers, page-only; colour; symbol; name; count; delete), rebuilt only when a marker changes and not while one of its boxes has focus (a refused edit forces it); keptCells: marker -> Map(section -> cells); 2D draws each shown marker in its colour and its symbol (detect.js symbolPath, sized to the cell; filled ones at alpha 0.55; the 2D toolbar's "Draw markers as circles" (#dCircles) was removed 2026-12-07: choose OpenCircle in D instead), the preview (yellow) and loaded .csv sets always as circles, the preview instead of the active marker's; 3D one cloud per marker (markerPoints). Page side: `atlas_page/js/detect.js` (two panels: C "Cell detection" finds (channel, histogram, threshold, sizes, More settings, Preview, Keep, the run); D "Markers" (#cellsBox; titled "Cells" until 2026-12-07) reviews what is kept: totals (#dKeptStatus) and the selected section's (#dSecKept, from runCells), export, 3D dots, loaded .csv. Opening one folds the other (main.js cellsPanelToggled), so stepping through sections with D open runs no detection; fill is off while either is open; C's panel; Preview is a toggle:
  on, every section or setting change is previewed, the threshold slider at most 4 times a second; the threshold slider is square-root (position = sqrt of the place in its range: thrToSlider), the box beside it exact; the slider is labelled "Detection threshold", with the "Show brightness above surround" checkbox (dSignal) under it; "Image size for detection" (full / half, #dSizes; also the size of the one-channel 2D picture) sits in More settings, whose heading says "(half size on)" when it is (More settings is boxed); also there: "2D picture" radios (name d2d, channelOnly()): this channel at full resolution (the decoded tiles, with the histogram) or all channels as elsewhere in Step 6 (no tiles, histogram hidden, #d2dNote says why); black / white have no sliders: the histogram (#dLevels, just under the channel) is dragged, and its values sit in boxes under the lines (placeLevelValues; typed values apply); the channel picker (#dChanPick, colour swatches) sets the hidden #dChannel select and fires its change; a 3D click on no section changes nothing (only the 2D panel's ✕ deselects); the detail as tiles:
  the level matching the screen, TILE_KEEP kept (LRU), the whole-frame tile first, coarser tiles in hand drawn in place
  of missing ones with "Loading sharper image…", else "Loading…"; 2D cells (kept: at least the Cells size, Auto from the kept cells' spacing; the preview's yellow circles: exactly the
size found, and the one under the pointer ringed white with a label of its diameter and strength, pvHoverAt; cells
messages are [s, t, diameter um, strength]; the pixels over the threshold, always marked with brightness above surround (its checkbox #dOver was removed 2026-12-07):
GET /detect/tile show=over&bg=<pv bgen>&thr&mode&min&max, _over_tile/_pieces: the over-threshold pixels pale red, each
candidate outlined, drawn after the signal layer's tiles are in; the status line's value under the pointer: POST op value,
detect.js valueAt -> #whereVal); the round measuring cursor: view2d.js passes it wheel / pointer events first; 3D dots: the run's and loaded .csv cells as a density cloud (AdditiveBlending, opacity set per frame by each cloud's onBeforeRender autoOpacity = 1 / (projected density x dot footprint): measureProjection (in showPoints) bins the shown clouds along each atlas axis into 50 um squares and takes the density at which the densest 5% of cells sit; the view direction's squared components blend the three; footprint = (dot px x um per px at the cloud centre's distance)^2; the Brightness slider is relative, 2^((rel-50)/12.5), Auto button back to 50; localStorage atlas3d.detectDots2 {size, rel}; default 2 px, 50), the preview's solid yellow; 2D cell circles: a fixed size on the section, cell2dUm across (the 2D toolbar's Marker size slider #cellSize (labelled "Cells" until 2026-12-07), 5-120 um, and #cellSizeAuto, default on: autoCellUm = 0.7 x the median nearest-neighbour distance over every shown marker's kept cells in all sections (25 um grid, capped at 50, sampled past 200k), 6-35 um, one size for every section, measured in showPoints; moving the slider turns Auto off; localStorage atlas3d.cell2dUm / atlas3d.cell2dAuto; shown once detection is on), so they scale with the zoom; a cell found larger keeps its own size; at least 1 px; D's Dot size is the 3D dots' only; loaded .csv sets also show in 2D, in their colours: addCsv draws the 3D dots at once, then placeOnSections (in the page, no server trip; state.section_z gives each section's z) puts each row on the section whose z is nearest its Experiment z, within half the smallest spacing (a file whose own step, its smallest z gap, differs from the stack's state.z_spacing by over 0.5%, e.g. written before Steps 4-5's distance was changed, has its z rescaled about state.z0 first), s = x/(px W), t = -y/(px H); with a detection session the placed rows then become markers (op import, below) and the loaded set keeps only the rows on no section ("<marker> (on no section)", 3D only, not exported; an alert says how many); without one the set is drawn in 2D as before (300k rows: 3D 0.4 s, 2D +0.06 s; as markers 310k rows 2.5 s); drawn last and over
  everything; any _points.csv loaded in the browser, grouped by marker).
- `tk_windows.py` (2026-12-31): a Tk object freed on a background thread ends the program with no Python error. The assembler's garbage collector is off
  (`start()`) and run from the windows' polls (`tick`); every new `tk.Tk()` root here needs `tk_windows.keep(root)`, and a window that stays up a timer that ticks.

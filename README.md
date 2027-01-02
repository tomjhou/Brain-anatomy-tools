# Brain Anatomy Tools

This repository has several tools for analyzing brain anatomy data.

If you are not familiar with git or github, the fastest way to get started is to click the green "CODE" button, then "Download ZIP".

<p align="center"><img src="src/readme_images/download_zip.png" width="361" alt="The green Code button on GitHub, and Download ZIP in the menu it opens"></p>

Unzip the download, then double click `INSTALL_APPS_WINDOWS.bat` on Windows (red arrow below), or `INSTALL_APPS_MAC.command` on Mac (orange
arrow). If you saved this in the Downloads folder (which might get cleared out), the installer will offer to move itself to a safer place first.

<p align="center"><img src="src/readme_images/install_apps.png" width="471" alt="Double click the installer"></p>

You should see 4 new apps in the Windows Start Menu (or Mac Applications folder):

<p align="center"><img src="src/readme_images/start_menu.png" width="464" alt="The &quot;Brain anatomy tools&quot; folder in the Windows Start menu, with the four apps"></p>

Run the apps like you would any normal Windows or Mac app.

The first time each app starts, it will do a lot of setting up: it first installs Python if it can't find an appropriate version
(any existing Python installations are not disturbed), creates a custom environment, and downloads necessary libraries. This takes a few minutes, but later starts are quick.

**On a Mac**, install Python 3.13 from [python.org](https://www.python.org/downloads/) first. macOS may refuse to open
`INSTALL_APPS_MAC.command` ("can't verify"): see [README_MAC_INSTALL.md](README_MAC_INSTALL.md) for a workaround.

### Updating and uninstalling

- **Update:** All four installed tools will automatically install updates to themselves (you can turn this off in the settings if you don't want it).
- **Uninstall:** Windows Settings > Apps > "Brain anatomy tools", or double-click `UNINSTALL_APPS_WINDOWS.bat` (`UNINSTALL_APPS_MAC.command` on a
  Mac). It asks before removing anything large, and never touches your images, projects or results.


## 1. XLEF viewer

A fast viewer/editor for Leica LAS X experiments (`.xlef` and `.lif` formats, also views Zeiss `.czi` files, Olympus `.vsi` files, `.jpx` section stacks (NeuroInfo or the Section Assembler) and ImageJ TIFFs):

- **Open experiments quickly**, even large ones on a network drive or in OneDrive: it reads only at the resolution needed for the current view.
  It uses LAS X's downsampled images (pyramids) when they exist, and can make them if they don't, for faster loading later.
- **Thumbnail or list** two ways to quickly overview all images.
- **View channels and Z-stacks** Unlike LASX, each channel's brightness and contrast controls are simultaneously visible and usable. 
- **Check pyramids** (right-click a project or section): finds damaged files among the reduced copies LAS X makes, and repairs them
  (the damaged file is kept, ending in .bak). It can look at the full-resolution images too; damage there is only reported.
  Zooming in also compares what is read with the preview, and tells you if either is damaged (full resolution: from about 50% zoom).
- **Equalize exposures**: tick "Equalize net exposure across all sections" to show a project's sections equally bright though they were scanned with
  different light, exposure time or gain (e.g. after merging two projects). While ticked, moving one section's sliders moves all the others' along.
  A note appears if a section would need a white level over the maximum (it then stays too bright), with the level that fits them all.
- **Z-stacks**: step through the planes, or see them merged: their max projection, or their extended focus (EFI: each pixel from
  the plane where it is sharpest). For an Olympus `.vsi` scanned with EFI, the extended-focus image cellSens saved can be shown too.
- **Take out bleed-through**: right-click a section > Subtract channels (also in the File menu) adds a channel made of one channel less a part
  of another, e.g. Cy5 minus 12% of AF555. A slider sets how much, with a preview that follows it and can be zoomed. Only what is above the other channel's background is taken
  away (estimated from the section, or picked by clicking on unlabelled tissue), so that the result isn't darkened. "Scatterplot..." plots one channel's pixels against the other's, for the part in view, with the line that the slider stands for, to see whether one amount fits both dim and bright pixels. The pixel under the mouse in the preview is marked in the plot. Click one of its axes to fix that axis's range, or tick "Lock axes" to keep both as they are now. Drag in the plot to draw lines, e.g. around the dots of one feature, then move to another part of the image to compare; right-click a line to remove it. The arrow keys shift the other channel by a quarter pixel
  (or a whole one, if you choose "1 px"), where the two don't quite line up. In a Zeiss `.czi`, "Match automatically" measures this instead, and also follows how it changes across each of the camera's tiles (the lens magnifies each color a little differently). It can be added to one
  section, or with the same settings to all of a project's (it asks whether to replace channels of that name made before). Right-click the added channel's color swatch, above the contrast sliders, to edit or remove it. The original channels are not changed, and no new image is written: the channel is worked out as you look at it. Only this viewer shows it, not LAS X or ZEN (for a `.jpx`, see below). Versions before 2027 wrote the new channels of an `.xlef` out as image files, which are still shown: Right-clicking the project > Free disk space from added channels checks that each comes out the same when worked out, then deletes its files.
- **Export a picture** (the Export button) of the channels visible, as PNG, JPEG, TIFF, or SVG with a vector scale bar: the
  whole image or the view on screen, at the resolution you choose, with or without a scale bar.
- **Annotate**: see the measuring lines, arrows, shapes and text added in LAS X, and add or edit your own.
- **ImageJ TIFFs and ROIs**: open a TIFF saved by ImageJ/Fiji (channels, colors and contrast as in ImageJ), and drag one or more ROI
  files (`.roi`, or the ROI Manager's `.zip`) onto it to see the outlines with their names. Right-clicking the image > Load ImageJ ROIs does the same.
  An ROI Manager window (also View > ROI Manager) lists them by name, to search, select, rename or delete them; click a column's heading to sort by it.
  Right-clicking it > Save annotations as ImageJ ROIs writes them, as edited here, to a `.zip` that ImageJ opens.
- **Cells found by the Section Assembler or NeuroInfo**: with a `.jpx` stack open, drag its detection file (`.xml` or `_points.csv`) onto the window,
  or right-click a section > Load detected cells. Each cell is shown on its own section in its marker's symbol and color (a dot when zoomed out); "Show cells"
  and "Markers" above the image switch them on and off. They are only shown: correct them in Step 6 of the Section Assembler.
- **Your annotations, on the stack**: right-click a `.jpx` the Section Assembler made > Load annotations from source images. What you marked on the
  `.xlef` (or `.czi`) images is copied onto the sections, moved and turned as each section was. The source images are not changed.
  The other way, Send annotations to source images copies what you marked on the `.jpx` onto the `.xlef` (or `.czi`) images. They arrive as unsaved
  changes: look them over, then Save, or Undo. If the source images have annotations the stack doesn't (deleted or moved on it), it asks whether to
  remove those too. Either way, one that is there already is not added again; one you moved since is.
- **Find and count cells** (the Analysis button): cells are outlined in the channel you choose, in what is on screen, inside a shape you
  draw, or in the whole image, and the same cell in several planes of a z-stack is counted once. Those seen in only a plane or two are
  marked for you to check. Correct them by hand: click on a missed cell to add it, draw, split, merge or delete. Export a table (each
  cell's place, size and mean brightness in every channel) or ImageJ ROIs. Two methods: *Cellpose*, a neural network that also outlines
  cells labelled only around the nucleus (an optional download of about 4 GB, offered when you first use it; quick only with an NVIDIA
  graphics card; its model was made with images licensed for non-commercial use), and *Simple*, for bright, filled, well separated cells
  on any computer. Save all keeps the cells in a file of their own beside the image (`.cells.json`); LAS X's files are not changed.
  To count double-labelled cells, choose "Shown channels, matched" as the channel: Find cells then searches each channel switched on (less
  a nuclear stain) and matches the outlines, giving the cells labelled in both, or in one only, each in its own color. A cell found in
  one channel but bright in the other as well is marked for you to check. In a z-stack, the outlines of cells in other planes can be shown
  too, fainter the more planes away they are. A histogram shows the cells' sizes, or how bright each channel is inside
  them: drag its limits to fade those too small, too large or too dim, and delete them all at once.
- **Organize**: rename images and folders, put them in a different order, copy or move them to another experiment, or delete them.
  To combine two experiments: open the first and right-click it > Save as to copy it into a new folder, open the second, drag its sections into place (Ctrl- or Shift-click selects several)
  in the list, choose Copy, then save. A section whose name is taken gets a number after it ("Section 1-2").
  Drag the "Sample Overview" image across too: the overview above the list is then the one of the slide that the selected section is on.
- **Save back into LAS X's own files**, (`.lif`, `.czi` and `.jpx` files are read only: right-click > Save as .xlef copies one into an `.xlef` experiment, in which new channels can be made too. What you change in a `.czi`, subtracted channels too, is kept in a small file beside it, named like it and ending in `.edits.json`: if you rename or move the `.czi`, do the same with that file. For a `.jpx`, pick which sections to copy, with or without the blank borders around them. File > Subtract channels on a `.jpx` writes a new `.jpx` with the subtracted channel added, or in place of the original one, for NeuroInfo.)

To open an experiment, use File > Open, or drag its `.xlef` file onto the window.

<p align="center"><img src="src/readme_images/xlef_viewer.webp" width="800" alt="The XLEF viewer: an experiment's sections as thumbnails, a coronal section with three channels, their sliders and histogram"></p>

## 2. Allen ABC atlas browser

Explore the Allen Brain Cell (ABC) atlas, a map of millions of individually identified cells in the mouse brain (the MERFISH dataset
C57BL6J-638850):

- Pick brain sections and regions of interest.
- Compute a UMAP of the selected cells, and see it beside maps of the sections.
- Color the cells by cell type (at any level of the atlas' taxonomy) or by the expression of any gene, up to 6 at a time.
- Export the cells' coordinates in CCF space, e.g. to plot them in the CCF browser.
- Show a 3D display of cells/genes.

The first time, it asks where to keep the atlas download. Choose a drive with plenty of room: the download can reach about 80 GB.

<p align="center"><img src="src/readme_images/abc_atlas_browser.webp" width="800" alt="The ABC atlas browser: maps of the selected sections on the left, a UMAP of their cells colored by subclass in the middle, and the list of subclasses on the right"></p>


## 3. CCF browser

Browse the Allen Common Coordinate Framework (CCF), a standard 3D atlas of the mouse brain, in coronal, sagittal or horizontal
slices, and plot cells on it:

- cells exported from the ABC atlas browser, or markers exported from NeuroInfo (as CSV files);
- 3D surfaces of brain regions.

<p align="center"><img src="src/readme_images/ccf_browser.webp" width="800" alt="The CCF browser: a horizontal slice of the atlas colored by region, with cells from two CSV files plotted on it, and its info window"></p>


## 4. Brain section assembler

This program augments the "Serial Section Assembler" of MBF's NeuroInfo program by allowing you to
re-edit image stacks after they are made. It is also faster, friendlier, and less buggy.

It is in the Start menu (or Applications folder) with the other apps. There is also a stand-alone Windows version, with nothing to
install: download
[SectionAssembler-windows.zip](https://github.com/tomjhou/Brain-anatomy-tools/releases/latest/download/SectionAssembler-windows.zip)
(always the newest version), unzip it anywhere, and run `SectionAssembler\SectionAssembler.exe`. To update the stand-alone version,
download it again.

<p align="center"><img src="src/readme_images/section_assembler.webp" width="800" alt="The section assembler: two dozen slides, each with its sections outlined and numbered in order"></p>

Which file is which (project files, stacks, alignment folders, cell files), and which to pick when it asks:
[Section Assembler files](docs/section-assembler-files.md).



<details>
<summary><b>Technical details</b> (for developers; most users don't need any of this)</summary>

### What is where

- The `.bat` files (and their Mac `.command` twins) at the top start the tools. The programs themselves, and everything they use, are in `src/`.
- The first `.bat` run finds Python (installing Python 3.13 for this user if there is none) and builds a private environment, `.venv`,
  in this folder (`.venv-macos` on a Mac, so that a folder shared with Windows can keep both). All the tools share it. It is about 300 MB,
  and grows to about 1.1 GB once the ABC browser has installed its libraries.
- `INSTALL_APPS_WINDOWS.bat` and `INSTALL_APPS_MAC.command` make the shortcuts (Windows: desktop and Start menu, and an entry in Settings > Apps; Mac: apps in `~/Applications`).
  Run it again after moving this folder. The icons are drawn by `src/icons/make_icons.py`.
- The xlef viewer and CCF browser run without a console window; their output goes to `%LOCALAPPDATA%\JhouLab\logs`
  (`~/Library/Logs/JhouLab` on a Mac), and errors are shown in a message box.
- Updating: a git clone updates with git. A folder unzipped from GitHub knows its version from `src/version.txt`, which GitHub fills in
  when it makes the ZIP; see `src/app_update.py`.
- Branches: `main` is the validated version, and what ZIP downloads and updates follow. New work is committed to `experimental`, and
  `main` is brought up to it only after testing (`git switch main`, `git merge --ff-only experimental`, `git push`). A git clone updates from the
  branch it has checked out, so a machine used for coding stays on `experimental` (`git fetch`, `git switch experimental`) and sees new work at once.

### Running from the source in your own Python

Install Python and run, e.g., `python src/ABC_atlas_browser.py` from your environment (e.g. after `conda activate <env>`): at startup
it checks for missing libraries and installs them into that environment.

### Data locations

- **ABC atlas download:** from the source, the browser first looks for `abc_atlas_cache` beside this folder; if there is none, it asks
  where to put it (or where an existing download is). The choice is saved in `src/cache_local/abc_atlas_cache_location.json`; delete
  that file to be asked again.
- **Caches and settings:** `src/cache_local` and `src/viewer_settings.json` (regenerated as needed). The stand-alone ABC browser keeps
  them in `%LOCALAPPDATA%\JhouLab\ABCAtlasBrowser\program`. The xlef viewer's settings are in `~/.xlef_viewer_settings.json`, and its
  thumbnails in `%LOCALAPPDATA%\JhouLab\xlef_viewer_thumbs`.

### Building the stand-alone programs

See `src/packaging/README.md`.

</details>

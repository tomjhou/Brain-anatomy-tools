# Section Assembler: which file is which

The Section Assembler reads and writes several kinds of files. This page says what each one is for, so you can pick the right one
when the program asks.

## Raw files you start with

| File                                                                     | What it is                                                               | When to pick it                                                                                                                                                                                                                                                        |
|--------------------------------------------------------------------------|--------------------------------------------------------------------------|------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| **Slide scans**: `.czi`, `.jp2`, `.xlef`                                 | Your scanned slides (Zeiss format), single sections, or LAS X project index. | Step 1, **Add images** (Leica .lif files are not readable here, must use .xlef format).                                                                                                                                                                                |
| **NeuroInfo stack**: `.jpx`, with its `.xml` and `CaseFile.h5` beside it | A stack of sections that NeuroInfo made.                                 | Steps 1 or 4. Choosing the **`.jpx`** auto-detects NeuroInfo's .xml and .h5 files. If you are asked for them, the `.xml` and `.h5` should be in the same folder, and likely have the same name as the .jpx file. The `.xml` might also be called `reconstruction.xml`. |

## Files the Section Assembler makes

| File                                                                                | Where                                               | What it is                                                                                                                                                                                                                         | When to pick it                                                                                                                                                                                                                        |
|-------------------------------------------------------------------------------------|-----------------------------------------------------|------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| **Project file**: `<name>_project.json`                                             | In the same folder as your images                   | All your work in Steps 1–5: the images, outlines, order and alignment. Saved automatically as you work.                                                                                                                            | Step 1, **Open saved project**, or Step 4 **Open**, to carry on where you left off.                                                                                                                                                    |
| **Image Stack**: `<name>.jpx`                                                       | A `JhouSectionAssembler` folder next to your images | The finished, aligned stack (Step 5, **Export JPX**). This is what NeuroInfo and Step 6 open.                                                                                                                                      | Step 6, or in NeuroInfo.                                                                                                                                                                                                               |
| **Atlas alignment folders**: `<name>_transforms`                                    | Same folder as image stack                          | How each section sits in the atlas: one file per section. NeuroInfo makes them when it registers the stack or finds cells. Step 6 makes `<stack>_edited_transforms` (or a name you choose) when you click **Save transforms as…**. | Step 6, chosen in a dialog after you select the image stack. If one doesn't exist, you can choose to start one from scratch.                                                                                                           |
| **Cell detections**: `<name>.xml`, `<name>_points.csv` and `<name>_transforms` | Same folder as image stack                          | The cells detected in Step 6, in NeuroInfo's format. Keep these three files (.xml, .csv, and folder) together.                                                                                                                     | The **`.xml`** is only read by NeuroInfo (**Load data file**). The **`_points.csv`** is a spreadsheet, can be loaded in Step 6 (**Load cells from a .csv**): its cells become markers that you can re-colour, rename and export again. |

## Files you never need to pick

Your settings, recent-file lists, unsaved Step 6 work and caches are kept in `%LOCALAPPDATA%\JhouLab` (paste that into
File Explorer's address bar to see it).

- **Caches** (most of the files in `jpx_aligner_cache`) are safe to delete: they are rebuilt when needed, which takes a little time.
- **Do not delete** the `atlas_edits_….json` files in that same folder. They are Step 6 work you have not saved yet, which Step 6
  offers back the next time you open that stack.

## Moving and renaming

- **A project:** move the whole folder (images and project file together), not the project file on its own.
- **An image stack (`.jpx`):** don't rename or move it once you have worked on it in Step 6. Step 6 finds its alignment folders and your
  unsaved edits by the stack's name and place, and loses track of them if it changes. Save your Step 6 edits first
  (**Save transforms as…**) if you have to move it.
- **Cell files:** keep the `.xml`, `_points.csv` and `_transforms` that share a name together. NeuroInfo needs the `.xml` and its
  `_transforms` folder side by side.

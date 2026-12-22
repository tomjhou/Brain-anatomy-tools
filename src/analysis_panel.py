"""The Analysis panel of the XLEF viewer, beside the image: a tab per analysis, each in a module of its own.

To add one: a class like cells_tab.CellsTab, listed in TABS. It is a ttk frame made as Tab(parent, viewer), with a TITLE, and any of the
methods below that it needs; the panel passes each on to the tab on show (or to all, where noted):
  image_shown()                       another image is on show, or none (all tabs)
  channels_changed()                  the image's channels were renamed or recolored (all tabs)
  draw(canvas, z_changed)             draw over the image, under the annotations, on one of its canvases
  press(e), drag(e), release(e)       the left mouse button on the image; press returns True to take it (the view then doesn't move)
  delete_key(), escape(), tool_off()  the Delete key (True: taken), Escape, and an annotation tool chosen instead
  cursor()                            the pointer over the image, or None for the viewer's
  jobs()                              what it is doing in the background: [(what, how to stop it, whether it reads image files)] (all tabs)
  colors()                            the color theme changed (all tabs)
  close()                             the viewer is closing (all tabs)
A change that Undo can take back goes into viewer.history as ("analysis", (image, what it was, undo())); undo() returns False if it can't."""
import tkinter as tk
from tkinter import ttk

import cells_tab

TABS = [cells_tab.CellsTab]


class AnalysisPanel(ttk.Frame):
    def __init__(self, parent, viewer):
        super().__init__(parent)
        self.viewer = viewer
        self.book = ttk.Notebook(self)
        self.book.pack(fill=tk.BOTH, expand=True)
        self.tabs = []
        for kind in TABS:
            tab = kind(self.book, viewer)
            self.book.add(tab, text=kind.TITLE)
            self.tabs.append(tab)
        self.book.bind("<<NotebookTabChanged>>", lambda e: (self.call("tool_off", all=True), viewer._draw_annotations()))

    @property
    def shown(self):
        return bool(self.winfo_manager())

    def call(self, name, *args, all=False):
        """Method `name` of the tab on show, if the panel is open and the tab has it; all: of every tab, open or not."""
        if all:
            for tab in self.tabs:
                if hasattr(tab, name):
                    getattr(tab, name)(*args)
            return None
        if not self.shown:
            return None
        tab = self.tabs[self.book.index("current")]
        return getattr(tab, name)(*args) if hasattr(tab, name) else None

    def jobs(self):
        return [job for tab in self.tabs if hasattr(tab, "jobs") for job in tab.jobs()]

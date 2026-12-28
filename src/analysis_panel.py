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
A change that Undo can take back is given to viewer._did("analysis", (image, what it was, undo, redo)): two functions, which return
False if they can't."""
import tkinter as tk
from tkinter import ttk

import cells_tab

TABS = [cells_tab.CellsTab]


class Scrolled(ttk.Frame):
    """Holds a tab (kind(parent, viewer)), with a scrollbar when it is too high for the window. There is always room for the scrollbar:
    the panel's width, and so the image's, stays the same whether it is there or not."""

    def __init__(self, parent, kind, viewer):
        super().__init__(parent)
        self.canvas = tk.Canvas(self, highlightthickness=0, borderwidth=0, width=1, height=1, yscrollincrement=1)
        self.bar = ttk.Scrollbar(self, orient=tk.VERTICAL, command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=self.bar.set)
        self.tab = kind(self.canvas, viewer)
        self.item = self.canvas.create_window(0, 0, window=self.tab, anchor=tk.NW)
        self.canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(0, self.bar.winfo_reqwidth()))
        self.over = False
        self.canvas.bind("<Configure>", self._fit)
        self.tab.bind("<Configure>", self._fit)
        self.winfo_toplevel().bind("<MouseWheel>", self._wheel, add="+")

    def width(self):
        return self.tab.winfo_reqwidth() + self.bar.winfo_reqwidth()

    def _fit(self, event=None):
        w, room, need = self.canvas.winfo_width(), self.canvas.winfo_height(), self.tab.winfo_reqheight()
        if room <= 1:                                # (not laid out yet)
            return
        self.canvas.itemconfigure(self.item, width=w)            # (its height is its own: it is told here when that changes)
        self.canvas.configure(scrollregion=(0, 0, w, max(room, need)))
        self.over = need > room
        if self.over:
            self.bar.place(relx=1, rely=0, relheight=1, anchor=tk.NE)
        else:
            self.bar.place_forget()
            self.canvas.yview_moveto(0)

    def _wheel(self, event):
        if self.over and str(event.widget).startswith(str(self.canvas)) and event.widget.winfo_class() not in ("TCombobox", "TSpinbox"):
            self.canvas.yview_scroll(round(-event.delta / 120 * 60), "units")


class AnalysisPanel(ttk.Frame):
    def __init__(self, parent, viewer):
        super().__init__(parent)
        self.viewer = viewer
        self.book = ttk.Notebook(self)
        self.book.pack(fill=tk.BOTH, expand=True)
        self.tabs, self.holders = [], []
        for kind in TABS:
            holder = Scrolled(self.book, kind, viewer)
            self.book.add(holder, text=kind.TITLE)
            self.tabs.append(holder.tab)
            self.holders.append(holder)
        # (as wide as its tabs need, but as high as there is room for: in a low window a tab that needs more would take it from the image,
        # which would be drawn anew in another size each time a text in the tab got longer)
        self.pack_propagate(False)
        self._fit()
        self.bind("<Map>", lambda e: self._fit())
        self.book.bind("<<NotebookTabChanged>>", lambda e: (self.call("tool_off", all=True), viewer._draw_annotations()))

    def _fit(self):
        self.update_idletasks()
        self.configure(width=max(h.width() for h in self.holders) + 4, height=1)        # (4: the notebook's own edges)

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

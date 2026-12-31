"""Windows that hold the input (nothing else in the app answers until they are closed) without locking a minimized app.

Tk's grab_set alone does that (user, 2026-12-31: the aligner was minimized with its Thumbnails window open, and the taskbar could not bring it
back): a window opened over another (transient) is hidden along with it, and while it holds the grab, Tk ignores the taskbar's
"restore" for every other window, the one it belongs to included. The same if it opens while the app is minimized.

So use hold_input(dlg) for dlg.grab_set(), and input_holder(widget) for widget.grab_current(). While the window under it is minimized the grab is let
go; it is taken again once they are back. Meanwhile the app's other windows on the screen are disabled, as Windows does for its own
message boxes, and bringing back another minimized one brings the held window back too."""
import itertools
import tkinter as tk

_count = itertools.count(1)
_away = []                 # the _Hold of each window hidden with its minimized owner, the last hidden last
POLL_MS = 200


def hold_input(win):
    """win.grab_set(), let go while the window it belongs to is minimized. Can be called again (to take the input back from another)."""
    hold = getattr(win, "_input_hold", None)
    if hold is None:
        hold = win._input_hold = _Hold(win)
    hold.take()


def input_holder(widget):
    """The window that has the input, hidden with a minimized app or not (None: none). KeyError as grab_current: a window tkinter did not make."""
    top = widget.grab_current()
    if top is not None:
        return top
    return next((h.win for h in reversed(_away) if h.alive() and h.win.tk is widget.tk), None)


class _Hold:
    def __init__(self, win):
        self.win, self.root = win, win._root()
        self.order = 0
        self.disabled, self.down = [], []         # the other windows: those disabled here, and those minimized
        win.bind("<Unmap>", self._unmapped, add="+")
        win.bind("<Map>", self._mapped, add="+")

    def alive(self):
        try:
            return bool(self.win.winfo_exists())
        except tk.TclError:
            return False

    def owner_down(self):
        """The minimized window this one is over, directly or over other dialogs (None: none is)."""
        path, seen = str(self.win.wm_transient() or ""), set()
        while path and path not in seen:
            seen.add(path)
            if self.win.tk.call("wm", "state", path) == "iconic":
                return path
            path = str(self.win.tk.call("wm", "transient", path))
        return None

    def take(self):
        self.order = next(_count)
        if self.owner_down():
            self._leave()
        else:
            self.win.grab_set()

    def _unmapped(self, event):
        if event.widget is self.win:
            self.win.after_idle(self._hidden)     # (the owner's state says "iconic" only after this event)

    def _hidden(self):
        try:
            if self.alive() and self.win.grab_current() is self.win and self.owner_down():
                self.win.grab_release()
                self._leave()
        except (tk.TclError, KeyError):
            pass

    def _leave(self):
        if self in _away:
            return
        _away.append(self)
        self.down = [w for w in self._others() if self._state(w) == "iconic"]
        self._watch()

    def _others(self):
        """The app's other windows: not this one, nor those it is over."""
        mine, path = set(), str(self.win)
        while path and path not in mine:
            mine.add(path)
            path = str(self.win.tk.call("wm", "transient", path))
        out, todo = [], [self.root]
        while todo:
            w = todo.pop()
            todo += w.winfo_children()
            if isinstance(w, (tk.Tk, tk.Toplevel)) and str(w) not in mine:
                out.append(w)
        return out

    @staticmethod
    def _state(w):
        try:
            return w.wm_state()
        except (tk.TclError, AttributeError):
            return ""

    def _enable(self, w, on):
        try:
            if on and w in self.disabled:
                self.disabled.remove(w)
                w.wm_attributes("-disabled", False)
            elif not on and w not in self.disabled and not w.wm_attributes("-disabled"):
                w.wm_attributes("-disabled", True)
                self.disabled.append(w)
        except tk.TclError:                       # (closed; or not Windows, which alone has this)
            pass

    def _watch(self):
        """While hidden: sees that the owner is back, or the window closed, and keeps the other windows from being used."""
        if self not in _away:
            return
        try:
            if not self.alive():
                return self._end()
            owner = self.owner_down()
            if owner is None:
                if self.win.winfo_viewable():
                    self._back()
                    return
            else:
                for w in self._others():
                    state = self._state(w)
                    if state == "iconic":
                        self._enable(w, True)     # (a disabled window can't be brought back from the taskbar)
                        if w not in self.down:
                            self.down.append(w)
                    elif w in self.down and state in ("normal", "zoomed"):
                        self.down.remove(w)
                        self.win.tk.call("wm", "deiconify", owner)
                    elif state in ("normal", "zoomed") and w.winfo_viewable():
                        self._enable(w, False)
        except tk.TclError:
            pass
        try:
            self.root.after(POLL_MS, self._watch)
        except tk.TclError:
            self._end()                           # (the app is closing)

    def _mapped(self, event):
        if event.widget is self.win and self in _away:
            self.win.after_idle(self._back)

    def _back(self):
        if self not in _away:
            return
        try:
            if not self.alive() or self.owner_down() or not self.win.winfo_viewable():
                return                            # (_watch goes on)
            self._end()
            now = self.win.grab_current()
            if now is None or getattr(getattr(now, "_input_hold", None), "order", 0) < self.order:     # (not from a dialog opened later)
                self.win.grab_set()
                self.win.lift()
                self.win.focus_set()
        except (tk.TclError, KeyError):
            pass

    def _end(self):
        if self in _away:
            _away.remove(self)
        for w in list(self.disabled):
            self._enable(w, True)
        self.disabled, self.down = [], []

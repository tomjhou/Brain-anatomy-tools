"""Copying sections of a LAS X experiment (.xlef), files and all: a whole experiment into a new folder (the viewer's right-click > Save as), or sections
dragged into another project (its Save, when they are to be copied rather than moved). No user interface here.

What belongs to an experiment is read from its references (.xlef -> .xlcf -> .xlif -> TIFFs, reduced copies, channels made in the viewer, ...), not
taken from what its folder holds: other things kept there (a Section Assembler project, a second experiment, backups) are not copied. Files
that no reference names but that go with one are: the cells marked on an image (cells.SUFFIX), the 3D view's settings (.project3d)."""

import concurrent.futures
import os
import re
import shutil
import sys
import threading
from urllib.parse import unquote

import cells
from lif_to_xlef import _ref

REFERENCE = re.compile(r'(\bFile=")([^"]*)(")')
XML = (".xlef", ".xlcf", ".xlif")
LINKED = "Linked files"         # (in the new folder: files the experiment refers to that lie outside its own)
CLOUD_ONLY = 0x1000 | 0x40000 | 0x400000        # (FILE_ATTRIBUTE_OFFLINE, RECALL_ON_OPEN, RECALL_ON_DATA_ACCESS)


class Cancelled(Exception):
    """The user stopped the job."""


def resolve(ref, base_dir):
    return os.path.normpath(os.path.join(base_dir, unquote(ref).replace("\\", os.sep).replace("/", os.sep)))


def read_text(path):
    """(text, whether it starts with a byte-order mark)"""
    with open(path, "rb") as f:
        raw = f.read()
    return raw.decode("utf-8-sig"), raw.startswith(b"\xef\xbb\xbf")


def _inside(path, folder):
    return os.path.normcase(path).startswith(os.path.normcase(folder.rstrip("\\/") + os.sep))


class _Disk:
    """What is on the disk, from one listing per folder (on a network drive, a question per file would each be a round trip): the names as
    they are spelt there (LAS X's references are lower case), sizes, and which files are online-only."""

    def __init__(self):
        self.folders = {}
        self.lock = threading.Lock()

    def _listing(self, folder):
        key = os.path.normcase(folder)
        with self.lock:
            if key in self.folders:
                return self.folders[key]
        out = {}
        try:
            with os.scandir(folder) as it:
                for d in it:
                    out[d.name.lower()] = d
        except OSError:
            pass
        with self.lock:
            return self.folders.setdefault(key, out)

    def find(self, path):
        """Its os.DirEntry, or None if it isn't there."""
        return self._listing(os.path.dirname(path)).get(os.path.basename(path).lower())

    def spelt(self, path, root):
        """`path` spelt as on the disk, from `root` (which is above it) down."""
        out = root.rstrip("\\/")
        for part in os.path.relpath(path, root).split(os.sep):
            d = self.find(os.path.join(out, part))
            out = os.path.join(out, d.name if d is not None else part)
        return out

    def size_and_cloud(self, path):
        try:
            st = self.find(path).stat()
        except (OSError, AttributeError):
            return 0, 0
        return st.st_size, st.st_size if getattr(st, "st_file_attributes", 0) & CLOUD_ONLY else 0


class Plan:
    """What saving the experiment `xlef` as `new_xlef` copies. copies: [(from, to, None or (new text, byte-order mark))]; bytes, online (bytes
    of it not on this computer yet); missing: referred to, but not there. skip: the .xlif files of images to leave out, with what only they
    refer to. new_path(path): where a file of the experiment goes."""

    def __init__(self, xlef, new_xlef, skip=()):
        self.xlef, self.new_xlef = os.path.normpath(xlef), os.path.normpath(new_xlef)
        self.root, self.new_root = os.path.dirname(self.xlef), os.path.dirname(self.new_xlef)
        self.disk = _Disk()
        self.moved, self.copies, self.missing = {}, [], []
        self.linked = set()
        skip = {os.path.normcase(os.path.normpath(p)) for p in skip}
        texts, seen, level = {}, {os.path.normcase(self.xlef)}, [self.xlef]
        order = []
        with concurrent.futures.ThreadPoolExecutor(8) as pool:
            while level:
                there = [p for p in level if self.disk.find(p) is not None]
                self.missing += [p for p in level if self.disk.find(p) is None and not os.path.basename(p).lower().startswith("iomanagerconfig")]
                order += there
                xml = [p for p in there if p.lower().endswith(XML)]
                level = []
                for p, got in zip(xml, pool.map(self._read, xml)):
                    texts[p] = got
                    if got is None:
                        continue            # (unreadable: copied as it is)
                    for _, ref, _ in REFERENCE.findall(got[0]):
                        target = resolve(ref, os.path.dirname(p)) if ref else None
                        if target and os.path.normcase(target) not in seen and os.path.normcase(target) not in skip:
                            seen.add(os.path.normcase(target))
                            level.append(target)
        for p in list(order):
            if p.lower().endswith(".xlif") and self.disk.find(p + cells.SUFFIX) is not None:
                order.append(p + cells.SUFFIX)
        for p in order:
            self.moved[os.path.normcase(p)] = self._place(p)
        for p in order:
            new = self.moved[os.path.normcase(p)]
            text = self._new_text(p, new, texts[p]) if texts.get(p) else None
            self.copies.append((p, new, text))
        settings = os.path.splitext(self.xlef)[0] + ".project3d"
        if self.disk.find(settings) is not None:
            self.copies.append((settings, os.path.splitext(self.new_xlef)[0] + ".project3d", None))
        sizes = [self.disk.size_and_cloud(p) for p, _, _ in self.copies]
        self.bytes, self.online = sum(s for s, _ in sizes), sum(c for _, c in sizes)

    @staticmethod
    def _read(path):
        try:
            return read_text(path)
        except (OSError, UnicodeDecodeError):
            return None

    def _place(self, path):
        if os.path.normcase(path) == os.path.normcase(self.xlef):
            return self.new_xlef
        if _inside(path, self.root):
            new = os.path.join(self.new_root, os.path.relpath(self.disk.spelt(path, self.root), self.root))
            if os.path.normcase(new) != os.path.normcase(self.new_xlef):
                return new
        d = self.disk.find(path)
        stem, ext = os.path.splitext(d.name if d is not None else os.path.basename(path))
        name, n = stem + ext, 1
        while name.lower() in self.linked:
            n += 1
            name = f"{stem}-{n}{ext}"
        self.linked.add(name.lower())
        return os.path.join(self.new_root, LINKED, name)

    def new_path(self, path):
        if not path:
            return path
        key = os.path.normcase(os.path.normpath(path))
        if key not in self.moved and _inside(os.path.normpath(path), self.root):       # (left out, or missing: where it would be)
            return os.path.join(self.new_root, os.path.relpath(os.path.normpath(path), self.root))
        return self.moved.get(key, path)

    def _new_text(self, old, new, got):
        """(its text for its new place, byte-order mark), or None if it needs no change (then the file is simply copied)."""
        text, bom = got
        old_dir, new_dir = os.path.dirname(old), os.path.dirname(new)

        def fix(m):
            if not m.group(2):
                return m.group(0)
            target = resolve(m.group(2), old_dir)
            there = self.new_path(target)
            if os.path.normcase(resolve(m.group(2), new_dir)) == os.path.normcase(there):
                return m.group(0)               # (the same way from the new place: left exactly as LAS X wrote it)
            try:
                return m.group(1) + _ref(there, new_dir) + m.group(3)
            except ValueError:                  # (missing, and on another drive)
                return m.group(0)
        out = REFERENCE.sub(fix, text)
        if old == self.xlef:                    # (the experiment's own name and place)
            name, was = os.path.basename(new), os.path.basename(old)
            escape = lambda s: s.replace("&", "&amp;").replace('"', "&quot;").replace("<", "&lt;")      # noqa: E731

            def rename(m):
                full = m.group(2).lower().endswith(".xlef") or os.path.splitext(was)[0].lower() != m.group(2).lower()
                return m.group(1) + escape(name if full else os.path.splitext(name)[0]) + m.group(3)
            out = re.sub(r'(<Element\b[^>]*?\bName=")([^"]*)(")', rename, out, count=1)
            out = re.sub(r'(<Experiment\b[^>]*?\bPath=")([^"]*)(")', lambda m: m.group(1) + escape(new) + m.group(3), out, count=1)
        return None if out == text else (out, bom)


# --- copying

def _copy_windows(src, dst, step, cancel):
    """Windows' own copying (CopyFileExW): between two folders of one server, the server does it, without the data coming here."""
    import ctypes
    from ctypes import wintypes
    big = ctypes.c_longlong
    routine = ctypes.WINFUNCTYPE(wintypes.DWORD, big, big, big, big, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE, wintypes.HANDLE, wintypes.LPVOID)

    def progress(_total, done, *_):
        step(done)
        return 1 if cancel.is_set() else 0          # (PROGRESS_CANCEL: Windows deletes what it has written of the file)
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CopyFileExW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, routine, wintypes.LPVOID, wintypes.LPVOID, wintypes.DWORD]
    k32.CopyFileExW.restype = wintypes.BOOL
    if not k32.CopyFileExW(src, dst, routine(progress), None, None, 1):          # (1: fail if it exists)
        code = ctypes.get_last_error()
        if cancel.is_set():
            raise Cancelled()
        raise ctypes.WinError(code)


def _copy_plain(src, dst, step, cancel):
    done = 0
    with open(src, "rb") as a, open(dst, "xb") as b:
        while chunk := a.read(8 << 20):
            if cancel.is_set():
                raise Cancelled()
            b.write(chunk)
            done += len(chunk)
            step(done)
    shutil.copystat(src, dst)


class Job:
    """Copies `copies` (see Plan) in run(): True, or an exception (Cancelled: cancel was set); then nothing it wrote is left. Never writes over
    a file. done, total: bytes; name: the file being copied."""

    def __init__(self, copies):
        self.copies = copies
        self.cancel = threading.Event()
        self.done, self.name = 0, ""
        self.sizes = [os.path.getsize(src) for src, _, _ in copies]
        self.total = sum(self.sizes)
        self.written, self.made = [], []

    def _make_dir(self, folder):
        todo = []
        while folder and not os.path.isdir(folder):
            todo.append(folder)
            if os.path.dirname(folder) == folder:
                break
            folder = os.path.dirname(folder)
        for d in reversed(todo):
            os.mkdir(d)
            self.made.append(d)

    def run(self):
        copy_file = _copy_windows if sys.platform == "win32" else _copy_plain
        try:
            for (src, dst, text), size in zip(self.copies, self.sizes):
                if self.cancel.is_set():
                    raise Cancelled()
                self.name = os.path.basename(src)
                before = self.done
                self._make_dir(os.path.dirname(dst))
                if os.path.exists(dst):
                    raise FileExistsError(f"{dst} already exists")
                self.written.append(dst)
                try:
                    if text is not None:
                        with open(dst, "xb") as f:
                            f.write((b"\xef\xbb\xbf" if text[1] else b"") + text[0].encode("utf-8"))
                    else:
                        copy_file(src, dst, lambda n: setattr(self, "done", before + n), self.cancel)
                except OSError as e:
                    why = " (its path is longer than Windows allows: pick a folder nearer the drive's top)" if len(dst) >= 260 else ""
                    raise OSError(f"{os.path.basename(src)} could not be copied: {e.strerror or e}{why}") from e
                self.done = before + size
        except BaseException:
            self.take_back()
            raise
        return True

    def take_back(self):
        """Delete all it wrote (only files and folders it made itself)."""
        for f in self.written:
            try:
                os.remove(f)
            except OSError:
                pass
        for d in reversed(self.made):
            try:
                os.rmdir(d)
            except OSError:
                pass
        self.written, self.made = [], []

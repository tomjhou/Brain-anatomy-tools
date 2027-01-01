"""Finding the cells of several sections at once, each in a helper process (detect_session's run).

Much of cell_detect is numpy on one core, and its threads in one process also wait for each other: two sections at once in threads (what the
run did before) kept about half of a 20-core computer busy (2027-01-01). Here each process decodes one section and finds its cells, by the
same functions, so the cells are the same. The app reads the file (one read at a time: a network drive) and hands the bytes over.

This module is what the helper processes import: it keeps to numpy, cv2 and imagecodecs, as encode_pool does. Where processes can't be used
(the packaged .exe) or fail, the run finds cells in its own process as before."""
import os
import sys
import threading
import time

from encode_pool import EncodePool

_threads = 1


def _start(threads):
    """(In a helper process, first) Its share of the cores; a lower priority, so the computer stays usable; and it ends with the app, even
    when that leaves at once (os._exit) or crashes, in the middle of a section too."""
    global _threads
    import multiprocessing
    _threads = threads
    app = multiprocessing.parent_process()
    if app is not None:
        threading.Thread(target=lambda: (app.join(), os._exit(0)), daemon=True, name="with-the-app").start()
    try:
        if sys.platform == "win32":
            import ctypes
            k = ctypes.windll.kernel32
            k.GetCurrentProcess.restype = ctypes.c_void_p
            k.SetPriorityClass(ctypes.c_void_p(k.GetCurrentProcess()), 0x4000)          # (BELOW_NORMAL_PRIORITY_CLASS)
        else:
            os.nice(5)
    except Exception:
        pass
    import cv2
    import imagecodecs  # noqa: F401  (loaded now, not at the first section)
    cv2.setNumThreads(threads)


def _ready(_=None):
    time.sleep(0.05)                     # (so that one process doesn't answer for the others)
    return os.getpid()


def _find(stream, params, px_um):
    """(In a helper process) one section's cells, from its codestream: cell_detect.find_cells' dict, and the seconds to decode and find."""
    import imagecodecs
    import cell_detect as cd
    p = cd.Params.from_dict(params)
    t0 = time.time()
    img = imagecodecs.jpeg2k_decode(stream, skipres=p.skip, numthreads=_threads)
    del stream
    t1 = time.time()
    px = px_um * 2 ** p.skip
    cells = cd.find_cells(cd.signal_image(cd.channel_of(img, p.channel), px, p), px, p, img=img, scale=2 ** p.skip)
    return cells, t1 - t0, time.time() - t1


class FindPool(EncodePool):
    """`workers` helper processes of `threads` threads each; submit() gives a Future of _find's answer. close(cancel=True) ends them at once."""

    def __init__(self, workers, threads):
        from concurrent.futures import ProcessPoolExecutor
        if getattr(sys, "frozen", False):
            raise RuntimeError("helper processes are not used in the packaged program")
        self.workers = workers
        self.pool = ProcessPoolExecutor(max_workers=workers, initializer=_start, initargs=(threads,))
        try:
            list(self.pool.map(_ready, range(workers)))         # (starts them now: an error shows here)
        except BaseException:
            self.close(cancel=True)
            raise

    def submit(self, stream, params, px_um):
        return self.pool.submit(_find, stream, params, px_um)

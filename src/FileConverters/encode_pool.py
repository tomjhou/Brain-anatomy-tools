"""JPEG 2000 encoding of an export's sections in helper processes (neuroinfo_stack.export_stack).

Several sections are encoded at once. In threads of one process they slow each other down badly: OpenJPEG makes a great many small memory
requests, and threads of one process queue for the same memory manager, so they mostly wait (low CPU use) instead of working. Sox83A
(21600 x 14784 x 3, 2026-12-06): one encode alone 16 s; 4 at once in threads 51 s for all, 6.6 cores busy; 4 at once in processes 26 s for
all. (6 processes x 3 threads, 8 x 2 or 8 x 3: 5-6 s per section, about the same as 4 x 5.) So each encode runs in a process of its own,
the canvas handed over in shared memory (it is ~2 GB: not copied through a pipe), the codestream sent back.

This module is what the helper processes import: it keeps to numpy and imagecodecs (neuroinfo_stack would also check and install
packages). Where processes can't be used (the packaged .exe) or fail to start, the caller encodes in its own process as before."""
import os
import sys
import threading
from multiprocessing import shared_memory

import numpy as np


def _encode(name, shape, dtype, level, threads):
    """(In a helper process) encode the canvas held in shared memory block `name`; returns the codestream (bytes)."""
    import imagecodecs
    block = shared_memory.SharedMemory(name=name)
    image = None
    try:
        image = np.ndarray(shape, dtype=np.dtype(dtype), buffer=block.buf)
        return imagecodecs.jpeg2k_encode(image, level, codecformat="j2k", mct=False, resolutions=7, numthreads=threads)
    finally:
        del image
        block.close()


def _warm(_=None):
    import imagecodecs  # noqa: F401  (loaded once in each process, before the first canvas comes)
    return os.getpid()


class EncodePool:
    """`workers` helper processes; encode(image, level, threads) from any thread returns the codestream, or raises. close() ends them
    (cancel=True: at once, encodes under way are dropped)."""

    def __init__(self, workers):
        from concurrent.futures import ProcessPoolExecutor
        if getattr(sys, "frozen", False):
            raise RuntimeError("helper processes are not used in the packaged program")
        self.pool = ProcessPoolExecutor(max_workers=workers)
        self.lock = threading.Lock()
        list(self.pool.map(_warm, range(workers)))   # (starts them now: an error shows here, not in the middle of the export)

    def encode(self, image, level, threads):
        image = np.ascontiguousarray(image)
        block = shared_memory.SharedMemory(create=True, size=max(image.nbytes, 1))
        try:
            np.ndarray(image.shape, dtype=image.dtype, buffer=block.buf)[...] = image
            return self.pool.submit(_encode, block.name, image.shape, image.dtype.str, level, threads).result()
        finally:
            block.close()
            block.unlink()

    def close(self, cancel=False):
        if cancel:
            # (ProcessPoolExecutor has no way to stop a task under way; _processes is None once it has shut down)
            for p in list((getattr(self.pool, "_processes", None) or {}).values()):
                try:
                    p.terminate()
                except Exception:
                    pass
        try:
            self.pool.shutdown(wait=not cancel, cancel_futures=True)
        except Exception:
            pass

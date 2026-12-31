"""os.replace for files on a lab server, which refuses it now and then for a moment.

A file is saved by writing a new one beside it and putting that in its place. On the lab's server (TOWER, Samba) about 1 in 10 of these was
refused with "Access is denied" when the same file was replaced several times in a row, though nothing else had it open (measured
2026-12-31; it stopped a channel from being added to the last of 12 sections). Tried again, each worked within 0.2 s. So: try again for a
few seconds before giving up. (Also what helps when a virus scanner or OneDrive has the file open for a moment.)"""
import os
import time

WAIT = 3.0              # seconds


def replace(tmp, path, wait=WAIT):
    end, pause = time.monotonic() + wait, 0.03
    while True:
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if time.monotonic() >= end or os.path.exists(path) and not os.access(path, os.W_OK):     # (read-only: waiting won't help)
                raise
        time.sleep(pause)
        pause = min(2 * pause, 0.25)

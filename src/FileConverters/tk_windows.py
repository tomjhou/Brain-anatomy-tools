"""Keeps Tk's objects from being freed on a background thread, which ends the whole program with no Python error ("Tcl_AsyncDelete: async
handler deleted by the wrong thread", Windows exception 0x80000003).

A closed window lingers in reference cycles until Python's garbage collector runs, and it runs on whichever thread happens to allocate the most:
the ones that read the images. (User, 2026-12-31: adding a slide folder in steps 1-3 ended the Section Assembler; the thread had
freed the start window, closed a while before.) So, in the assembler:
  start()      once, on the Tk thread, before any thread: Python no longer collects by itself.
  tick(n, every)  from a window's timer: collects every couple of seconds, on the Tk thread.
  keep(root)   as a root window is closed: its Tcl interpreter (small, the widgets are gone) stays for as long as the program runs, so that
               not even the last reference, dropped by a thread that ends late, can free it."""
import gc

_kept = []


def start():
    gc.collect()
    gc.disable()


def tick(count, every):
    """The next count, having collected if it is a multiple of `every`."""
    count += 1
    if count % every == 0:
        gc.collect()
    return count


def keep(root):
    if root.tk not in _kept:
        _kept.append(root.tk)

"""One install at a time into each Python environment: the apps of this repository share one (the .venv folder, .venv-macos on a Mac), and two
of them installing libraries into it at the same moment (the ABC atlas browser started, then the CCF browser before the first had finished)
could leave it broken: two pips writing the same package's files, or one app importing a library that the other was half-way through writing.

    with install_lock(on_line=print):              # waits (saying so) while another app is installing into this Python
        ...pip install...

The lock is a file in the temporary folder, one per environment, locked with the operating system's own file locks (msvcrt on Windows,
flock elsewhere): those are let go of by the system when a program ends, a crash too, so a lock is never left behind. Within one program it can be
taken again by the thread that holds it (keep_awake.run_pip inside a block of its own); another thread of the same program waits, as another program
does. The file holds a line saying who holds it, for the waiting app's message.

From the command line (for ensure_python.bat / ensure_python.sh):
    python install_lock.py wait                    waits while another app is installing into this Python (prints why); exit code 0
    python install_lock.py make-venv <folder>      (with the computer's Python) makes the virtual environment in <folder>, or rebuilds it if it
                                                   no longer starts or is a Python these programs don't use, all while holding that environment's
                                                   lock. Exit code 0: it is ready; 1: it could not be made (the computer's Python is to be used);
                                                   2: it needs rebuilding but programs are running from it, so it is to be used as it is.

Only the standard library is used, so it works before any other library is installed."""
import contextlib
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time

_LOCK_OFFSET = 1 << 20          # (Windows: the byte locked, far past the text, so that the text stays readable while the lock is held)
WAIT_NOTE_EVERY_S = 60          # while waiting, a line saying so this often

_APP_NAMES = {                  # the main script: what the waiting app's message calls the program holding the lock
    "ccf_browser.py": "the CCF browser",
    "abc_atlas_browser.py": "the ABC atlas browser",
    "serialassembler.py": "the section assembler",
    "assembler_packages.py": "the section assembler",
    "neuroinfo_stack.py": "the section assembler",
    "jpx_aligner.py": "the JPX aligner",
    "xlef_viewer.py": "the xlef viewer",
    "tifs_to_jp2.py": "the TIFF to JPEG 2000 converter",
}

_inproc = threading.RLock()     # (within this program: one thread at a time, which may take it again)
_held = {"depth": 0, "fd": None}


def lock_path(environment=None):
    """The lock file of the Python environment in folder `environment` (default: this Python's)."""
    folder = os.path.normcase(os.path.realpath(environment or sys.prefix))
    key = hashlib.sha1(folder.encode("utf-8", "replace")).hexdigest()[:16]
    return os.path.join(tempfile.gettempdir(), f"jhoulab_install_{key}.lock")


def this_app():
    name = os.path.basename(sys.argv[0] if sys.argv and sys.argv[0] else "").lower()
    return _APP_NAMES.get(name, "another of these apps")


def _try_lock(fd):
    """Takes the system lock on the open file `fd` if it is free; whether it did."""
    try:
        if sys.platform == "win32":
            import msvcrt
            os.lseek(fd, _LOCK_OFFSET, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def _unlock(fd):
    try:
        if sys.platform == "win32":
            import msvcrt
            os.lseek(fd, _LOCK_OFFSET, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass


def _holder(path):
    """What the lock file says about who holds it ("the CCF browser is installing Python libraries"), or a general phrase."""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            text = f.readline().strip()
        if text:
            return text
    except OSError:
        pass
    return "another of these apps is installing Python libraries"


def _say_waiting(path, waited, on_line):
    minutes = int(waited // 60)
    on_line(f"Waiting: {_holder(path)}"
            + (f" (still, after {minutes} minute{'s' if minutes != 1 else ''})" if minutes else "")
            + ". Two apps installing into the same Python environment at once could break it, so this one carries on by itself when that is done...")


def _call_idle(on_idle):
    if on_idle is not None:
        try:
            on_idle()
        except Exception:
            pass


@contextlib.contextmanager
def install_lock(on_line=print, on_idle=None, doing="installing Python libraries", environment=None):
    """Holds the install lock of this Python's environment (or of the one in folder `environment`) for the time inside the block, waiting first
    while another program, or another thread of this one, holds it: on_line(text) is told why (once, then once a minute), and on_idle(), if given,
    is called about ten times a second meanwhile (a window repainting itself). `doing` is what the waiting app's message says this one is doing.
    If the lock file cannot be made at all (no temporary folder), the block runs without it: being locked out of installing would be worse."""
    path = lock_path(environment)
    started = time.monotonic()
    noted = None
    while not _inproc.acquire(timeout=0.1):                 # (another thread of this program is installing)
        if noted is None or time.monotonic() - noted >= WAIT_NOTE_EVERY_S:
            noted = time.monotonic()
            _say_waiting(path, noted - started, on_line)
        _call_idle(on_idle)
    try:
        if _held["depth"] == 0:
            try:
                fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o666)
            except OSError:
                fd = None
            if fd is not None:
                while not _try_lock(fd):
                    if noted is None or time.monotonic() - noted >= WAIT_NOTE_EVERY_S:
                        noted = time.monotonic()
                        _say_waiting(path, noted - started, on_line)
                    for _ in range(5):
                        time.sleep(0.1)
                        _call_idle(on_idle)
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    os.ftruncate(fd, 0)
                    os.write(fd, f"{this_app()} is {doing}\n".encode("utf-8"))
                except OSError:
                    pass
                if noted is not None:
                    on_line("The other app has finished; carrying on.")
            _held["fd"] = fd
        _held["depth"] += 1
        try:
            yield
        finally:
            _held["depth"] -= 1
            if _held["depth"] == 0 and _held["fd"] is not None:
                fd, _held["fd"] = _held["fd"], None
                _unlock(fd)
                os.close(fd)
    finally:
        _inproc.release()


def wait_for_other_installs(on_line=print, on_idle=None):
    """Returns once no other program is installing into this Python (at once if none is)."""
    with install_lock(on_line, on_idle, doing="checking its Python libraries"):
        pass


# ---- the virtual environment (ensure_python.bat / ensure_python.sh) --------------------------------------------------------------------

def _venv_python(folder):
    return os.path.join(folder, "Scripts", "python.exe") if sys.platform == "win32" else os.path.join(folder, "bin", "python")


# Exit code 0: a Python these programs use (3.10 to 3.13, 64-bit; on a Mac, with tkinter); 3: it starts, but is not.
_CHECK = ("import sys{tk}; sys.exit(0 if (3,10) <= sys.version_info[:2] <= (3,13) and sys.maxsize > 2**32 else 3)"
          .format(tk=", tkinter" if sys.platform == "darwin" else ""))


def _venv_state(folder):
    """'missing', 'ok', 'version' (it starts but is the wrong Python) or 'broken' (it doesn't start)."""
    python = _venv_python(folder)
    if not os.path.exists(python):
        return "missing"
    try:
        code = subprocess.run([python, "-c", _CHECK], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              timeout=120).returncode
    except (OSError, subprocess.SubprocessError):
        return "broken"
    return "ok" if code == 0 else "version" if code == 3 else "broken"


def _programs_running_from(folder):
    """The process ids (text) of programs running from the environment in `folder`, or "" if none (or if that cannot be told)."""
    try:
        if sys.platform == "win32":
            script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "venv_in_use.ps1")
            result = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", script, folder],
                                    capture_output=True, text=True, timeout=60, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            return result.stdout.strip()
        result = subprocess.run(["pgrep", "-f", os.path.join(os.path.realpath(folder), "bin", "")], capture_output=True, text=True, timeout=30)
        return ",".join(result.stdout.split())
    except (OSError, subprocess.SubprocessError):
        return ""


def make_venv(folder):
    """See the module's text (make-venv). Run with the computer's Python, not the environment's."""
    folder = os.path.abspath(folder)
    with install_lock(lambda text: print(text, flush=True), doing="setting up the Python environment", environment=folder):
        state = _venv_state(folder)                     # (looked at again now that the lock is held: another app may just have made it)
        if state == "ok":
            return 0
        if state != "missing":
            if state == "broken":
                print(f"The virtual environment in {folder} no longer starts (its Python was probably uninstalled or moved), so it will be rebuilt.")
            else:
                print(f"The virtual environment in {folder} was built with a Python these programs don't use (they need 3.10 to 3.13, 64-bit),")
                print("so it will be rebuilt with one of those.")
            print()
            # A program running from the environment would crash when its files were deleted, and deleting a folder whose files are open can
            # leave it half-deleted. So it is not rebuilt while any is running.
            busy = _programs_running_from(folder)
            if busy:
                print(f"The virtual environment in {folder} needs to be rebuilt, but programs are running from it right now (process {busy}),")
                print("and deleting it would crash them. It is used as it is this time. To rebuild it, close the atlas browser, the CCF browser and")
                print("any other of these programs, and start this one again.")
                print()
                return 2
            shutil.rmtree(folder, ignore_errors=True)
        print(f"Setting up a private Python environment in {folder} (this happens once and takes a minute)...", flush=True)
        made = subprocess.run([sys.executable, "-m", "venv", folder]).returncode == 0 and _venv_state(folder) == "ok"
        if not made:
            print()
            print("The virtual environment could not be created, so the Python of the computer will be used instead.")
            print()
            shutil.rmtree(folder, ignore_errors=True)
            return 1
        subprocess.run([_venv_python(folder), "-m", "pip", "install", "--quiet", "--timeout", "30", "--retries", "3", "--upgrade", "pip"],
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return 0


def _main(argv):
    if argv[:1] == ["wait"]:
        wait_for_other_installs(lambda text: print(text, flush=True))
        return 0
    if argv[:1] == ["make-venv"] and len(argv) == 2:
        return make_venv(argv[1])
    print("Usage: python install_lock.py wait | make-venv <folder>")
    return 64


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))

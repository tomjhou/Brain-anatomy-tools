"""Cellpose for the XLEF viewer: installing it, on request, into a folder of its own, and running it there (cellpose_worker.py).

The folder holds a Python environment (.venv) and the model (models); deleting the folder removes all of it. No interface here."""
import contextlib
import json
import os
import shutil
import struct
import subprocess
import sys
import threading

import keep_awake

HERE = os.path.dirname(os.path.abspath(__file__))
WORKER = os.path.join(HERE, "cellpose_worker.py")
CELLPOSE = "cellpose==4.2.1.1"          # (the version tried here: a later one may name its model, or find cells, differently)
MODEL, MODEL_BYTES = "cpsam_v2", 1233586851
CUDA_INDEX = "https://download.pytorch.org/whl/cu126"
NEEDS_GB = 10                           # free space asked for: it takes 6.5 GB, and pip unpacks beside it
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class Stopped(Exception):
    """The user stopped it."""


def default_folder():
    # (not under AppData: a Microsoft Store Python's files there are quietly kept elsewhere, where its environment then doesn't start)
    return os.path.join(os.path.expanduser("~"), "JhouLab", "cellpose")


def python_of(folder):
    return os.path.join(folder, ".venv", *(("Scripts", "python.exe") if sys.platform == "win32" else ("bin", "python")))


def installed(folder):
    """Whether `folder` holds all of it: the environment with Cellpose in it, and the whole model."""
    if not folder or not os.path.isfile(python_of(folder)):
        return False
    lib = os.path.join(folder, ".venv", "Lib", "site-packages")
    if sys.platform != "win32":
        lib = os.path.join(folder, ".venv", "lib", f"python{sys.version_info[0]}.{sys.version_info[1]}", "site-packages")
    try:
        return os.path.isdir(os.path.join(lib, "cellpose")) and os.path.getsize(os.path.join(folder, "models", MODEL)) == MODEL_BYTES
    except OSError:
        return False


def has_nvidia():
    """Whether there is an NVIDIA card with its driver: with it Cellpose takes seconds where the processor takes minutes."""
    try:
        return subprocess.run(["nvidia-smi", "-L"], capture_output=True, timeout=15, creationflags=NO_WINDOW).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _environment(folder):
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV")}
    temp = os.path.join(folder, "tmp")
    os.makedirs(temp, exist_ok=True)
    env.update(CELLPOSE_LOCAL_MODELS_PATH=os.path.join(folder, "models"), TMP=temp, TEMP=temp, TMPDIR=temp, PIP_NO_CACHE_DIR="1",
               PIP_DISABLE_PIP_VERSION_CHECK="1", PYTHONUNBUFFERED="1", PYTHONIOENCODING="utf-8")
    return env


def install(folder, say, stop):
    """Install Cellpose into `folder` (what is there already is kept, so one broken off goes on where it can). say(text): what it is
    doing; stop: a threading.Event. Raises Stopped, or RuntimeError with the last lines printed."""
    os.makedirs(os.path.join(folder, "models"), exist_ok=True)
    if shutil.disk_usage(folder).free < NEEDS_GB * 1e9:
        raise RuntimeError(f"There is less than {NEEDS_GB} GB free on that drive.")
    env = _environment(folder)

    def run(title, command):
        say(title)
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, env=env, cwd=folder,
                                   text=True, encoding="utf-8", errors="replace", creationflags=NO_WINDOW,
                                   start_new_session=sys.platform != "win32")
        done = threading.Event()

        def watch():
            while not done.wait(0.2):
                if stop.is_set():
                    keep_awake._stop_tree(process)
                    return
        threading.Thread(target=watch, daemon=True).start()
        tail = []
        for line in process.stdout:                 # (progress bars rewrite their line: text mode gives each as a line)
            line = line.strip()
            if line.startswith("Progress ") and " of " in line:
                with contextlib.suppress(ValueError):
                    got, total = (int(v) for v in line[9:].split(" of "))
                    say(f"{title} {got / 1e6:,.0f} of {total / 1e6:,.0f} MB")
            elif "%|" in line:
                say(f"{title} {line.split('%|')[0].split()[-1]}%")
            elif line:
                tail = tail[-7:] + [line]
        code = process.wait()
        done.set()
        if stop.is_set():
            raise Stopped()
        if code:
            raise RuntimeError("\n".join(tail) or f"it ended with code {code}")

    python = python_of(folder)
    pip = [python, "-m", "pip", "install", "--timeout", "30", "--retries", "10", "--progress-bar", "raw"]
    with keep_awake.keep_awake("installing Cellpose"):
        try:
            if not os.path.isfile(python):
                run("Making its Python environment...", [getattr(sys, "_base_executable", None) or sys.executable, "-m", "venv",
                                                         os.path.join(folder, ".venv")])
            run("Preparing...", [python, "-m", "pip", "install", "--upgrade", "pip"])
            index = ["--index-url", CUDA_INDEX] if sys.platform != "darwin" and has_nvidia() else []
            run("Downloading PyTorch (step 1 of 3)...", pip + ["torch", "torchvision"] + index)
            run("Downloading Cellpose (step 2 of 3)...", pip + [CELLPOSE])
            model = os.path.join(folder, "models", MODEL)
            if os.path.exists(model) and os.path.getsize(model) != MODEL_BYTES:
                os.remove(model)                    # (broken off earlier: Cellpose would take it for the whole model)
            run("Downloading its model (step 3 of 3)...", [python, WORKER, "download"])
        finally:
            shutil.rmtree(os.path.join(folder, "tmp"), ignore_errors=True)
    if not installed(folder):
        raise RuntimeError("Everything was downloaded, but the model's file isn't the size expected.")


class Engine:
    """The running worker. detect() is called from one background thread at a time; close() from any."""

    def __init__(self, folder):
        self.folder, self.process, self.device, self.gpu = folder, None, "", False
        self.lock, self.closed = threading.Lock(), False

    def _start(self):
        env = _environment(self.folder)
        self.log = open(os.path.join(self.folder, "worker.log"), "w", encoding="utf-8")
        self.process = subprocess.Popen([python_of(self.folder), WORKER], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.log,
                                        env=env, creationflags=NO_WINDOW)
        hello = self._receive(self.process)
        self.device, self.gpu = hello["device"], hello["gpu"]

    def _receive(self, process):
        out = process.stdout
        head = out.read(4)
        data = out.read(struct.unpack("<I", head)[0]) if len(head) == 4 else b""
        if not data:
            if self.closed:
                raise Stopped()
            raise RuntimeError(f"Cellpose stopped working. What it said is in {os.path.join(self.folder, 'worker.log')}")
        return json.loads(data)

    def detect(self, stack, px_um, scale, min_um, max_um, more, progress=None):
        """As cells_simple.detect. Starts the worker the first time (some 10 seconds). Raises Stopped once close() was called."""
        import numpy as np
        with self.lock:
            if self.closed:
                raise Stopped()
            try:
                if self.process is None:
                    self._start()
                process = self.process
                if process is None:                     # (closed while it was starting)
                    raise Stopped()
                data = np.ascontiguousarray(stack)
                head = json.dumps({"shape": data.shape, "dtype": data.dtype.str, "px_um": px_um, "scale": scale, "min_um": min_um,
                                   "max_um": max_um, "cellprob": -float(more), "bytes": data.nbytes}).encode()
                pipe = process.stdin
                pipe.write(struct.pack("<I", len(head)) + head)
                pipe.write(memoryview(data).cast("B"))
                pipe.flush()
                while True:
                    answer = self._receive(process)
                    if "progress" in answer:
                        if progress is not None:
                            progress(answer["progress"])
                    elif "error" in answer:
                        raise RuntimeError(answer["error"])
                    else:
                        return answer["cells"]
            except OSError as e:
                if self.closed:
                    raise Stopped() from None
                raise RuntimeError(f"Cellpose stopped working ({e}). What it said is in {os.path.join(self.folder, 'worker.log')}") from e
            except Exception:
                if self.process is not None and self.process.poll() is not None:
                    self.process = None                 # (gone: started afresh the next time)
                raise

    def close(self):
        """End the worker (and give back the graphics card's memory)."""
        self.closed = True
        p, self.process = self.process, None
        if p is not None:
            p.kill()
            with contextlib.suppress(Exception):
                p.wait(5)

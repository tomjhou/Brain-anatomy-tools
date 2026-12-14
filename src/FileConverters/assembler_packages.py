"""Every library the section assembler uses, installed up front by run-assembler.bat in its console window (so the first run shows pip's
progress), before it starts the assembler itself with no console (pythonw.exe).

  python assembler_packages.py --check    exit code 1 if any is missing (quick: only looks for them, imports nothing)
  python assembler_packages.py            installs any that are missing; exit code 1 if a required one could not be installed,
                                          2 if only an optional one could not (the assembler works without it, less well)

The modules still install a missing library when they first need it (neuroinfo_stack.ensure_packages): that is now only a fallback, e.g.
for a run started some other way."""
import importlib.util
import sys

REQUIRED = {"numpy": "numpy", "imagecodecs": "imagecodecs", "cv2": "opencv-python", "PIL": "pillow", "tifffile": "tifffile"}
OPTIONAL = {                                    # (each one's absence only turns something off: see where they are used)
    "h5py": "h5py",                             # NeuroInfo case files (.h5)
    "czifile": "czifile",                       # Zeiss .czi slide scans (steps 1-3)
    "rasterio": "rasterio",                     # decoding just a window of a frame (faster section checks)
    "tkinterdnd2": "tkinterdnd2",               # dragging files in from Explorer
}


def missing(packages):
    return [pip for mod, pip in packages.items() if importlib.util.find_spec(mod) is None]


def main():
    if "--check" in sys.argv[1:]:
        return 1 if missing(REQUIRED) or missing(OPTIONAL) else 0
    import neuroinfo_stack as ns                # (installs numpy, imagecodecs and OpenCV as it is imported, and h5py)
    try:
        ns.ensure_packages(REQUIRED, exit_on_failure=False)
    except ImportError as e:
        print(f"\n{e}", flush=True)
        return 1
    failed = []
    for mod, pip in OPTIONAL.items():
        try:
            ns.ensure_packages({mod: pip}, exit_on_failure=False)
        except ImportError:
            failed.append(pip)
    if failed:
        print(f"\nCould not install {', '.join(failed)}. The section assembler works without "
              f"{'it' if len(failed) == 1 else 'them'}, with the parts that need {'it' if len(failed) == 1 else 'them'} turned off.",
              flush=True)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())

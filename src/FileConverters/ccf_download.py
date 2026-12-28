"""Step 6's own copy of the standard atlas (Allen CCF 2020, as the Allen Brain Cell atlas publishes it): the 25 um annotation volume
and the two tables naming its regions, about 3.7 MB in all, kept in ROOT. Downloaded the first time Step 6 needs it, and checked
against Allen's latest release about once a week after that (a newer version replaces the old one). Separate from the ABC atlas
browser's download on purpose: it is small, and this way neither program depends on the other. Standard library only (the packaged
Section Assembler doesn't have Allen's download library).

ROOT keeps the release's own layout, so atlas_slice finds the tables from the volume's path as it does in the ABC's cache:
  image_volumes/Allen-CCF-2020/<version>/annotation_25.nii.gz
  metadata/Allen-CCF-2020/<version>/views/parcellation_to_parcellation_term_membership_{acronym,name}.csv
and atlas.json: the release they come from, each file's path, size and hash, and when the release was last checked."""
import hashlib
import json
import os
import re
import threading
import time
import urllib.request
from pathlib import Path

ROOT = Path(os.environ.get("LOCALAPPDATA", os.path.expanduser("~"))) / "JhouLab" / "ccf_atlas"
BUCKET = "https://allen-brain-cell-atlas.s3.us-west-2.amazonaws.com/"
# (the manifest's directory, kind ("image_volumes" or "metadata"), file name and extension) of each file wanted
WANTED = {"annotation": ("Allen-CCF-2020", "image_volumes", "annotation_25", "nii.gz"),
          "acronym": ("Allen-CCF-2020", "metadata", "parcellation_to_parcellation_term_membership_acronym", "csv"),
          "name": ("Allen-CCF-2020", "metadata", "parcellation_to_parcellation_term_membership_name", "csv")}
CHECK_EVERY_S = 7 * 24 * 3600            # (how often the latest release is looked at, once there is a copy)
RETRY_AFTER_S = 10 * 60                  # (after a failed download: not tried again sooner, so an offline computer isn't slowed)
TIMEOUT_S = 60

_lock = threading.Lock()
_last_failure = [0.0, ""]                # (when the last download failed, and why)
_checking = [False]


def _state():
    try:
        s = json.loads((ROOT / "atlas.json").read_text(encoding="utf-8"))
        return s if isinstance(s, dict) else {}
    except (OSError, ValueError):
        return {}


def annotation_path():
    """The downloaded annotation volume, or None if there isn't one (yet)."""
    f = _state().get("files", {}).get("annotation")
    if not f:
        return None
    p = ROOT / f["relative_path"]
    return p if p.is_file() else None


def last_error():
    """Why the last download failed ("" if it didn't)."""
    return _last_failure[1]


def _get(url):
    req = urllib.request.Request(url, headers={"User-Agent": "Section-Assembler"})
    with urllib.request.urlopen(req, timeout=TIMEOUT_S) as r:
        return r.read()


def latest_release():
    """(release name, its manifest) of Allen's latest release."""
    listing = _get(BUCKET + "?list-type=2&prefix=releases/").decode("utf-8", "replace")
    names = sorted(re.findall(r"<Key>releases/([^/<]+)/manifest\.json</Key>", listing))
    if not names:
        raise OSError("no releases found in Allen's listing")
    return names[-1], json.loads(_get(f"{BUCKET}releases/{names[-1]}/manifest.json"))


def _entries(manifest):
    out = {}
    for key, (directory, kind, name, ext) in WANTED.items():
        e = manifest["file_listing"][directory][kind][name]["files"][ext]
        out[key] = {"relative_path": e["relative_path"], "url": e["url"], "size": int(e["size"]), "file_hash": e["file_hash"]}
    return out


def _md5(path):
    h = hashlib.md5()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def update(force=False):
    """Make the copy match Allen's latest release (downloading what is missing or changed, removing what is no longer used).
    Returns the annotation volume's path. Raises OSError (or ValueError) if it can't. Blocking: a few seconds, once."""
    with _lock:
        state = _state()
        have = annotation_path()
        if have is not None and not force and time.time() - state.get("checked", 0) < CHECK_EVERY_S:
            return have
        release, manifest = latest_release()
        files = _entries(manifest)
        for f in files.values():
            dest = ROOT / f["relative_path"]
            if dest.is_file() and dest.stat().st_size == f["size"] and _md5(dest) == f["file_hash"]:
                continue                             # (already here, as this release has it)
            dest.parent.mkdir(parents=True, exist_ok=True)
            part = dest.with_name(dest.name + ".part")
            part.write_bytes(_get(f["url"]))
            if part.stat().st_size != f["size"] or _md5(part) != f["file_hash"]:
                part.unlink(missing_ok=True)
                raise ValueError(f"{dest.name}: the download didn't match Allen's size and checksum")
            os.replace(part, dest)
        keep = {(ROOT / f["relative_path"]).resolve() for f in files.values()}
        for f in state.get("files", {}).values():    # (an older version's files: replaced)
            p = (ROOT / f.get("relative_path", "")).resolve()
            if p not in keep and p.is_file() and ROOT.resolve() in p.parents:
                p.unlink(missing_ok=True)
                for d in p.parents:                  # (and its folders, once empty)
                    if d == ROOT.resolve() or not d.is_dir() or any(d.iterdir()):
                        break
                    d.rmdir()
        (ROOT / "atlas.json").write_text(json.dumps({"release": release, "checked": time.time(),
                                                     "files": {k: {x: f[x] for x in ("relative_path", "size", "file_hash")}
                                                               for k, f in files.items()}}, indent=1), encoding="utf-8")
        _last_failure[:] = [0.0, ""]
        return ROOT / files["annotation"]["relative_path"]


def ensure():
    """The annotation volume's path: the copy that's here (looking for a newer release in the background, about once a week),
    else downloaded now (blocking). None if there's none and it can't be downloaded (not tried again for RETRY_AFTER_S)."""
    have = annotation_path()
    if have is not None:
        if time.time() - _state().get("checked", 0) >= CHECK_EVERY_S and not _checking[0]:
            _checking[0] = True

            def check():
                try:
                    update()
                except Exception as e:
                    print(f"Couldn't check for a newer atlas ({type(e).__name__}: {e}); the one here is used.", flush=True)
                finally:
                    _checking[0] = False
            threading.Thread(target=check, daemon=True, name="atlas-check").start()
        return have
    if time.time() - _last_failure[0] < RETRY_AFTER_S:
        return None
    try:
        print("Downloading the atlas (Allen CCF 2020, about 3.7 MB)...", flush=True)
        return update(force=True)
    except Exception as e:
        _last_failure[:] = [time.time(), f"{type(e).__name__}: {e}"]
        print(f"Couldn't download the atlas ({_last_failure[1]}).", flush=True)
        return None

#!/usr/bin/env python3
"""
marker_settings.py

Step 6's detection settings, kept in two places (detect_session uses both):

- On this computer, per JPX: its markers (name, colour, symbol, settings as last shown in C; no cells), so that Step 6 opened again
  has them (remembered / remember). Also the settings written with each export, by the exported _points.csv's SHA-256, so that the
  file brings them back wherever it is loaded from here. STORE_NAME, beside the shared settings file but not in it: this one is
  written often, and two of the programs writing the shared one at once could lose each other's entries.
- Beside each exported _points.csv: <name>_detection_settings.json (doc), for other computers and for reading. It is used only for
  the very file it was written with (the SHA-256 in it).

A channel is kept by its name too: a JPX exported again can have its channels in another order.
"""
import hashlib
import json
import os
import threading
import time
from pathlib import Path

import cell_detect as cd

STORE_NAME = "step6_detection_settings.json"
SUFFIX = "_detection_settings.json"
JPX_MAX, EXPORTS_MAX = 300, 300          # the newest kept
_lock = threading.Lock()


def _store_path():
    import atlas_view3d as v3
    return Path(v3.SETTINGS_FILE).with_name(STORE_NAME)


def _patiently(do):
    """do(), again for up to about a second while another program (e.g. a virus scanner) has the file open."""
    for wait in (0.01, 0.02, 0.05, 0.1, 0.2, 0.3, 0.4):
        try:
            return do()
        except PermissionError:
            time.sleep(wait)
    return do()


def _read_store(strict=False):
    """The store; empty if there is none or it is damaged. strict: OSError if it is there but could not be read."""
    try:
        data = json.loads(_patiently(lambda: _store_path().read_text(encoding="utf-8")))
    except (FileNotFoundError, ValueError):
        data = None
    except OSError:
        if strict:
            raise
        data = None
    data = data if isinstance(data, dict) else {}
    return {k: data[k] if isinstance(data.get(k), dict) else {} for k in ("jpx", "exports")}


def _put(part, key, value, most):
    """One entry written as the newest (value None: taken out); the file is replaced whole, never half written."""
    with _lock:
        try:
            data = _read_store(strict=True)
        except OSError:                      # (not written over as if it were empty)
            return
        if value is None and key not in data[part]:
            return
        data[part].pop(key, None)
        if value is not None:
            data[part][key] = value
        for old in list(data[part])[:-most]:
            del data[part][old]
        path = _store_path()
        tmp = path.with_name(f"{path.name}.{os.getpid()}.partial")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
            _patiently(lambda: os.replace(tmp, path))
        except OSError:                      # (only a convenience: never in the way of the work itself)
            try:
                tmp.unlink()
            except OSError:
                pass


def _key(jpx):
    return os.path.normcase(os.path.abspath(str(jpx)))


def _with_name(params, channels):
    c = int(params.get("channel", 0))
    return dict(params, channel_name=channels[c] if 0 <= c < len(channels) else "")


def _params(saved, channels):
    """Saved settings as Params.as_dict, the channel found by its name (no such name here: by its place); None if unreadable."""
    try:
        q = cd.Params.from_dict(saved).as_dict()
    except (TypeError, ValueError, AttributeError):
        return None
    name, c = saved.get("channel_name"), q["channel"]
    if name and not (0 <= c < len(channels) and channels[c] == name) and name in channels:
        q["channel"] = channels.index(name)
    elif channels and not 0 <= c < len(channels):
        q["channel"] = 0
    return q


# ---- per JPX -----------------------------------------------------------------------------------------------------------
def remembered(jpx, channels):
    """([{"name", "color", "symbol", "params"}], the selected one's number) as last left for this JPX; ([], 0) if never."""
    d = _read_store()["jpx"].get(_key(jpx))
    out, active = [], 0
    for i, m in enumerate(d.get("markers") or [] if isinstance(d, dict) else []):
        q = _params(m.get("params"), channels) if isinstance(m, dict) and m.get("params") else None
        if q and m.get("name"):
            if i == d.get("active"):
                active = len(out)
            out.append({"name": str(m["name"]), "color": str(m.get("color")), "symbol": str(m.get("symbol")), "params": q})
    return out, active


def snapshot(markers, active, channels):
    """What remember writes: the markers that have settings (None: none has)."""
    ms = [m for m in markers if m["params"]]
    if not ms:
        return None
    return {"markers": [{"name": m["name"], "color": m["color"], "symbol": m["symbol"], "params": _with_name(m["params"], channels)}
                        for m in ms],
            "active": next((i for i, m in enumerate(ms) if m["id"] == active), 0)}


def remember(jpx, snap):
    _put("jpx", _key(jpx), snap, JPX_MAX)


# ---- with an export ---------------------------------------------------------------------------------------------------
def sha(data):
    return hashlib.sha256(data).hexdigest()


def beside(points_csv):
    """The settings file's path for a _points.csv's."""
    p = Path(points_csv)
    return p.with_name(p.name[:-4].removesuffix("_points") + SUFFIX)


def doc(points_name, points_sha, groups, channels, always=False):
    """The settings file's contents, None if no marker's settings are known (always: also then, for the names and colours). groups: [(marker, its settings [(params, sections)],
    its cells)]."""
    ms = [{"name": m["name"], "color": m.get("color"), "symbol": m.get("symbol"), "cells": int(n), "settings": [{"sections": k, **_with_name(q, channels)} for q, k in found]}
          for m, found, n in groups]
    if not always and not any(m["settings"] for m in ms):
        return None
    return {"what": "The cell detection settings of the Section Assembler (Step 6) that found the cells in the file named here",
            "points_file": points_name, "points_sha256": points_sha, "markers": ms}


def remember_export(d):
    _put("exports", d["points_sha256"], d, EXPORTS_MAX)


def _name_key(name):
    """A marker's name as it comes back from a _points.csv: latin-1, read as UTF-8 and split at commas by the page."""
    s = str(name).split(",")[0].replace('"', "")
    return " ".join("".join(c if ord(c) < 128 else "?" for c in s).split())


def of_file(points_name, points_sha, folders, channels):
    """(look, marker): look(marker name) -> the settings most of its cells in this _points.csv were found with, or None;
    marker(name) -> {"name" (as it was typed: the .csv's is latin-1), "color", "symbol"} or None. Looked for here, then
    beside it: the page knows only the file's name, so in the folders it is likely in."""
    d = _read_store()["exports"].get(points_sha)
    for f in dict.fromkeys(map(Path, folders)) if not isinstance(d, dict) else ():
        try:
            got = json.loads(beside(f / os.path.basename(str(points_name))).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(got, dict) and got.get("points_sha256") == points_sha:
            d = got
            break
    known, looks = {}, {}
    for m in d.get("markers") or [] if isinstance(d, dict) else []:
        try:
            best = max(m["settings"], key=lambda s: s.get("sections", 0), default=None)
            k = _name_key(m["name"])
        except (KeyError, TypeError, AttributeError):
            continue
        looks[k] = None if k in known else {"name": str(m["name"]), "color": m.get("color"), "symbol": m.get("symbol")}
        known[k] = None if k in known or not best else _params(best, channels)      # (two names alike by now: neither)
    return lambda name: known.get(_name_key(name)), lambda name: looks.get(_name_key(name))

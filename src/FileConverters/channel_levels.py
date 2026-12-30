"""Step 6's own channel display: which channels are shown, their colours, and their black and white levels, for the colour pictures of
every section (the 3D textures, the 2D picture, frame_tiles' sharper tiles). Set in the page's "Channels" window (2D
toolbar; atlas_page/js/channels.js). One set for all sections, kept per JPX in the settings file (SETTINGS_KEY), apart
from Step 4's own (the aligner's channel settings, which only give the starting levels the first time). The colours are
only for showing them here: the stack's own channel colours (stack.channel_info, which the JPX export writes) stay as they are.

Sections scanned with different exposures (user, 2026-12-30: two scans merged, odd and even sections; seen side by side in the
sagittal view, every other ribbon was much brighter): the XLEF viewer's black and white levels, saved in each section's
.xlif, say how they compare (its "Equalize net exposure"). The one set of levels here is then in the units of a reference section,
and each section's picture is coloured by them turned into its own (section_scales, _levels_of). Only how it is shown: the pixels, the JPX
and cell detection are as they were. On when the sections' levels differ; the Channels window's "Match sections" turns it
off, kept per JPX (MATCH_KEY).

A change re-makes the pictures here (they are coloured in Python): the section the page shows first, then the others,
each sent again as it is made (a newer change stops the older pass); frame_tiles' tiles are made again too (their key
carries the levels' number, `gen`, which the page puts in their URLs).

Routes (on the view):  GET /channels         {available, channels [{name, color}], levels [[shown, low, high]], max, gen}
                       GET /channels/hist?id  per channel {top, counts}: the histogram of that section's picture (0..top)
                       (match in GET /channels: true / false, or null when there is nothing to match)
                       POST /channels          {op: "match", on, id} | {op: "set", levels, colors?, id} | {op: "auto", id} | {op: "reset", id}
                                               (colors: per channel "#rrggbb"; reset: the starting levels and colours)
"""
import json
import os
import threading
from pathlib import Path

import numpy as np

SETTINGS_KEY = "step6_levels"            # {normcased JPX path: [[shown, low, high], ...]}
COLORS_KEY = "step6_colors"             # {normcased JPX path: ["#rrggbb", ...]}
MATCH_KEY = "step6_match_sections"      # {normcased JPX path: false}: "Match sections" turned off
HIST_BINS = 128
SAVE_DELAY_S = 1.0                       # (a drag sends many changes: saved once it settles)


def _jpx_key(stack):
    import atlas_view3d as v3
    p = v3.stack_jpx(stack)
    return os.path.normcase(os.path.abspath(str(p))) if p else ""


def remembered(stack):
    """This JPX's Step 6 levels as last set (the shown flags are not used: every channel starts shown), or None (never set, or another number of channels)."""
    import atlas_view3d as v3
    key = _jpx_key(stack)
    known = v3._read_settings().get(SETTINGS_KEY, {})
    levels = known.get(key) if key and isinstance(known, dict) else None
    try:
        n = len(stack.channel_info) or int(stack.channels)
        if levels and len(levels) == n:
            return [(bool(v), float(lo), float(hi)) for v, lo, hi in levels]
    except (TypeError, ValueError):
        pass
    return None


def remembered_colors(stack):
    """This JPX's Step 6 channel colours as last set [(r, g, b)], or None."""
    import atlas_view3d as v3
    key = _jpx_key(stack)
    known = v3._read_settings().get(COLORS_KEY, {})
    cols = known.get(key) if key and isinstance(known, dict) else None
    try:
        if cols and len(cols) == len(stack.channel_info):
            return [_rgb(c) for c in cols]
    except (TypeError, ValueError):
        pass
    return None


def _rgb(c):
    """'#rrggbb' or (r, g, b) -> (r, g, b) ints 0..255 (ValueError if neither)."""
    if isinstance(c, str):
        s = c.strip().lstrip("#")
        if len(s) != 6:
            raise ValueError(c)
        return tuple(int(s[i:i + 2], 16) for i in (0, 2, 4))
    r, g, b = (int(x) for x in list(c)[:3])
    return tuple(max(0, min(255, x)) for x in (r, g, b))


def _hex(rgb):
    return "#%02x%02x%02x" % tuple(int(x) for x in rgb[:3])


def _save(stack, levels, colors=None):
    import atlas_view3d as v3
    key = _jpx_key(stack)
    if not key:
        return
    data = v3._read_settings()
    known = data.get(SETTINGS_KEY)
    known = known if isinstance(known, dict) else {}
    known[key] = [[bool(v), float(lo), float(hi)] for v, lo, hi in levels]
    data[SETTINGS_KEY] = known
    if colors is not None:
        kc = data.get(COLORS_KEY)
        kc = kc if isinstance(kc, dict) else {}
        kc[key] = [_hex(c) for c in colors]
        data[COLORS_KEY] = kc
    try:
        Path(v3.SETTINGS_FILE).parent.mkdir(parents=True, exist_ok=True)
        Path(v3.SETTINGS_FILE).write_text(json.dumps(data, indent=1), encoding="utf-8")
    except OSError:
        pass


def _save_match(stack, on):
    import atlas_view3d as v3
    key = _jpx_key(stack)
    if not key:
        return
    data = v3._read_settings()
    known = data.get(MATCH_KEY)
    known = known if isinstance(known, dict) else {}
    if on:
        known.pop(key, None)
    else:
        known[key] = False
    data[MATCH_KEY] = known
    try:
        Path(v3.SETTINGS_FILE).write_text(json.dumps(data, indent=1), encoding="utf-8")
    except OSError:
        pass


def section_scales(levels):
    """{key: [(gain, black, reference's black)] per channel} from each section's [(black, white, largest value, light)] per
    channel: a value v of the section shows as the reference's (v - black) / gain + reference's black. {} if all are alike (or
    fewer than two). The reference, for each channel, is the middle one by white level (of those below the slider's end). A
    white level at the slider's end was cut short there: the recorded exposures then say how much brighter the section is, if they can be compared."""
    levels = {k: v for k, v in levels.items() if v}
    if len(levels) < 2:
        return {}
    n = min(len(v) for v in levels.values())
    out = {k: [] for k in levels}
    for c in range(n):
        rows = {k: v[c] for k, v in levels.items()}
        free = sorted((r for r in rows.values() if r[1] < r[2]), key=lambda r: r[1] - r[0]) or \
            sorted(rows.values(), key=lambda r: r[1] - r[0])
        rb, rw, rtop, rlight = free[(len(free) - 1) // 2]
        for k, (b, w, top, light) in rows.items():
            gain = max(w - b, 1.0) / max(rw - rb, 1.0)
            if w >= top and rw < rtop and light and rlight and light[1] == rlight[1]:
                gain = max(gain, light[0] / rlight[0])
            out[k].append((gain, b, rb))
    if all(abs(g - 1) < 0.005 and abs(b - rb) < 1 for v in out.values() for g, b, rb in v):
        return {}
    return out


class ChannelLevels:
    """Attached to a StackInAtlas (sia.channel_levels): sets sia.colorize from the levels (this JPX's remembered Step 6
    levels, else `default`) and serves the page's Channels window. tiles_of() -> the view's FrameTiles, or None."""

    def __init__(self, sia, default, tiles_of=None):
        self.sia, self.stack = sia, sia.stack
        self.tiles_of = tiles_of or (lambda: getattr(sia, "frame_tiles", None))
        self.lock = threading.Lock()
        self.resend_lock = threading.Lock()                # (one pass at a time: an older one can't send after a newer)
        self.default = [(True, float(lo), float(hi)) for _, lo, hi in default]   # (every channel shown at the start)
        self.levels = [(True, lo, hi) for _, lo, hi in (remembered(self.stack) or self.default)]
        self.default_colors = [tuple(int(x) for x in c.color[:3]) for c in self.stack.channel_info]
        self.colors = remembered_colors(self.stack) or list(self.default_colors)
        self.gen = 0
        self.save_timer = None
        self.scales = None                                 # (section_scales by frame; read when first needed: _scales)
        self.scales_lock = threading.Lock()
        import atlas_view3d as v3
        known = v3._read_settings().get(MATCH_KEY)
        self.match = not (isinstance(known, dict) and known.get(_jpx_key(self.stack)) is False)
        sia.channel_levels = self
        sia.levels_gen = 0
        self._colour()
        sia.view.routes[("GET", "/channels")] = self.info
        sia.view.routes[("GET", "/channels/hist")] = self.hist
        sia.view.routes[("POST", "/channels")] = self.handle

    @property
    def max_level(self):
        return float(2 ** int(getattr(self.stack, "bit_depth", 16) or 16) - 1)

    def _colour(self):
        import atlas_step5
        from types import SimpleNamespace
        self.sia.colorize = atlas_step5.colorizer(self.levels, [SimpleNamespace(color=c) for c in self.colors])

    def _scales(self):
        """section_scales of the stack's sections by frame, from their .xlif files (the first call reads them: some seconds on a
        network drive, so only from worker threads). A section whose file is missing or isn't Leica's is shown by the levels as they are."""
        with self.scales_lock:
            if self.scales is None:
                from concurrent.futures import ThreadPoolExecutor
                n = len(self.stack.channel_info)

                def read(sec):
                    try:
                        import leica_images
                        got = leica_images.saved_levels(sec.source_path)
                        return got if len(got) == n else None
                    except Exception as e:                 # (shown as the others are)
                        print(f"channel_levels: {sec.name}: its saved levels couldn't be read ({e})", flush=True)
                        return None
                secs = [s for s in self.stack.sections if not s.placeholder and s.source_path
                        and s.source_path.lower().endswith(".xlif") and os.path.isfile(s.source_path)]
                found = {}
                if secs:
                    with ThreadPoolExecutor(8) as pool:
                        found = dict(zip([s.frame for s in secs], pool.map(read, secs)))
                self.scales = section_scales(found)
            return self.scales

    def _scale_of(self, frame):
        """This section's [(gain, black, reference's black)] per channel, or None (nothing to match, or turned off)."""
        if not self.match:
            return None
        try:
            return self._scales().get(int(frame))
        except (TypeError, ValueError):
            return None

    def _levels_of(self, frame, levels):
        s = self._scale_of(frame)
        if s is None:
            return levels
        return [(v, b + (lo - rb) * g, b + (hi - rb) * g) for (v, lo, hi), (g, b, rb) in zip(levels, s)]

    def _as_reference(self, frame, levels):
        """Levels in this section's own values, in the reference's (the other way round from _levels_of)."""
        s = self._scale_of(frame)
        if s is None:
            return levels
        out = [(v, max(0.0, (lo - b) / g + rb), (hi - b) / g + rb) for (v, lo, hi), (g, b, rb) in zip(levels, s)]
        return [(v, lo, min(self.max_level, max(hi, lo + 1))) for v, lo, hi in out]

    def colorize_of(self, frame):
        """The colorize for one section's picture: the levels, made up for its exposure."""
        import atlas_step5
        from types import SimpleNamespace
        with self.lock:
            levels, colors = list(self.levels), list(self.colors)
        return atlas_step5.colorizer(self._levels_of(frame, levels), [SimpleNamespace(color=c) for c in colors])

    def colorize(self):
        """The colorize for these levels (for a host that makes sia.colorize again, e.g. atlas_step5._build)."""
        return self.sia.colorize

    # ---- routes ----------------------------------------------------------------------------------------------------
    def info(self, query=None, data=None):
        with self.lock:
            levels = [[bool(v), float(lo), float(hi)] for v, lo, hi in self.levels]
            gen = self.gen
            colors = list(self.colors)
        chans = [{"name": c.name, "color": _hex(k)} for c, k in zip(self.stack.channel_info, colors)]
        return {"available": True, "channels": chans, "levels": levels, "max": self.max_level, "gen": gen,
                "match": self.match if self._scales() else None}

    def _picture(self, sid):
        try:
            pv = self.sia.previews.get(int(sid))
        except (TypeError, ValueError):
            pv = None
        return None if pv is None else pv[0]

    def hist(self, query, data=None):
        sid = (query or {}).get("id")
        img = self._picture(sid)
        if img is None:
            return {"channels": []}
        scale = self._scale_of(sid)
        if img.ndim == 2:
            img = img[..., None]
        out = []
        with self.lock:
            levels = list(self.levels)
        for c in range(img.shape[2]):
            v = img[..., c]
            v = v[v > 0]
            if scale is not None and c < len(scale):       # (in the reference's values, as the levels are)
                g, b, rb = scale[c]
                v = np.maximum((v.astype(np.float32) - b) / g + rb, 0)
            hi = levels[c][2] if c < len(levels) else 0
            top = float(np.percentile(v, 99.9)) * 1.5 if v.size else self.max_level
            top = min(self.max_level, max(top, hi * 1.1, 16.0))
            counts, _ = np.histogram(v, bins=HIST_BINS, range=(0, top))
            out.append({"top": top, "counts": counts.astype(int).tolist()})
        return {"channels": out}

    def handle(self, query, data):
        data = data or {}
        op = data.get("op")
        n = len(self.stack.channel_info)
        colors = None
        if op == "set":
            try:
                levels = [(bool(v), float(lo), float(hi)) for v, lo, hi in data.get("levels") or []]
            except (TypeError, ValueError):
                return {"error": "bad levels"}
            if len(levels) != n:
                return {"error": f"{len(levels)} channels' levels for {n} channels"}
            levels = [(v, max(0.0, lo), max(hi, lo + 1)) for v, lo, hi in levels]
            if data.get("colors") is not None:
                try:
                    colors = [_rgb(c) for c in data["colors"]]
                except (TypeError, ValueError):
                    return {"error": "bad colours"}
                if len(colors) != n:
                    return {"error": f"{len(colors)} colours for {n} channels"}
        elif op == "auto":
            img = self._picture(data.get("id"))
            if img is None:
                return {"error": "this section's picture is not in yet"}
            import atlas_step5
            if img.ndim == 2:
                img = img[..., None]
            auto = self._as_reference(data.get("id"), atlas_step5.auto_levels(img, self.max_level))
            with self.lock:
                levels = [(self.levels[c][0], lo, hi) for c, (_, lo, hi) in enumerate(auto[:n])]
        elif op == "match":
            self.match = bool(data.get("on"))
            _save_match(self.stack, self.match)
            with self.lock:
                levels = list(self.levels)
        elif op == "reset":
            levels, colors = list(self.default), list(self.default_colors)
        else:
            return {"error": f"unknown op {op!r}"}
        self.apply(levels, first=data.get("id"), colors=colors)
        return self.info()

    # ---- a change ----------------------------------------------------------------------------------------------------
    def apply(self, levels, first=None, colors=None):
        """New levels: the pictures coloured by them from now on, the page told, and every section's picture made again
        (`first`, the section shown in 2D, first), off this thread; saved a moment later."""
        with self.lock:
            self.levels = [tuple(x) for x in levels]
            if colors is not None:
                self.colors = [tuple(c) for c in colors]
            self.gen += 1
            gen = self.gen
            self._colour()
            self.sia.levels_gen = gen
        tiles = self.tiles_of()
        if tiles is not None:
            with tiles.lock:
                tiles.pngs.clear()
        self.sia.view._broadcast({"kind": "levels", "gen": gen,
                                  "levels": [[bool(v), float(lo), float(hi)] for v, lo, hi in self.levels],
                                  "colors": [_hex(c) for c in self.colors], "match": self.match if self._scales() else None})
        threading.Thread(target=self._resend, args=(gen, first), daemon=True, name="levels-resend").start()
        if self.save_timer is not None:
            self.save_timer.cancel()
        self.save_timer = threading.Timer(SAVE_DELAY_S, lambda: _save(self.stack, self.levels, self.colors))
        self.save_timer.daemon = True
        self.save_timer.start()

    def _resend(self, gen, first):
        sent = set(getattr(self.sia, "_sent", {}))
        secs = [s for s in self.stack.sections if str(s.frame) in sent]
        secs.sort(key=lambda s: str(s.frame) != str(first))               # (the one shown in 2D first)
        with self.resend_lock:
            for sec in secs:
                if self.gen != gen:
                    return                                                # (newer levels: their own pass does the rest)
                try:
                    self.sia.add([sec])
                except Exception as e:                                    # (shown, not raised: a worker thread)
                    print(f"channel_levels: section {sec.frame}: {e}", flush=True)

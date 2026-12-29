"""A .jpx stack written anew with one more channel, made by subtracting one of its channels from another (the XLEF viewer's Subtract
channels, on a .jpx), or with that channel in the place of the one it was made from. For NeuroInfo, which opens such a file (5 channels:
tried 2026-12-29). The original is only read.

All of a section's channels are in one codestream, so every section is compressed again, at a higher quality than the Section
Assembler's (QUALITY_DB): the channels that were there change by about half a count on average. At its 60 dB they changed by 2 to 5, and
the file was 2/3 the size (a 4096 x 4096 part of a real section, 12 bits, 2026-12-29).

The Section Assembler's description of the stack goes along (its sections' names, scans and alignment), but its scans don't have the new
channel: a section that is edited there afterwards is drawn from them without it."""
import json
import os
import threading
import types

import numpy as np

import channel_subtract
import jpx_reader
import jpx_write               # (in FileConverters)

QUALITY_DB = 70.0
GROWTH = 2.0                   # how much larger a channel gets, at most, with that quality (1.5 measured)
MAX_FRAME = 2 ** 32            # bytes of a section, all its channels, uncompressed: imagecodecs.jpeg2k_encode takes no more
SECONDS_PER_VALUE = 15 / 1.5e9        # (a section of 21712 x 13728 with 5 channels: about 15 s, on 20 cores)


class Cancelled(Exception):
    """The user stopped the job."""


def channels_after(stack, replace):
    return stack.sizes[0][2] + (not replace)


def why_not(stack, replace):
    """None if it can be written, else why not."""
    if len({s[:4] for s in stack.sizes}) > 1:
        return "its sections differ in size or channels"
    w, h, n, bits, _ = stack.sizes[0]
    if w * h * channels_after(stack, replace) * (1 if bits <= 8 else 2) >= MAX_FRAME:
        return f"its sections are too large to compress with {channels_after(stack, replace)} channels"
    return None


def needed_bytes(stack, replace):
    """About how large the new file gets, at most."""
    n = stack.sizes[0][2]
    return int(sum(stack.streams[at][1] for at, _ in stack.sections) / n * channels_after(stack, replace) * GROWTH)


def seconds(stack, replace):
    """About how long it takes."""
    w, h = stack.sizes[0][:2]
    return len(stack.sections) * w * h * channels_after(stack, replace) * SECONDS_PER_VALUE


def plain_name(name):
    """A channel's name without what would break the XMP (NeuroInfo's and the Section Assembler's readers take it as it is written)."""
    return " ".join(name.replace("&", " and ").replace('"', "''").replace("<", "(").replace(">", ")").split())


class Job:
    """base, adjust: the channels' numbers; amount, backgrounds {codestream: the adjustment channel's; None: estimated}, shift: as in
    channel_subtract; replace: the new channel takes the base channel's place; name, color (r, g, b): the new channel's. run() writes the
    file, or raises (Cancelled, if self.cancel was set): then there is none, or the one that was there before."""

    def __init__(self, path, out_path, base, adjust, amount, name, color, backgrounds=None, shift=(0, 0), replace=False, top=None):
        self.path, self.out_path = path, out_path
        self.base, self.adjust, self.amount, self.shift, self.replace = base, adjust, amount, tuple(shift), replace
        self.name, self.color, self.backgrounds, self.top = plain_name(name), tuple(color), dict(backgrounds or {}), top
        self.cancel = threading.Event()
        self.done, self.total, self.where = 0.0, 1, ""

    def _step(self, k, part, what):
        if self.cancel.is_set():
            raise Cancelled()
        self.done = k + part
        self.where = f"{self.stack.sections[k][1]}: {what}   (section {k + 1} of {self.total})"

    def run(self):
        if os.path.normcase(os.path.abspath(self.path)) == os.path.normcase(os.path.abspath(self.out_path)):
            raise ValueError("the new stack can't take the place of the one it is made from")
        s = self.stack = jpx_reader.Stack(self.path)          # (its own: the viewer's keeps what is on screen)
        reason = why_not(s, self.replace)
        if reason:
            raise ValueError(reason)
        self.total = len(s.sections)
        w, h, n = s.sizes[0][:3]
        info = [types.SimpleNamespace(name=s.raw_names[c] if c < len(s.raw_names) else f"channel {c}",
                                      color=s.colors[c] if c < len(s.colors) else (255, 255, 255)) for c in range(n)]
        new = types.SimpleNamespace(name=self.name, color=self.color)
        info = [new if c == self.base else i for c, i in enumerate(info)] if self.replace else info + [new]
        for k, (at, _) in enumerate(s.sections):              # (first: the file says which were used)
            if self.backgrounds.get(at) is None:
                self._step(0, 0, "measuring the backgrounds")
                self.backgrounds[at] = channel_subtract.find_background(s.level(at, min(3, s.sizes[at][4]))[..., self.adjust])
        making = self.out_path + ".making"
        try:
            jpx_write.write_jpx_new([lambda k=k: self._section(k) for k in range(self.total)], making, w, h, info, s.pixel_um or 0.0,
                                    self._aligner(len(info)), s.spacing_um or 0.0)
            back = jpx_reader.Stack(making)
            if len(back.streams) != self.total or {z[:3] for z in back.sizes} != {(w, h, len(info))}:
                raise ValueError("the new file did not read back as written")
            os.replace(making, self.out_path)
        finally:
            if os.path.exists(making):
                os.remove(making)
        return self.out_path

    def _section(self, k):
        """Section k's new codestream."""
        s, at = self.stack, self.stack.sections[k][0]
        self._step(k, 0, "reading")
        s.let_go()
        a = s.level(at, 0)
        s.let_go()                                            # (gigabytes: not kept longer than needed)
        self._step(k, 0.2, "subtracting")
        base, adjust = a[..., self.base], a[..., self.adjust]
        new = channel_subtract.subtract_plane(base, adjust, self.amount, self.backgrounds[at], self.top or np.iinfo(a.dtype).max, self.shift, self.cancel.is_set)
        self._step(k, 0.3, "subtracting")
        h, w, n = a.shape
        if self.replace:
            out = a if a.flags.writeable else a.copy()
            columns = {self.base: new}
        else:
            out = np.empty((h, w, n + 1), a.dtype)
            columns = {n: new}

        def part(r, m):
            if out is not a and not self.replace:
                out[r:r + m, :, :n] = a[r:r + m]
            for c, v in columns.items():
                out[r:r + m, :, c] = v[r:r + m]
        channel_subtract.in_rows(part, h)
        del a, base, adjust, new, columns
        self._step(k, 0.4, "compressing")
        stream = jpx_write.encode_frame(out, QUALITY_DB)
        self._step(k, 1, "writing")
        return stream

    def _aligner(self, n):
        """The Section Assembler's description of the stack (none, if this one has none), for the new file: its sections in the same order,
        now each the codestream of its place."""
        s = self.stack
        if not s.aligner:
            return []
        doc = json.loads(s.aligner.decode("utf-8"))
        frames = [k if d.get("frame", -1) < 0 else d["frame"] for k, d in enumerate(doc.get("sections", []))]
        if frames != [at for at, _ in s.sections]:            # (it doesn't fit the pictures: see jpx_reader.Stack._sections)
            return []
        old, new = os.path.dirname(os.path.abspath(self.path)), os.path.dirname(os.path.abspath(self.out_path))
        for k, d in enumerate(doc["sections"]):
            d["frame"] = k
            if d.get("source_relative"):
                try:
                    d["source_relative"] = os.path.relpath(os.path.join(old, d["source_relative"]), new).replace("\\", "/")
                except ValueError:                            # (another drive: the whole path is there too)
                    d["source_relative"] = ""
        doc["channels"] = n
        names = s.names + [f"channel {c}" for c in range(len(s.names), s.sizes[0][2])]
        doc.setdefault("subtracted_channels", []).append(
            {"name": self.name, "base": names[self.base], "minus": names[self.adjust], "amount": self.amount, "shift": list(self.shift),
             "background": [self.backgrounds.get(at) for at, _ in s.sections], "in_place_of_base": self.replace})
        return [jpx_reader.ALIGNER_UUID + json.dumps(doc).encode("utf-8")]

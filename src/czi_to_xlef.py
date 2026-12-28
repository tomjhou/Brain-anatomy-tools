"""A Zeiss .czi saved as an .xlef experiment (File > Save as .xlef), so that what works only on LAS X's files (new channels made by
subtraction, ...) works on it. The .czi is only read.

Laid out as lif_to_xlef lays out a .lif's copy (see its notes), with each scene an image of the experiment:
    <name>/<name>.xlef, <name>/Metadata/<scene>.xlif, <name>/<scene>--Z00--C00.tif ...
and with reduced copies, made as the pixels go by (they are read once), just as Make pyramids makes them and where it puts them:
    <name>/<name>_pyramid/Pyramid/ ...       (so the viewer decodes them as its own: see xlef_viewer.pyramid_made_here)
The pixels are the .czi's own values, a tile's over the one before it where they overlap (as they are shown: see czi_reader). The metadata
is new, and says only what is known: size, pixel size, z step, and each channel's name (as its dye), color map, bit depth and contrast."""

import os
import types
import uuid
import xml.etree.ElementTree as ET

import numpy as np
import tifffile

import czi_reader
import lif_to_xlef
import xlef_pyramids
from lif_to_xlef import Cancelled           # noqa: F401  (raised by run)

BAND_ROWS = 2048                # rows read at a time, about (a scan's tiles are 2040 high)


def picture(entry):
    """What of a .czi's ImageEntry the copy is made from, as it is now (the viewer's own object may change while the copy is made)."""
    return types.SimpleNamespace(index=entry.vsi[1], name=entry.name, width=entry.width, height=entry.height, nz=entry.nz,
                                 pixel_um=entry.pixel_um, z_um=entry.z_um, dtype=np.dtype(entry.vsi_dtype),
                                 channels=[types.SimpleNamespace(name=c.name, lut=c.lut, max_value=c.max_value, black=c.black, white=c.white)
                                           for c in entry.channels])


def _values(p):
    return p.width * p.height * p.nz * len(p.channels)


def has_pyramid(p):
    return max(p.width, p.height) > xlef_pyramids.MIN_IMAGE


def needed_bytes(pictures):
    """What the copy takes on disk (uncompressed, and 8-bit reduced copies: 1/4 + 1/16 + ... of the pixels)."""
    return sum(_values(p) * p.dtype.itemsize + (_values(p) // 3 if has_pyramid(p) else 0) for p in pictures)


def _element(p, stem, meta, files):
    """The image's <Element>, as LAS X writes one, less what it says of the microscope. files: {(z, c): TIFF}."""
    plane = p.width * p.height * p.dtype.itemsize
    el = ET.Element("Element", {"Name": p.name, "Visibility": "1", "CopyOption": "1", "UniqueID": str(uuid.uuid4())})
    image = ET.SubElement(ET.SubElement(el, "Data"), "Image", {"TextDescription": ""})
    desc = ET.SubElement(image, "ImageDescription")
    chans, dims = ET.SubElement(desc, "Channels"), ET.SubElement(desc, "Dimensions")
    for c, ch in enumerate(p.channels):
        d = ET.SubElement(chans, "ChannelDescription", {
            "DataType": "0", "ChannelTag": "0", "Resolution": str(int(ch.max_value).bit_length()), "NameOfMeasuredQuantity": "",
            "Min": "0.000000e+00", "Max": f"{ch.max_value:.6e}", "Unit": "", "LUTName": ch.lut, "IsLUTInverted": "0",
            "BytesInc": str(c * p.nz * plane), "BitInc": "0"})
        prop = ET.SubElement(d, "ChannelProperty")
        ET.SubElement(prop, "Key").text = "DyeName"
        ET.SubElement(prop, "Value").text = ch.name

    def dim(number, n, um, step):       # (LAS X's Length: from the first pixel's centre to the last's)
        ET.SubElement(dims, "DimensionDescription", {
            "DimID": number, "NumberOfElements": str(n), "Origin": "0.000000e+00", "Length": f"{(um or 0) * 1e-6 * (n - 1):.9e}",
            "Unit": "m", "BitInc": "0", "BytesInc": str(step)})
    dim("1", p.width, p.pixel_um, p.dtype.itemsize)
    dim("2", p.height, p.pixel_um, p.width * p.dtype.itemsize)
    if p.nz > 1:
        dim("3", p.nz, p.z_um, plane)
    scaling = ET.SubElement(image, "Attachment", {"Name": "ViewerScaling", "Application": "LAS AF", "Version": "1.0"})
    for ch in p.channels:
        ET.SubElement(scaling, "ChannelScalingInfo", {
            "BackgroundLutName": "", "BlackValue": f"{ch.black / ch.max_value:.12f}", "WhiteValue": f"{ch.white / ch.max_value:.12f}",
            "GammaValue": "1.0000000000", "Automatic": "0"})
    mem = ET.SubElement(el, "Memory", {"Size": str(plane * p.nz * len(p.channels)), "MemoryBlockID": ""})
    for c in range(len(p.channels)):
        for z in range(p.nz):
            ET.SubElement(mem, "Frame", {"File": lif_to_xlef._ref(files[(z, c)], meta), "Offset": str((c * p.nz + z) * plane),
                                         "Size": str(plane), "UUID": str(uuid.uuid4())})
    ET.SubElement(el, "Children")
    return el


class Job(lif_to_xlef.Job):
    """Save the .czi at `path` as an .xlef, as lif_to_xlef.Job does a .lif (progress, cancel, xlef_path, run: see there). pictures: its
    images (see picture). written[scene's index] is each one's new .xlif."""

    def __init__(self, path, pictures, progress=None, cancel=None, xlef_path=None):
        super().__init__(path, progress, cancel, xlef_path)
        self.pictures = list(pictures)
        self.big = []                   # names of the images with planes too big for a classic TIFF

    def _write_all(self):
        self.total = sum(_values(p) * p.dtype.itemsize for p in self.pictures)
        self._make_dir(self.folder)
        # (its own opening of the file, and memory of tiles: the viewer's stays quick for what is on screen)
        self.source = czi_reader.CziSlide(self.lif_path)
        self.levels = xlef_pyramids.Job(self.xlef, [], None)            # (for the names and metadata of the reduced copies)
        self._unique(self.folder, os.path.basename(self.levels.folder))
        self._unique(self.folder, lif_to_xlef.META)
        refs = []
        for p in self.pictures:
            el = self._write_picture(p)
            refs.append((self.written[p.index], el.get("UniqueID")))
        top = ET.Element("Element", {"Name": os.path.basename(self.xlef), "Visibility": "1", "CopyOption": "1",
                                     "UniqueID": str(uuid.uuid4())})
        ET.SubElement(ET.SubElement(top, "Data"), "Experiment", {"Path": self.xlef, "IsSavedFlag": "1"})
        ET.SubElement(top, "Memory", {"Size": "0", "MemoryBlockID": ""})
        self._set_children(top, refs, self.folder)
        self.check_cancelled()
        self._save(self.xlef, lif_to_xlef.xml_text(top))

    def _write_picture(self, p):
        stem = self._unique(self.folder, lif_to_xlef.safe_name(p.name))
        meta = os.path.join(self.folder, lif_to_xlef.META)
        xlif = os.path.join(meta, stem + ".xlif")
        files = {(z, c): os.path.join(self.folder, lif_to_xlef.tiff_name(stem, c, z, p.nz, len(p.channels)))
                 for c in range(len(p.channels)) for z in range(p.nz)}
        sizes = xlef_pyramids.level_sizes(p.width, p.height) if has_pyramid(p) else []
        entry = types.SimpleNamespace(xlif_path=xlif, nz=p.nz, channels=p.channels, width=p.width, height=p.height)
        table = xlef_pyramids._gamma_table(max(ch.max_value for ch in p.channels))
        if sizes:
            self._make_dir(self.levels.pyr_meta)
        for (z, c), path in files.items():
            self._write_plane(p, c, z, path, sizes, table, [self.levels._tiff(entry, k, z, c) for k in range(len(sizes))])
        el = _element(p, stem, meta, files)
        text = lif_to_xlef.xml_text(el)
        for k, size in enumerate(sizes):
            nxt = self.levels._level_name(entry, k + 1) if k + 1 < len(sizes) else None
            self._save(os.path.join(self.levels.pyr_meta, self.levels._level_name(entry, k) + ".xlif"),
                       self.levels._level_xlif(entry, k, size, text, nxt).replace("\n", "\r\n"))
        if sizes:
            first = os.path.join(self.levels.pyr_meta, self.levels._level_name(entry, 0) + ".xlif")
            self._set_children(el, [(first, str(uuid.uuid4()))], meta)
            text = lif_to_xlef.xml_text(el)
        self._save(xlif, text)
        self.written[p.index] = xlif
        return el

    def _write_plane(self, p, c, z, path, sizes, table, level_paths):
        """A channel's plane as a TIFF, and its reduced copies, a band of rows at a time (a plane may be bigger than the memory)."""
        whole = 1 << len(sizes)
        rows = max(whole, BAND_ROWS // whole * whole)           # (so that a band's levels are whole rows of theirs)
        levels = [[] for _ in sizes]

        def bands():
            for y in range(0, p.height, rows):
                self.check_cancelled()
                h = min(rows, p.height - y)
                a = self.source.read(p.index, c, z, (0, y, p.width, h))
                small = None
                for k, (lw, _) in enumerate(sizes):
                    size = (lw, h >> (k + 1))
                    small = xlef_pyramids.first_level(np.minimum(a, len(table) - 1), size, table) if k == 0 else xlef_pyramids.next_level(small, size)
                    levels[k].append(small)
                yield a
                self.done += a.nbytes
                if self.progress is not None:
                    self.progress(self.done, self.total, p.name)
        plane = p.width * p.height * p.dtype.itemsize
        self.made.append(path)
        if plane <= lif_to_xlef.TIFF_LIMIT:
            head, ifd = lif_to_xlef.tiff_header_and_ifd(p.width, p.height, p.dtype.itemsize, (p.pixel_um * 1e-6,) * 2 if p.pixel_um else None)
            with open(path, "wb") as out:
                out.write(head)
                for a in bands():
                    out.write(np.ascontiguousarray(a, p.dtype.newbyteorder("<")).data)
                out.write(ifd)
        else:                                                   # (over 4 GB: a BigTIFF, which this viewer reads as well)
            self.big.append(p.name)
            tifffile.imwrite(path, bands(), shape=(p.height, p.width), dtype=p.dtype, bigtiff=True, photometric="minisblack", metadata=None,
                             rowsperstrip=rows)
        for path, parts in zip(level_paths, levels):
            self.check_cancelled()
            self.made.append(path)
            tifffile.imwrite(path, np.concatenate(parts), photometric="minisblack", metadata=None)

    def _close(self):
        source, self.source = getattr(self, "source", None), None
        if source is not None:
            source.let_go()

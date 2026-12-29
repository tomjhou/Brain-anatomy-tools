"""Writing NeuroInfo-style .jpx stacks: a section's codestream, the boxes around them, and the XMP that names the channels. Used by
neuroinfo_stack (the Section Assembler) and by the XLEF viewer (jpx_add_channel), so it keeps to numpy and imagecodecs: neuroinfo_stack
itself checks and installs packages when it is imported."""
import math
import os
import struct

import numpy as np

XMP_UUID = bytes.fromhex("be7acfcb97a942e89c71999491e3afac")
DEFAULT_QUALITY_DB = 60.0
QUALITY_MAX_DB = 100.0          # (the encoder's PSNR target, at most: beyond ~96 dB a 16-bit frame does not change)
# The start of a JPX written by NeuroInfo (signature, file type, reader requirements): the same for every one.
JPX_PREAMBLE = bytes.fromhex("0000000c6a5020200d0a870a0000001c667479706a707820000000006a7078206a7032206a707862000000457272657103ffc000003ff0000a0005800000002d40000000022000000012100000001308000000010400000008020000000c010000001f00800000140040000000")


def box_bytes(kind, payload):
    if 8 + len(payload) < 2 ** 32:
        return struct.pack(">I4s", 8 + len(payload), kind) + payload
    return struct.pack(">I4sQ", 1, kind, 16 + len(payload)) + payload


def write_box(dst, kind, payload):
    """box_bytes(kind, payload) written to `dst` without first making a second copy of the payload (a frame is tens of MB)."""
    if 8 + len(payload) < 2 ** 32:
        dst.write(struct.pack(">I4s", 8 + len(payload), kind))
    else:
        dst.write(struct.pack(">I4sQ", 1, kind, 16 + len(payload)))
    dst.write(payload)


def add_com_markers(codestream, comments):
    """Insert COM marker segments just before the first tile-part (SOT)."""
    pos = 2
    while struct.unpack(">H", codestream[pos:pos + 2])[0] != 0xFF90:
        pos += 2 + struct.unpack(">H", codestream[pos + 2:pos + 4])[0]
    coms = b"".join(struct.pack(">HHH", 0xFF64, 4 + len(c), 1) + c.encode("latin-1")
                    for c in comments)
    return codestream[:pos] + coms + codestream[pos:]


def effective_quality_db(image, quality_db):
    """The encoder's PSNR target for `quality_db` taken relative to the frame's own brightest value, not to the type's top (65535):
    a 12-bit camera's frame (Leica: values up to ~4000) held in 16 bits at 60 dB of 65535 kept an error of ~65 counts, as large as
    the tissue's own variation, and came out in flat blocks (sox-98H: a 2048 px crop 31000x smaller, RMS error 62); at 60 dB of its
    own peak, RMS 3.5. A frame that uses the whole range is encoded as before."""
    top = 65535.0 if image.dtype == np.uint16 else 255.0 if image.dtype == np.uint8 else 0.0
    peak = float(image.max()) if top and image.size else 0.0
    if not 0 < peak < top:
        return quality_db
    return min(quality_db + 20 * math.log10(top / max(peak, top / 256)), QUALITY_MAX_DB)


def encode_frame(image, quality_db=DEFAULT_QUALITY_DB, threads=None, pool=None):
    """The section's codestream. `pool` (an encode_pool.EncodePool): encoded in one of its helper processes (see there why), else here."""
    import imagecodecs
    level, threads = effective_quality_db(image, quality_db), threads or os.cpu_count() or 1
    if pool is not None:
        cs = pool.encode(image, level, threads)
    else:
        cs = imagecodecs.jpeg2k_encode(image, level, codecformat="j2k", mct=False, resolutions=7, numthreads=threads)
    return add_com_markers(cs, ["MBF Bioscience"])


def make_xmp(n_frames, channel_info, pixel_um, z_spacing_um=240.0):
    """The XMP packet NeuroInfo keeps in its JPX files: the channels' colors, and for every frame its pixel size and channels."""
    def rgb(c):
        return f'xmp:Red="{c[0]}" xmp:Green="{c[1]}" xmp:Blue="{c[2]}"'
    px = f"{pixel_um:.6f}"
    t = ['<?xpacket begin="\ufeff" id="W5M0MpCehiHzreSzNTczkc9d"?> <x:xmpmeta xmlns:x="adobe:ns:meta/" x:xmptk="XMP Core 6.0.0"> '
         '<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"> <rdf:Description rdf:about="" '
         'xmlns:xmp="http://ns.adobe.com/xap/1.0/"> <xmp:Image_Headers> <rdf:Bag> <rdf:li xmp:Application="NeuroInfo" '
         'xmp:Version="2026.1.1" xmp:UseChannelData="True" xmp:CameraName="" xmp:MicroscopeName="" xmp:LensName="" '
         'xmp:CorrectionFactor="0.000000" xmp:CreateDate=""/> </rdf:Bag> </xmp:Image_Headers> <xmp:ColorMaps> <rdf:Bag>']
    for i, ch in enumerate(channel_info):
        t.append(f' <rdf:li> <rdf:Description xmp:Map="{i}" xmp:BitsUsed="16" xmp:MapType="0" xmp:BlackPoint="0" '
                 'xmp:WhitePoint="65535" xmp:Gamma="1.000000" xmp:GrayScale="False" xmp:Gain="1.000000" '
                 'xmp:WhiteBalance="1.000000" xmp:Offset="0"> <xmp:BlackColor xmp:Red="0" xmp:Green="0" xmp:Blue="0" xmp:Alpha="0"/> '
                 f'<xmp:WhiteColor {rgb(ch.color)} xmp:Alpha="0"/> </rdf:Description> </rdf:li>')
    t.append(' </rdf:Bag> </xmp:ColorMaps> <xmp:Images> <rdf:Bag>')
    for f in range(n_frames):
        t.append(f' <rdf:li> <rdf:Description xmp:Image="{f}" xmp:Rotation="0.000000" xmp:TranslationX="0.000000" '
                 f'xmp:TranslationY="0.000000" xmp:PixelWidth="{px}" xmp:PixelHeight="{px}" xmp:SizeZ="{z_spacing_um:.6f}" '
                 'xmp:OrigPixelWidth="-1.000000" xmp:OrigPixelHeight="-1.000000" xmp:OrigSizeZ="-1.000000" xmp:OriginX="0.000000" '
                 'xmp:OriginY="0.000000" xmp:OriginZ="0.000000" xmp:CombinationMethod="0"> <xmp:Channels> <rdf:Bag>')
        for i, ch in enumerate(channel_info):
            t.append(f' <rdf:li xmp:Channel="{i}" xmp:ColorMapID="{i}" xmp:Name="" xmp:Enabled="True"/>')
        t.append(' </rdf:Bag> </xmp:Channels> <xmp:Groups> <rdf:Bag>')
        for i, ch in enumerate(channel_info):
            t.append(f' <rdf:li xmp:GroupName="{ch.name}" xmp:Red="{i}" xmp:Green="-1" xmp:Blue="-1" '
                     'xmp:ExposureSeconds="-1.000000" xmp:Gain="-1.000000"/>')
        t.append(' </rdf:Bag> </xmp:Groups> </rdf:Description> </rdf:li>')
    t.append(' </rdf:Bag> </xmp:Images> </rdf:Description> </rdf:RDF> </x:xmpmeta> <?xpacket end="w"?>')
    return "".join(t).encode("utf-8")


def write_jpx_new(codestreams, out_path, canvas_w, canvas_h, channel_info, pixel_um, extra_payloads=(), z_spacing_um=240.0):
    """A multi-frame JPX of the codestreams (bytes, or callables returning bytes), laid out like NeuroInfo's, written from
    scratch (write_jpx_like needs an existing JPX to copy from)."""
    n = len(codestreams)
    if not n:
        raise ValueError("no codestreams")
    ihdr = box_bytes(b"ihdr", struct.pack(">IIHBBBB", canvas_h, canvas_w, len(channel_info), 15, 7, 1, 0))
    colr = box_bytes(b"colr", struct.pack(">BBBI", 1, 0, 0, 16 if len(channel_info) >= 3 else 17))
    tmp = out_path + ".partial"
    try:
        with open(tmp, "wb") as dst:
            dst.write(JPX_PREAMBLE)
            dst.write(box_bytes(b"jp2h", ihdr + colr))
            for i, cs in enumerate(codestreams):
                dst.write(box_bytes(b"jpch", b""))
                dst.write(box_bytes(b"jplh", b""))
                if i == 0:
                    dst.write(box_bytes(b"uuid", XMP_UUID + make_xmp(n, channel_info, pixel_um, z_spacing_um)))
                dst.write(box_bytes(b"jp2c", cs() if callable(cs) else cs))
            for payload in extra_payloads:
                dst.write(box_bytes(b"uuid", payload))
        os.replace(tmp, out_path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise

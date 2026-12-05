#!/usr/bin/env python3
"""
atlas_alignment.py

Where each section of a stack sits in the atlas: NeuroInfo's stage 2 (atlas registration), read from and written to
the ITK transform files NeuroInfo exports and imports (one per section, '<stack>s<NNNNNNNN>.txt', e.g.
G3.SSAs00000001.txt, in a '<name>_transforms' folder next to every detection run's output). No user interface here:
the step-5 views (3D section planes, the atlas cut along a section) are drawn from this model.

The transform, worked out from NeuroInfo 2024.1.1 (case G3): fitted to all 13147 cells of a marker export
(*_points.csv, each cell's Experiment x/y/z and Atlas x/y/z), median error 0.01 um, largest 0.07 um (2 cells lying
exactly halfway between two sections fit the neighbouring section equally well).

    atlas = F * ( Rtilt * S * ( Rz * (e - c) + t ) + c ) + f

  e      experiment (stack) position, um: x = px * u, y = -px * v for canvas pixel (u, v) of the section's JPX frame,
         z = z0 + z_spacing * (n - 1) for section n (n = 1 for the first frame; G3: z0 = 0, z_spacing = -50)
  atlas  atlas position, um: x left-right, y dorsal-ventral, z anterior-posterior (the marker export's Atlas columns)
  file   '#Transform 1' AffineTransform  -> F (3x3, G3: diag(1, -1, -1)) and f (its translation; centre 0)
         '#Transform 2' ManualScaleVersor3DTransformv2, Parameters vx vy vz tx ty tz sx sy sz, FixedParameters c:
           Rtilt = versor (vx, vy, 0)   the cutting angle (NeuroInfo's altitude/azimuth); the same for every section
           Rz    = versor (0, 0, vz)    the section's rotation in its own plane
           S     = diag(sx, sy, sz)     shrinkage correction; the same for every section
           t     = (tx, ty, tz)         the section's shift (tz the same for every section)
         A versor (x, y, z) is the vector part of a unit quaternion, w = sqrt(1 - x^2 - y^2 - z^2).
  NOT the usual ITK ScaleVersor3D (R * S about c, plus t): that one is off by up to 190 um here.

Use:
    reg = read_transforms(folder)
    reg.matrix(n)                         4x4, experiment um -> atlas um, for section n
    reg.experiment_to_atlas(n, points)    (N, 3) arrays
    write_transforms(reg, out_folder, stack_name)

Command line (checks the model against a marker export):
    python atlas_alignment.py check <transforms folder> <*_points.csv> [z0] [z_spacing]
"""
import csv
import math
import re
import sys
from dataclasses import dataclass, field, replace
from pathlib import Path

import numpy as np

FILE_RE = re.compile(r'^(?P<stack>.+)s(?P<n>\d{8})\.txt$', re.IGNORECASE)
ITK_HEADER = "#Insight Transform File V1.0"
AFFINE_KIND = "AffineTransform_double_3_3"
VERSOR_KIND = "ManualScaleVersor3DTransformv2_double_3_3"
COMPOSITE_KIND = "CompositeTransform_double_3_3"


def versor_matrix(x, y, z):
    """The rotation of the unit quaternion with vector part (x, y, z)."""
    w = math.sqrt(max(0.0, 1.0 - x * x - y * y - z * z))
    return np.array([[1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)],
                     [2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)],
                     [2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)]])


@dataclass
class SectionTransform:
    """One section's ITK file, kept number for number so that writing it back gives NeuroInfo what it gave us."""
    flip: np.ndarray            # F, 3x3
    flip_offset: np.ndarray     # f
    flip_center: np.ndarray     # the affine's FixedParameters (0 0 0 in every file seen; honoured anyway)
    versor: np.ndarray          # vx vy vz
    shift: np.ndarray           # t
    scale: np.ndarray           # sx sy sz
    center: np.ndarray          # c

    @property
    def tilt_matrix(self):
        return versor_matrix(self.versor[0], self.versor[1], 0.0)

    @property
    def in_plane_matrix(self):
        return versor_matrix(0.0, 0.0, self.versor[2])

    @property
    def in_plane_deg(self):
        """The section's rotation in its own plane, degrees (counterclockwise in the experiment's x-y)."""
        return math.degrees(2 * math.asin(max(-1.0, min(1.0, self.versor[2]))))

    def matrix(self):
        """4x4, experiment um -> atlas um."""
        L = self.tilt_matrix @ np.diag(self.scale)
        inner = L @ self.in_plane_matrix                                        # e -> ... linear part
        offset = L @ (self.shift - self.in_plane_matrix @ self.center) + self.center
        lin = self.flip @ inner
        off = self.flip @ (offset - self.flip_center) + self.flip_center + self.flip_offset
        M = np.eye(4)
        M[:3, :3], M[:3, 3] = lin, off
        return M


@dataclass
class Registration:
    """Every section's place in the atlas, plus how a section's frame pixels become experiment um."""
    sections: dict = field(default_factory=dict)      # section number (1 = first frame) -> SectionTransform
    stack_name: str = ""
    pixel_um: float = 0.0                             # 0 = not known (the transforms alone don't say)
    z0_um: float = 0.0
    z_spacing_um: float = 0.0

    def matrix(self, n):
        return self.sections[n].matrix()

    def experiment_to_atlas(self, n, points):
        P = np.asarray(points, float).reshape(-1, 3)
        M = self.matrix(n)
        return P @ M[:3, :3].T + M[:3, 3]

    def atlas_to_experiment(self, n, points):
        P = np.asarray(points, float).reshape(-1, 3)
        Mi = np.linalg.inv(self.matrix(n))
        return P @ Mi[:3, :3].T + Mi[:3, 3]

    def section_z(self, n):
        return self.z0_um + self.z_spacing_um * (n - 1)

    def frame_to_atlas(self, n, uv):
        """Canvas pixels (u, v) of section n's JPX frame -> atlas um. Needs pixel_um and the z spacing."""
        if not self.pixel_um or not self.z_spacing_um:
            raise ValueError("pixel size and section spacing are not known")
        uv = np.asarray(uv, float).reshape(-1, 2)
        e = np.c_[self.pixel_um * uv[:, 0], -self.pixel_um * uv[:, 1], np.full(len(uv), self.section_z(n))]
        return self.experiment_to_atlas(n, e)

    def shared(self, name, tol=1e-9):
        """Whether every section has the same value of a SectionTransform field or property, e.g. 'scale'."""
        values = [np.atleast_1d(getattr(s, name)) for s in self.sections.values()]
        return all(np.allclose(v, values[0], atol=tol, rtol=0) for v in values[1:])

    def copy(self):
        return replace(self, sections={n: replace(s) for n, s in self.sections.items()})


# ---- reading / writing ---------------------------------------------------------------------------------------------
def _numbers(line):
    return np.array([float(x) for x in line.split(':', 1)[1].split()])


def read_transform_file(path):
    """A NeuroInfo per-section ITK file -> SectionTransform. Raises ValueError for anything else."""
    blocks, current = [], None
    for raw in Path(path).read_text(encoding='latin-1').splitlines():
        line = raw.strip()
        if line.startswith('Transform:'):
            current = {'kind': line.split(':', 1)[1].strip()}
            blocks.append(current)
        elif current is not None and line.startswith('Parameters:'):
            current['p'] = _numbers(line)
        elif current is not None and line.startswith('FixedParameters:'):
            current['f'] = _numbers(line)
    kinds = [b['kind'] for b in blocks]
    if kinds != [COMPOSITE_KIND, AFFINE_KIND, VERSOR_KIND]:
        raise ValueError(f"{Path(path).name}: unexpected transforms {kinds}")
    aff, ver = blocks[1], blocks[2]
    if len(aff.get('p', ())) != 12 or len(ver.get('p', ())) != 9 or len(ver.get('f', ())) != 3:
        raise ValueError(f"{Path(path).name}: unexpected number of parameters")
    return SectionTransform(flip=aff['p'][:9].reshape(3, 3), flip_offset=aff['p'][9:],
                            flip_center=aff.get('f', np.zeros(3)), versor=ver['p'][:3], shift=ver['p'][3:6],
                            scale=ver['p'][6:9], center=ver['f'])


def _fmt(values):
    out = []
    for v in np.ravel(values):
        v = float(v)
        out.append(str(int(v)) if v.is_integer() and abs(v) < 1e15 else repr(v))
    return ' '.join(out)


def transform_text(s):
    return '\n'.join([
        ITK_HEADER, "#Transform 0", f"Transform: {COMPOSITE_KIND}",
        "#Transform 1", f"Transform: {AFFINE_KIND}",
        f"Parameters: {_fmt(np.r_[s.flip.ravel(), s.flip_offset])}", f"FixedParameters: {_fmt(s.flip_center)}",
        "#Transform 2", f"Transform: {VERSOR_KIND}",
        f"Parameters: {_fmt(np.r_[s.versor, s.shift, s.scale])}", f"FixedParameters: {_fmt(s.center)}", ""])


def read_transforms(folder, progress=None, workers=8):
    """All '<stack>sNNNNNNNN.txt' files of a folder -> Registration (other files, e.g. summary.csv, are skipped).
    Read `workers` at a time: on a network drive each file costs a request (G3: 257 files, 45 s one by one).
    `progress(done, total)` is called as they are read. Slow: call it off the Tk thread."""
    from concurrent.futures import ThreadPoolExecutor
    reg = Registration()
    names = set()
    found = []
    for path in sorted(Path(folder).iterdir()):
        m = FILE_RE.match(path.name)
        if m:
            names.add(m['stack'])
            found.append((int(m['n']), path))
    with ThreadPoolExecutor(max(1, workers)) as pool:
        for i, ((n, _), s) in enumerate(zip(found, pool.map(lambda item: read_transform_file(item[1]), found))):
            reg.sections[n] = s
            if progress:
                progress(i + 1, len(found))
    if not reg.sections:
        raise FileNotFoundError(f"no NeuroInfo section transforms in {folder}")
    if len(names) > 1:
        raise ValueError(f"transforms of more than one stack in {folder}: {sorted(names)}")
    reg.stack_name = names.pop()
    return reg


def write_transforms(reg, folder, stack_name=None):
    """Writes one ITK file per section, named as NeuroInfo names them (for NeuroInfo's transform import)."""
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    name = stack_name or reg.stack_name
    for n, s in sorted(reg.sections.items()):
        (folder / f"{name}s{n:08d}.txt").write_text(transform_text(s), encoding='latin-1', newline='\r\n')  # as NeuroInfo's


# Where a registration made from scratch puts the stack's centre: the middle of the CCF (25 um grid: 11400 x 8000 x 13200 um,
# voxel centres), as NeuroInfo does (G4: F c + f = (5687.5, 3987.5, 6587.5)).
ATLAS_CENTRE_UM = np.array([5687.5, 3987.5, 6587.5])
NEUROINFO_FLIP = np.diag([1.0, -1.0, -1.0])      # F in every NeuroInfo file seen: experiment y (up) and z (down the stack) reversed


def scratch_registration(numbers, stack_name, pixel_um, z0_um, z_spacing_um, canvas_w_px, canvas_h_px, centre=ATLAS_CENTRE_UM):
    """A registration to start from, without NeuroInfo's: every section (`numbers`, 1 = the first) square to the atlas (no tilt,
    no rotation, 100% scale), the canvas's centre on the atlas's centre line, the stack spread along anterior-posterior at its own
    spacing, the middle section at the atlas's middle (section 1 at the front, as NeuroInfo has it). In NeuroInfo's own form:
    c = the stack's centre, t = 0, f = centre - F c, so that tilt and scale turn and stretch about the stack's centre."""
    numbers = sorted(int(n) for n in numbers)
    if not numbers:
        raise ValueError("no sections")
    reg = Registration(stack_name=stack_name, pixel_um=pixel_um, z0_um=z0_um, z_spacing_um=z_spacing_um)
    middle = numbers[len(numbers) // 2]
    c = np.array([canvas_w_px * pixel_um / 2, -canvas_h_px * pixel_um / 2, reg.section_z(middle)])
    f = np.asarray(centre, float) - NEUROINFO_FLIP @ c
    for n in numbers:
        reg.sections[n] = SectionTransform(flip=NEUROINFO_FLIP.copy(), flip_offset=f.copy(), flip_center=np.zeros(3),
                                           versor=np.zeros(3), shift=np.zeros(3), scale=np.ones(3), center=c.copy())
    return reg


def read_stack_geometry(xml_path):
    """(pixel um, z0 um, z spacing um, slices) from the <images><image> entry of a NeuroInfo .xml (e.g. a detection
    run's or the stack's own); None for any that are missing."""
    # (only the head: read in pieces up to </images>, at most 1 MB; a detection .xml can be tens of MB of points after it)
    head = ''
    with open(xml_path, encoding='latin-1', errors='replace', newline='') as f:
        while len(head) < 1_000_000:
            piece = f.read(65536)
            if not piece:
                break
            head += piece
            if '</images>' in head:
                break
    head = head[:head.find('</images>')] if '</images>' in head else head[:200000]

    def attr(tag, name):
        m = re.search(rf'<{tag}\b[^>]*\b{name}="([^"]+)"', head)
        return float(m.group(1)) if m else None
    slices = attr('zspacing', 'slices')
    return attr('scale', 'x'), attr('coord', 'z'), attr('zspacing', 'z'), int(slices) if slices else None


def read_marker_points(path):
    """(experiment xyz, atlas xyz) arrays from a NeuroInfo marker export (*_points.csv)."""
    E, A = [], []
    with open(path, encoding='latin-1', newline='') as f:
        rows = csv.reader(f)
        next(rows, None)
        header = next(rows, None) or []
        atlas_x = 8 if len(header) < 9 else next((i for i in range(5, len(header) - 2)
                                                 if header[i:i + 3] == ['x', 'y', 'z']), 8)
        for row in rows:
            try:
                E.append([float(row[1]), float(row[2]), float(row[3])])
                A.append([float(row[atlas_x]), float(row[atlas_x + 1]), float(row[atlas_x + 2])])
            except (ValueError, IndexError):
                continue
    return np.array(E), np.array(A)


def check_against_points(reg, E, A):
    """Each point's error (um) when mapped through the section its experiment z puts it in."""
    n = np.round((E[:, 2] - reg.z0_um) / reg.z_spacing_um).astype(int) + 1
    err = np.full(len(E), np.nan)
    for k in np.unique(n):
        if k in reg.sections:
            m = n == k
            err[m] = np.linalg.norm(reg.experiment_to_atlas(k, E[m]) - A[m], axis=1)
    return err


def main(argv):
    if len(argv) >= 3 and argv[0] == 'check':
        reg = read_transforms(argv[1])
        reg.z0_um = float(argv[3]) if len(argv) > 3 else 0.0
        reg.z_spacing_um = float(argv[4]) if len(argv) > 4 else -50.0
        E, A = read_marker_points(argv[2])
        err = check_against_points(reg, E, A)
        ok = err[~np.isnan(err)]
        print(f"{len(reg.sections)} sections ({reg.stack_name}); {len(E)} points, {len(ok)} in a section with a transform")
        print("error um: median %.3f, 99%% %.3f, max %.3f; over 1 um: %d" % (
            np.median(ok), np.percentile(ok, 99), ok.max(), int((ok > 1).sum())))
        for name in ('tilt_matrix', 'scale', 'center', 'flip', 'flip_offset'):
            print(f"  {name}: {'same for all sections' if reg.shared(name) else 'differs between sections'}")
        return 0
    print(__doc__)
    return 1


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))

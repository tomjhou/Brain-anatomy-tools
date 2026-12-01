"""Step 6's "Level the sections": how much to turn each section, and move it left-right, so that it is mirror-symmetric about
the atlas's midline in the atlas-aligned 2D view. No user interface here (atlas_view3d runs it, the page shows it).

Each section is resampled into the 2D view's frame (u = left-right, v = ventral, um), centred on its pivot (the centre the
editor turns it about), as a picture and as its outline filled. For each angle, the picture turned by that angle about the pivot
is compared with its own mirror image about every vertical line near the pivot, at once (correlation along the rows, by FFT):
  outline   how much of the outline its mirror covers (Dice)
  picture   the picture's structure (each channel scaled, summed, then a band of sizes, BAND_UM: ventricles, fibre tracts,
            the midline notch; not the stitching grid's tile seams nor the brightness across the section) correlated with its
            mirror (normalized)
  score     0.6 picture + 0.4 outline; the angle and line with the best score are the section's own estimate. Its confidence
            says how good the best is and how clearly it beats angles further away (a torn section, half a section, the
            olfactory bulbs: low).
Coarse (80 um, 2 then 0.5 degree) then fine (40 um, 0.25 degree).

Neighbours: each section is also registered to the next (ECC, rotation and shift, on the same frame pictures), which gives how
they turn and shift relative to each other. The corrections of the whole stack are then solved together (least squares along
the chain): a section's own estimate pulls by its confidence, each link holds neighbours' corrections to their measured
difference. So a section that can't be measured gets its correction through its neighbours, and an estimate that disagrees
with the chain (residual > OUTLIER_DEG, after robust reweighting) is flagged rather than followed.

Corrections are in the frame: `deg` = a turn as the 2D view's drag does it (atlas_edit.RegistrationEditor._rotate in_frame:
from u toward v, i.e. clockwise on the page), `du` = um along u. Turn first, about the pivot, then move."""
import math

import numpy as np

COARSE_UM, FINE_UM = 80.0, 40.0
HALF_UM = 7000.0                 # (the frame picture: this far either side of the pivot; a brain is ~11.4 mm wide, scaled up to ~130%)
MAX_DEG = 20.0                   # (turns tried, either way)
MAX_SHIFT_UM = 2500.0            # (the mirror line: at most this far from the pivot)
BAND_UM = (80.0, 400.0)          # (the picture's structure: blurred by the first, minus blurred by the second)
W_PICTURE, W_OUTLINE = 0.6, 0.4
OUTLIER_DEG, OUTLIER_UM = 2.0, 150.0
DV_PULL = 0.03                   # (up-down: each section's pull to where it is, against links of ~0.8: smooths over ~5 sections)
LINK_MAX_DEG = 8.0               # (neighbours registered further apart than this: the link is not trusted)


def frame_picture(img, mask, st_to_uv, pivot_uv, res_um, half_um=HALF_UM):
    """(gray, mask) on a square grid in the frame centred on pivot_uv, res_um per pixel. img (H, W, C) float preview, mask (H, W)
    bool; st_to_uv the section's plane_affine (texture (s, t) -> frame um)."""
    import cv2
    ph, pw = img.shape[:2]
    n = int(round(2 * half_um / res_um)) | 1
    c = n // 2
    # grid pixel (j, i) -> frame (u, v) -> texture (s, t) -> preview pixel (x, y)
    G = np.array([[res_um, 0, pivot_uv[0] - c * res_um], [0, res_um, pivot_uv[1] - c * res_um], [0, 0, 1.0]])
    T = np.diag([pw, ph, 1.0]) @ np.linalg.inv(st_to_uv) @ G
    flags = cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP
    m = cv2.warpAffine(mask.astype(np.float32), T[:2], (n, n), flags=flags) > 0.5
    chans = []
    for k in range(img.shape[2]):
        ch = img[..., k].astype(np.float32)
        inside = ch[mask] if mask.any() else ch.ravel()
        hi = float(np.percentile(inside, 99)) if inside.size else 1.0
        if hi <= 0:
            continue
        chans.append(cv2.warpAffine(ch / hi, T[:2], (n, n), flags=flags))
    gray = np.sum(chans, axis=0) if chans else np.zeros((n, n), np.float32)
    return gray, m


def _structure(gray, mask, res_um):
    """The picture's structure inside the outline: a band of sizes (BAND_UM: ventricles, fibre tracts, the midline; not the
    stitching grid's tile seams, finer, nor the brightness across the section, coarser), zero mean, zero outside."""
    import cv2
    g = gray * mask
    m = mask.astype(np.float32)

    def blur(sigma_um):                                       # (a blur of the tissue alone: no dark rim at the edge)
        s = max(sigma_um / res_um, 0.5)
        return cv2.GaussianBlur(g, (0, 0), s) / (cv2.GaussianBlur(m, (0, 0), s) + 1e-6)
    s = (blur(BAND_UM[0]) - blur(BAND_UM[1])) * mask
    if mask.any():
        s[mask] -= s[mask].mean()
    return s.astype(np.float32)


def _turn(a, deg, nearest=False):
    """`a` turned by deg about its centre, as atlas_edit's in-frame turn moves the section (from u toward v)."""
    import cv2
    n = a.shape[0]
    R = cv2.getRotationMatrix2D((n // 2, n // 2), -deg, 1.0)      # (cv2: positive = counter-clockwise on screen, i.e. v toward u)
    return cv2.warpAffine(a.astype(np.float32), R, (n, n), flags=cv2.INTER_NEAREST if nearest else cv2.INTER_LINEAR)


def _mirror_scores(a, max_shift_px):
    """For each mirror line x = a0 (half-pixel steps, within max_shift_px of the centre): sum over the picture of a(x) a(2 a0 - x).
    Returns (scores, line offsets from the centre in pixels). The sum over x of a(x) a(c - x) is the convolution of each row with
    itself at c: one FFT of the rows (zero-padded so that nothing wraps), squared, summed over the rows, transformed back."""
    import cv2
    rows = np.flatnonzero(np.abs(a).sum(axis=1) > 0)
    if not len(rows):
        return np.zeros(4 * max_shift_px + 1), np.arange(-2 * max_shift_px, 2 * max_shift_px + 1) / 2.0
    a = a[rows[0]:rows[-1] + 1]                                   # (only the rows with tissue)
    n = a.shape[1]
    width = cv2.getOptimalDFTSize(2 * n)
    A = np.zeros((a.shape[0], width), np.float32)
    A[:, :n] = a
    spec = cv2.dft(A, flags=cv2.DFT_ROWS | cv2.DFT_COMPLEX_OUTPUT)
    re, im = spec[..., 0], spec[..., 1]
    sq = np.stack([(re * re - im * im).sum(axis=0), (2 * re * im).sum(axis=0)], -1)[None]   # (sum over rows of spectrum^2)
    conv = cv2.idft(sq, flags=cv2.DFT_SCALE | cv2.DFT_REAL_OUTPUT)[0]                       # conv[c] = sum_x a(x) a(c - x)
    centre = (n - 1) / 2                                          # (the picture's own centre column)
    offsets = np.arange(-2 * max_shift_px, 2 * max_shift_px + 1) / 2.0         # (a0 - centre, pixels)
    cs = np.round(2 * (centre + offsets)).astype(int)            # (c = 2 a0)
    return conv[np.clip(cs, 0, width - 1)], offsets


def _scan(struct, mask, res_um, angles):
    """[(angle, best score, line offset um, picture score, outline score)] for each angle."""
    max_px = int(MAX_SHIFT_UM / res_um)
    e = float((struct * struct).sum()) or 1.0
    area = float(mask.sum()) or 1.0
    out = []
    for deg in angles:
        s = _turn(struct, deg)
        m = _turn(mask, deg, nearest=True)
        pic, offs = _mirror_scores(s, max_px)
        out_s, _ = _mirror_scores(m, max_px)
        score = W_PICTURE * (pic / e) + W_OUTLINE * (out_s / area)
        i = int(np.argmax(score))
        out.append((float(deg), float(score[i]), float(offs[i] * res_um), float(pic[i] / e), float(out_s[i] / area)))
    return out


def estimate(img, mask, st_to_uv, pivot_uv):
    """One section's own estimate: {"deg", "line_u" (um from the pivot along u, after the turn), "score", "picture", "outline",
    "prominence" (best score minus the best at least 6 degrees away)}, or None if it has no tissue."""
    gray, m = frame_picture(img, mask, st_to_uv, pivot_uv, COARSE_UM)
    if m.sum() < 50:
        return None
    s, mf = _structure(gray, m, COARSE_UM), m.astype(np.float32)
    coarse = _scan(s, mf, COARSE_UM, np.arange(-MAX_DEG, MAX_DEG + 0.5, 2.0))
    best = max(coarse, key=lambda r: r[1])
    away = [r[1] for r in coarse if abs(r[0] - best[0]) >= 6]
    medium = _scan(s, mf, COARSE_UM, np.arange(best[0] - 1.5, best[0] + 1.6, 0.5))
    best = max(medium + [best], key=lambda r: r[1])
    gray, m = frame_picture(img, mask, st_to_uv, pivot_uv, FINE_UM)
    fine = _scan(_structure(gray, m, FINE_UM), m.astype(np.float32), FINE_UM, np.arange(best[0] - 0.5, best[0] + 0.6, 0.25))
    deg, score, line, pic, outl = max(fine, key=lambda r: r[1])
    return {"deg": deg, "line_u": line, "score": score, "picture": pic, "outline": outl,
            "prominence": best[1] - (max(away) if away else 0.0)}


def confidence(est):
    """0..1 from an estimate: a good mirror match that clearly beats other angles."""
    if est is None:
        return 0.0
    good = np.clip((est["score"] - 0.35) / 0.35, 0, 1)
    clear = np.clip(est["prominence"] / 0.08, 0, 1)
    whole = np.clip((est["outline"] - 0.75) / 0.15, 0, 1)        # (much of the outline unmatched: torn or half a section)
    return float(good * clear * whole)


def link(a, b, res_um=FINE_UM):
    """How section b sits relative to section a ((gray, mask) frame pictures centred on their pivots): (deg, du, dv, quality):
    turning b by deg about its pivot and moving it by (du, dv) um lines it up with a. quality 0..1 (ECC's correlation), 0 if it
    failed."""
    import cv2
    (ga, ma), (gb, mb) = a, b
    sa, sb = _structure(ga, ma, res_um), _structure(gb, mb, res_um)
    # (structure and the outline together: the outline steadies it where the pictures differ)
    ia = (sa / (np.abs(sa).max() + 1e-6) + 0.5 * cv2.GaussianBlur(ma.astype(np.float32), (0, 0), 2)).astype(np.float32)
    ib = (sb / (np.abs(sb).max() + 1e-6) + 0.5 * cv2.GaussianBlur(mb.astype(np.float32), (0, 0), 2)).astype(np.float32)
    n = ia.shape[0]
    c = n // 2
    warp = np.eye(2, 3, dtype=np.float32)
    try:
        cc, warp = cv2.findTransformECC(ia, ib, warp, cv2.MOTION_EUCLIDEAN,
                                        (cv2.TERM_CRITERIA_EPS | cv2.TERM_CRITERIA_COUNT, 100, 1e-5), None, 5)
    except cv2.error:
        return 0.0, 0.0, 0.0, 0.0
    # warp: a's pixel p -> b's pixel q = R p + t. b turned and moved to fit a is the inverse, about b's centre.
    R, t = warp[:, :2].astype(float), warp[:, 2].astype(float)
    ang = math.degrees(math.atan2(R[1, 0], R[0, 0]))          # (in pixel axes x = u, y = v: from u toward v)
    Ri = R.T
    centre = np.array([c, c], float)
    # inverse: q -> p = Ri (q - t); about b's centre: p = Ri (q - centre) + Ri (centre - t)  => move = Ri (centre - t) - centre
    move = Ri @ (centre - t) - centre
    deg = -ang
    if abs(deg) > LINK_MAX_DEG:
        return 0.0, 0.0, 0.0, 0.0
    return deg, float(move[0] * res_um), float(move[1] * res_um), float(max(cc, 0.0))


def solve_chain(own, own_w, links, link_w, outlier):
    """Corrections x (len N) minimizing sum own_w (x - own)^2 + sum link_w (x[i+1] - x[i] - links[i])^2. Both kinds are
    reweighted (Huber at `outlier`, iteratively) so that an own estimate, or a link (a torn neighbour registers wrongly), that
    the rest disagrees with stops pulling. Returns (x, flagged: own estimates that disagree by more than `outlier`)."""
    own, own_w = np.asarray(own, float), np.asarray(own_w, float)
    links, link_w = np.asarray(links, float), np.asarray(link_w, float)
    n = len(own)
    if n == 0:
        return np.zeros(0), np.zeros(0, bool)
    w, lw = own_w.copy(), link_w.copy()
    x = np.where(own_w > 0, own, 0.0)
    for _ in range(10):
        A = np.zeros((n, n))
        A[np.diag_indices(n)] = w + 1e-6
        b = w * own
        for i in range(n - 1):
            k = lw[i]
            A[i, i] += k
            A[i + 1, i + 1] += k
            A[i, i + 1] -= k
            A[i + 1, i] -= k
            b[i] -= k * links[i]
            b[i + 1] += k * links[i]
        x = np.linalg.solve(A, b)
        r = np.abs(x - own)
        w = own_w * np.where(r <= outlier, 1.0, outlier / np.maximum(r, 1e-9))
        rl = np.abs(np.diff(x) - links)
        lw = link_w * np.where(rl <= outlier, 1.0, outlier / np.maximum(rl, 1e-9))
    flagged = (own_w > 0) & (np.abs(x - own) > outlier)
    return x, flagged


def level_stack(items, progress=None, stop=None, fixed=(), params=("deg", "du", "dv")):
    """The whole stack's corrections. items: [(number, img, mask, st_to_uv, pivot_uv, midline_u)] in stack order (img (H, W, C)
    float preview, mask bool, st_to_uv its plane_affine, pivot_uv its pivot in the frame, midline_u the frame u of the atlas's
    midline at its pivot). fixed: numbers to leave as they are (anchors): held at no correction, their neighbours chain to them.
    params: which corrections to estimate ("deg" turn, "du" left-right: mirror symmetry and the chain; "dv" up-down: the
    chain only, see below); the others come back as None. progress(done, total); stop() true: give up (returns None).
    Returns [{"n", "own_deg", "own_du" (None where not measured), "conf", "deg", "du", "dv", "flag"}] in the same order.

    Up-down has no mirror to measure it by: it is the neighbour links' up-down, solved along the chain with a weak pull
    (DV_PULL) of each section to where it is. So the jitter from section to section goes, and the stack's course over more
    than a few sections (DV_PULL: about 5) stays as it is."""
    sym = "deg" in params or "du" in params
    total = 2 * len(items)
    est, pics = [], []
    for i, (n, img, mask, A, piv, mid) in enumerate(items):
        if stop is not None and stop():
            return None
        est.append(estimate(img, mask, A, piv) if sym else None)
        pics.append(frame_picture(img, mask, A, piv, FINE_UM))
        if progress:
            progress(i + 1, total)
    links_deg, links_du, links_dv, link_q = [], [], [], []
    for i in range(len(items) - 1):
        if stop is not None and stop():
            return None
        d, mu, mv, q = link(pics[i], pics[i + 1])
        links_deg.append(d)
        links_du.append(mu + (items[i][4][0] - items[i + 1][4][0]))        # (the move between pivot-centred pictures, as u)
        links_dv.append(mv + (items[i][4][1] - items[i + 1][4][1]))        # (... and as v)
        link_q.append(q)
        if progress:
            progress(len(items) + i + 1, total)
    own_deg = np.array([e["deg"] if e else 0.0 for e in est])
    own_du = np.array([(it[5] - (it[4][0] + e["line_u"])) if e else 0.0 for it, e in zip(items, est)])
    conf = np.array([confidence(e) for e in est]) if sym else np.zeros(len(items))
    fixed = set(fixed)
    w = conf.copy()
    w_dv = np.full(len(items), DV_PULL)
    own_dv = np.zeros(len(items))
    for i, it in enumerate(items):                                      # (anchors: no correction, firmly)
        if it[0] in fixed:
            own_deg[i] = own_du[i] = 0.0
            w[i] = w_dv[i] = 1e3
    xd, fd = solve_chain(own_deg, w, links_deg, link_q, OUTLIER_DEG) if "deg" in params else (None, np.zeros(len(items), bool))
    xu, fu = solve_chain(own_du, w, links_du, link_q, OUTLIER_UM) if "du" in params else (None, np.zeros(len(items), bool))
    xv, _ = solve_chain(own_dv, w_dv, links_dv, link_q, OUTLIER_UM) if "dv" in params else (None, None)
    out = []
    for i, (it, e) in enumerate(zip(items, est)):
        anchor = it[0] in fixed
        pick = lambda x: None if x is None else 0.0 if anchor else float(x[i])
        out.append({"n": int(it[0]), "own_deg": None if e is None or anchor else float(own_deg[i]),
                    "own_du": None if e is None or anchor else float(own_du[i]), "conf": float(conf[i]),
                    "deg": pick(xd), "du": pick(xu), "dv": pick(xv),
                    "flag": bool(sym and (fd[i] or fu[i] or conf[i] < 0.2) and not anchor), "anchor": anchor})
    return out

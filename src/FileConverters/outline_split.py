"""
outline_split.py

Step 4's "Split outline" (step4_pieces.PiecesTool.split_outline): a section's outline cut in two along a straight line, either at its
narrowest point (narrowest) or through two lines of it the user selected (through). Geometry only: outlines are (n, 2) arrays, closed,
in any unit; nothing here knows about sections or windows.
"""

import numpy as np

MIN_PART = 0.002                 # (narrowest: a part under this share of the outline's area is a bump of it, not something joined to it)
MAX_RATIO = 1.2                  # (narrowest: a line across this long for the smaller part's size is no neck: an ellipse's halves have 1.4 or more)


def _cross(a, b):
    return a[..., 0] * b[..., 1] - a[..., 1] * b[..., 0]


def area(P):
    """Signed area."""
    P = np.asarray(P, float)
    return 0.5 * float(_cross(P, np.roll(P, -1, axis=0)).sum()) if len(P) >= 3 else 0.0


def tidy(P, tol=1e-9):
    """The outline without points repeated in a row, or spikes of no width (out to a point and straight back: what is left of the
    bridge of a merge once it is cut)."""
    P = [tuple(p) for p in np.asarray(P, float)]
    same = lambda a, b: abs(a[0] - b[0]) <= tol and abs(a[1] - b[1]) <= tol
    i = 0
    while len(P) >= 3 and i < len(P):
        if same(P[i], P[(i + 1) % len(P)]):
            del P[(i + 1) % len(P)]
        elif same(P[i - 1], P[(i + 1) % len(P)]):
            del P[i]
        else:
            i += 1
            continue
        i = max(min(i, len(P)) - 2, 0)
    return np.array(P, float).reshape(-1, 2)


def chord_inside(P, a, b):
    """Whether the straight line from a to b (both on the outline P) runs inside P without crossing it on the way."""
    d = b - a
    L = float(np.hypot(*d))
    if L < 1e-9:
        return True
    A, B = P, np.roll(P, -1, axis=0)
    e, eps = B - A, 1e-9 * L * L
    sa, sb = _cross(d, A - a), _cross(d, B - a)                     # (which side of the cut the ends of each edge are on)
    ta, tb = _cross(e, a - A), _cross(e, b - A)                     # (which side of each edge the cut's ends are on)
    k = 1e-9 * np.maximum(np.hypot(e[:, 0], e[:, 1]) * L, 1e-12)
    if np.any((((sa > eps) & (sb < -eps)) | ((sa < -eps) & (sb > eps))) & (((ta > k) & (tb < -k)) | ((ta < -k) & (tb > k)))):
        return False
    m = a + d * np.array([[0.25], [0.5], [0.75]])                   # (even-odd rule)
    for x, y in m:
        up = (A[:, 1] > y) != (B[:, 1] > y)
        with np.errstate(divide="ignore", invalid="ignore"):
            xs = A[:, 0] + (y - A[:, 1]) * e[:, 0] / e[:, 1]
        if int((up & (x < xs)).sum()) % 2 == 0:
            return False
    return True


def cut(P, i, a, j, b):
    """The two outlines of P cut from the point a on its edge i (from vertex i to the next) to the point b on its edge j."""
    if i > j:
        i, a, j, b = j, b, i, a
    return tidy(np.vstack([[a], P[i + 1:j + 1], [b]])), tidy(np.vstack([[b], P[j + 1:], P[:i + 1], [a]]))


def _with_points(P, pts, tol):
    """The outline P with those of `pts` that lie on its lines put in as vertices."""
    out = []
    for k in range(len(P)):
        a, d = P[k], P[(k + 1) % len(P)] - P[k]
        out.append(a)
        L = float(np.hypot(*d))
        if L <= tol:
            continue
        u = (pts - a) @ d / L
        on = np.flatnonzero((np.abs(_cross(d / L, pts - a)) <= tol) & (u > tol) & (u < L - tol))
        out += [pts[i] for i in on[np.argsort(u[on])]]
    return np.array(out)


def join(polys):
    """One outline from parts of an outline that was cut (narrowest, through; also cut more than once): put together again along the cuts
    they share; one that touches none of the others by a bridge of no width, between the closest points (as step 2's merge does)."""
    left = [q if area(q) >= 0 else q[::-1] for q in (np.asarray(q, float).reshape(-1, 2) for q in polys)]
    tol = 1e-7 * float(np.ptp(np.vstack(left), axis=0).max())

    def along_cut(A, B):
        A, B = _with_points(A, B, tol), _with_points(B, A, tol)
        close = np.hypot(A[:, None, 0] - B[None, :, 0], A[:, None, 1] - B[None, :, 1]) <= tol
        shared = close & np.roll(np.roll(close, -1, 0), 1, 1)       # (A's vertex k is B's m, and A's next is B's one before)
        ks, ms = np.nonzero(shared)
        if not len(ks):
            return None
        n = [float(np.hypot(*(A[(k + 1) % len(A)] - A[k]))) for k in ks]
        k, m = ks[int(np.argmax(n))], ms[int(np.argmax(n))]
        return tidy(np.vstack([np.roll(A, -(k + 1), axis=0), np.roll(B, -m, axis=0)[1:-1]]), tol)

    def bridged(A, B):
        A, B = _with_points(A, B, tol), _with_points(B, A, tol)
        d = np.hypot(A[:, None, 0] - B[None, :, 0], A[:, None, 1] - B[None, :, 1])
        i, j = np.unravel_index(int(np.argmin(d)), d.shape)
        return float(d[i, j]), np.vstack([A[:i + 1], np.roll(B, -j, axis=0), B[j:j + 1], A[i:]])
    out = left.pop(0)
    while left:
        for n, q in enumerate(left):
            one = along_cut(out, q)
            if one is not None:
                break
        else:
            n, one = min(((n, bridged(out, q)) for n, q in enumerate(left)), key=lambda e: e[1][0])
            one = one[1]
        out = one
        del left[n]
    return out


def with_holes(P, holes):
    """The outline P with holes in it: from its closest vertex to each a line of no width there, round it the other way, and back."""
    P = P if area(P) >= 0 else P[::-1]
    left = [q[::-1] if area(q) >= 0 else q for q in holes]
    while left:
        D = [np.hypot(P[:, None, 0] - q[None, :, 0], P[:, None, 1] - q[None, :, 1]) for q in left]
        n = int(np.argmin([d.min() for d in D]))
        q = left.pop(n)
        i, j = np.unravel_index(int(np.argmin(D[n])), D[n].shape)
        P = np.vstack([P[:i + 1], np.roll(q, -j, axis=0), q[j:j + 1], P[i:]])
    return P


def _dense(P, step):
    """Points along the outline at most `step` apart, its vertices among them: (points, the edge each is on)."""
    pts, edge = [], []
    for k in range(len(P)):
        a, b = P[k], P[(k + 1) % len(P)]
        n = max(1, int(np.ceil(np.hypot(*(b - a)) / step)))
        pts.append(a + (b - a) * (np.arange(n) / n)[:, None])
        edge += [k] * n
    return np.vstack(pts), np.array(edge)


def narrowest(P, min_part=MIN_PART, samples=500):
    """P cut in two at its narrowest point, as (one, other), or None if it has none (MAX_RATIO). Narrow is for the size of what it joins: the
    line across is measured against the smaller part's size (the square root of its area), so a small piece on a small neck and a
    hemisphere on a wide one are both found, and the tip of a corner, or the end of a long strip, is not. A bridge of no width (left
    by a merge) always comes first. (Not section_project.split_polygon, step 2's: that one counts vertices, and refuses parts under
    10 % of the area, as most debris is.)"""
    P = np.asarray(P, float).reshape(-1, 2)
    total = area(P)
    if len(P) < 4 or not total:
        return None
    if total < 0:
        P, total = P[::-1], -total
    shift = P.mean(0)
    P = P - shift
    e = np.roll(P, -1, axis=0) - P
    Q, edge = _dense(P, float(np.hypot(e[:, 0], e[:, 1]).sum()) / samples)
    n = len(Q)
    C = np.concatenate([[0.0], np.cumsum(_cross(Q[:-1], Q[1:]))])   # (twice the area swept from point 0 to each)
    found = []
    for i in range(n - 2):
        j = np.arange(i + 2, n)
        one = 0.5 * (C[j] - C[i] + _cross(Q[j], Q[i][None]))        # (signed: a gap between two lobes counts below 0)
        small = np.minimum(one, total - one)
        ok = small >= min_part * total
        if ok.any():
            d = np.hypot(Q[j, 0] - Q[i, 0], Q[j, 1] - Q[i, 1])[ok] / np.sqrt(small[ok])
            for k in np.argsort(d)[:8]:
                if d[k] > MAX_RATIO:
                    break
                found.append((float(d[k]), i, int(j[ok][k])))
    for _score, i, j in sorted(found):
        if chord_inside(P, Q[i], Q[j]):
            parts = cut(P, edge[i], Q[i], edge[j], Q[j])
            if min(len(q) for q in parts) >= 3:
                return tuple(q + shift for q in parts)
    return None


def same_line(P, k, tol=0.5):
    """The lines of the outline P that lie on its line k from end to end, itself first: two parts that were merged (in step 2, or found as one
    section) are joined by a line drawn twice, there and back. tol: in P's unit (um)."""
    P = np.asarray(P, float).reshape(-1, 2)
    Q = np.roll(P, -1, axis=0)
    off = lambda U, V: np.hypot(U[:, 0] - V[0], U[:, 1] - V[1])
    on = np.minimum(np.maximum(off(P, Q[k]), off(Q, P[k])), np.maximum(off(P, P[k]), off(Q, Q[k]))) <= tol
    return [k] + [int(j) for j in np.flatnonzero(on) if j != k]


def runs(n, selected):
    """The edges of an outline of n vertices whose two ends are both selected, in unbroken runs: [[edge, ...], ...]."""
    on = [k in selected and (k + 1) % n in selected for k in range(n)]
    if all(on):
        return [list(range(n))]
    start = next(k for k in range(n) if not on[k])
    out, run = [], []
    for k in list(range(start, start + n)):
        if on[k % n]:
            run.append(k % n)
        elif run:
            out.append(run)
            run = []
    return out + ([run] if run else [])


def through(P, one, other):
    """P cut in two through two of its lines, `one` and `other` (each a list of edges in a row). A single line each: from the middle
    of one to the middle of the other; with more, where the two runs come closest. None if no straight cut between them stays inside."""
    P = np.asarray(P, float).reshape(-1, 2)
    at = lambda k, u: P[k] + (P[(k + 1) % len(P)] - P[k]) * u
    us = (0.5,) if len(one) == len(other) == 1 else np.linspace(0, 1, 11)
    ends = lambda run: [(k, at(k, u)) for k in run for u in us]
    A, B = ends(one), ends(other)
    D = np.hypot(*(np.array([a for _, a in A])[:, None] - np.array([b for _, b in B])[None]).transpose(2, 0, 1))
    for f in np.argsort(D, axis=None)[:4000]:
        (i, a), (j, b) = A[int(f) // len(B)], B[int(f) % len(B)]
        if i != j and chord_inside(P, a, b):
            parts = cut(P, i, a, j, b)
            if min(len(q) for q in parts) >= 3 and all(area(q) * area(P) > 0 for q in parts):
                return parts
    return None

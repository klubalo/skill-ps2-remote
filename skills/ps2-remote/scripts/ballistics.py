# SPDX-License-Identifier: GPL-3.0-or-later
"""Pointer ballistics of a target PC and move plans for it.

The target's operating system turns each PS/2 packet (dx, dy counts) into a pointer move; with
pointer acceleration the move depends on the packet's speed and, on Windows, on the packet
before it. `ps2.py calibrate --full` measures that from the picture (or from the real cursor on
this PC) and stores it as the calibration's `pointer` section:

    {"speed_metric": "max_plus_half_min",              how the target measures a packet's speed
     "segments": [[0, 0.57], [1.5, 0.86], [4.4, 1.3], [13.5, 2.68]],    speed where a segment
                                                       starts, output per count in it
     "history": "segment_average",                     the packet before matters (see below)
     "gain": [[1, 0.57], [2, 0.64], ... [127, 2.51]]}  output / count at some speeds (to read)

Output is in reference counts: what 8-count steps along one axis move (the calibration's gx/gy
turn them into picture pixels), so the gain at speed 8 is 1. Y(s), the output of one packet of
speed s, is a continuous piecewise-linear curve through 0 with the segments' slopes.

Windows' "Enhance pointer precision" is such a curve (its default SmoothMouseXCurve breaks at
about 1.5, 4.4 and 13.5 counts per packet) with a memory of one packet: a packet in a higher
segment than the one before it moves the mean of Y and of the line of the previous packet's
segment. Measured on Windows 11: 127 counts move 196 px after a 1-count packet, 242 px after an
8-count one and 318 px after a 16-count one; slower packets after faster ones move as Y says;
a pause, even 3 s, changes nothing. A plan therefore starts with one 1-count packet: it lies in
the lowest segment, so its output does not depend on what moved the pointer before, and every
packet after it is predictable. Profiles with only `gain` (older ones) are interpolated between
the measured speeds, without memory.

`plan()` turns a wanted move into packets: "fast" (the largest packets), "natural" (a human-like
bell-shaped speed profile on a slight arc, ~0.3-0.8 s), "steady" (8-count packets, on the line
within ~1 count: drawing). Each packet's error is carried into the next one, so the predicted
end is within about half a count of the target.
"""
import bisect
import math

MAX_XY = 127  # PS/2 packet limit per axis (firmware kMaxXY)
METRICS = ("max_plus_half_min", "euclid", "max")
HISTORIES = ("segment_average", "none")
REF_SPEED = 8
PRIMER = 1  # counts of the packet a plan starts with
ARC = 0.04  # a natural move's arc: its bulge as a share of the distance
WIN_BREAKS = (0.43, 1.25, 3.86)  # Windows' default SmoothMouseXCurve points (its 40 lies beyond any packet)


def speed(dx, dy, metric):
    ax, ay = abs(dx), abs(dy)
    if metric == "euclid":
        return math.hypot(ax, ay)
    if metric == "max_plus_half_min":
        return max(ax, ay) + min(ax, ay) / 2
    if metric == "max":
        return max(ax, ay)
    raise ValueError(f"unknown speed metric {metric!r}")


class Model:
    def __init__(self, pointer):
        self.metric = pointer.get("speed_metric", "max_plus_half_min")
        if self.metric not in METRICS:
            raise ValueError(f"unknown speed_metric {self.metric!r}")
        segs = pointer.get("segments")
        self.history = pointer.get("history", "none") if segs else "none"
        if self.history not in HISTORIES:
            raise ValueError(f"unknown history {self.history!r}")
        if segs:
            segs = sorted((float(a), float(k)) for a, k in segs)
            if segs[0][0] != 0 or any(k <= 0 for _, k in segs):
                raise ValueError("segments must start at speed 0 and have positive slopes")
            self.breaks = [a for a, _ in segs]
            self.slopes = [k for _, k in segs]
            self.icpt = [0.0]
            for i in range(1, len(segs)):
                b = self.breaks[i]
                self.icpt.append(self.slopes[i - 1] * b + self.icpt[i - 1] - self.slopes[i] * b)
            self.smax = float(pointer.get("max_speed", MAX_XY))
            self.nodes = None  # the curve is known between the measured speeds: any speed will do
            return
        pts = sorted((float(s), float(g)) for s, g in pointer["gain"] if float(s) > 0)
        if not pts:
            raise ValueError("pointer model without gain points")
        self.s, self.o = [0.0], [0.0]
        for s, g in pts:
            self.s.append(s)
            self.o.append(max(s * g, self.o[-1] + 1e-6))  # keep Y increasing, so it can be inverted
        self.smax = self.s[-1]
        self.nodes = self.s[1:]  # the measured speeds: only there the output is known

    def seg(self, s):
        return bisect.bisect_right(self.breaks, s) - 1

    def line(self, i, s):
        return self.slopes[i] * s + self.icpt[i]

    def o_of(self, s):
        """Y(s): output of one packet of speed s after one at least as fast."""
        if s <= 0:
            return 0.0
        if self.nodes is None:
            return self.line(self.seg(s), s)
        if s >= self.smax:
            return self.o[-1] * s / self.smax
        i = bisect.bisect_right(self.s, s)
        s0, s1, o0, o1 = self.s[i - 1], self.s[i], self.o[i - 1], self.o[i]
        return o0 + (o1 - o0) * (s - s0) / (s1 - s0)

    def o_after(self, prev, s):
        """Output of a packet of speed s right after one of speed prev (None: not known)."""
        y = self.o_of(s)
        if self.history != "segment_average" or prev is None or s <= 0:
            return y
        i, j = self.seg(prev), self.seg(s)
        return y if j <= i else (y + self.line(i, s)) / 2

    def out(self, dx, dy, prev=None):
        """Predicted pointer move (reference counts) for one packet dx, dy."""
        sp = speed(dx, dy, self.metric)
        if sp == 0:
            return 0.0, 0.0
        f = self.o_after(prev, sp) / sp
        return dx * f, dy * f

    def s_for(self, o, prev=None):
        """The speed whose packet (after one of speed prev) moves o: o_after grows with s."""
        if o <= 0:
            return 0.0
        top = self.o_after(prev, self.smax)
        if o >= top:
            return self.smax * o / top
        lo, hi = 0.0, self.smax
        for _ in range(40):
            mid = (lo + hi) / 2
            if self.o_after(prev, mid) < o:
                lo = mid
            else:
                hi = mid
        return (lo + hi) / 2

    def predict(self, seq, prev=None):
        """Output of a packet sequence [[dx, dy, n], ...] (n equal packets in a row). An entry with
        n = 0 is the packet that moved the pointer just before (only the memory needs it)."""
        ox = oy = 0.0
        for dx, dy, n in seq:
            if n < 0 or not (dx or dy):
                continue
            if n == 0:
                prev = speed(dx, dy, self.metric)
                continue
            o = self.out(dx, dy, prev)
            prev = speed(dx, dy, self.metric)
            r = self.out(dx, dy, prev)  # the rest: after a packet as fast
            ox += o[0] + r[0] * (n - 1)
            oy += o[1] + r[1] * (n - 1)
        return ox, oy


def _exact(model, s):
    """Integer packets (major >= minor >= 0) of exactly speed s (gain-only models: only there the
    output was measured; between measured speeds it is interpolated)."""
    key = (model.metric, s)
    if key not in _EXACT:
        out = []
        if model.metric == "max_plus_half_min":
            for b in range(0, int(s) + 1):
                a = s - b / 2
                if a == int(a) and b <= a <= MAX_XY:
                    out.append((int(a), b))
        elif model.metric == "max" and s == int(s) and s <= MAX_XY:
            out = [(int(s), b) for b in range(0, int(s) + 1)]
        elif model.metric == "euclid":
            for b in range(0, int(s / math.sqrt(2)) + 1):
                a = math.sqrt(s * s - b * b)
                if abs(a - round(a)) < 1e-9 and round(a) <= MAX_XY:
                    out.append((round(a), b))
        _EXACT[key] = out
    return _EXACT[key]


_EXACT = {}


def _node_candidates(model, s, want, prev):
    """Packets of measured speed s pointing into the octant of `want`, with their outputs; the
    rounded packet along `want` when no integer packet has exactly that speed (euclid)."""
    sx = 1 if want[0] >= 0 else -1
    sy = 1 if want[1] >= 0 else -1
    res = []
    for a, b in _exact(model, s):
        for p in ((a * sx, b * sy), (b * sx, a * sy)):
            res.append((p, model.out(*p, prev)))
    if not res:
        d = math.hypot(*want)
        ux, uy = want[0] / d, want[1] / d
        t = s / speed(ux, uy, model.metric)
        p = (round(t * ux), round(t * uy))
        if p != (0, 0) and abs(p[0]) <= MAX_XY and abs(p[1]) <= MAX_XY:
            res.append((p, model.out(*p, prev)))
    return res


def _near_candidates(model, s, want, prev, smax):
    """Integer packets around speed s along `want`, with their outputs (segment models)."""
    d = math.hypot(*want)
    ux, uy = want[0] / d, want[1] / d
    mu = speed(ux, uy, model.metric)
    found = set()
    for ss in (s - 1, s, s + 1):
        if ss <= 0:
            continue
        fx, fy = ss / mu * ux, ss / mu * uy
        for px in {math.floor(fx), math.ceil(fx)}:
            for py in {math.floor(fy), math.ceil(fy)}:
                if (px, py) != (0, 0) and abs(px) <= MAX_XY and abs(py) <= MAX_XY \
                        and speed(px, py, model.metric) <= smax + 1e-9:
                    found.add((px, py))
    return [(p, model.out(*p, prev)) for p in found]


def _packet(model, want, smax, nearest=False, line=None, pos=(0.0, 0.0), prev=None):
    """A packet for the wanted output vector: the fastest one whose output does not pass it and
    that keeps the path nearest to `line` (the whole move's unit vector, from 0,0; `pos` = where
    the packets so far end) - nearest=False -, or the one whose output is closest to it."""
    d = math.hypot(*want)
    if d == 0:
        return (0, 0), (0.0, 0.0)
    lx, ly = line if line else (want[0] / d, want[1] / d)
    px0, py0 = pos if line else (0.0, 0.0)

    def pick(cands):
        if nearest:
            return min(((math.hypot(want[0] - o[0], want[1] - o[1]), p, o) for p, o in cands), default=None)
        return min(((abs((px0 + o[0]) * ly - (py0 + o[1]) * lx), p, o) for p, o in cands
                    if math.hypot(*o) <= d + 0.5), default=None)

    if model.nodes is not None:
        best = None
        for s in reversed(model.nodes):
            if s > smax:
                continue
            c = pick(_node_candidates(model, s, want, prev))
            if c is None:
                continue
            if not nearest:
                return c[1], c[2]
            if best is None or c[0] < best[0]:
                best = c
        return (best[1], best[2]) if best else ((0, 0), (0.0, 0.0))
    mu = speed(want[0] / d, want[1] / d, model.metric)
    top = min(smax, model.s_for(d * mu, prev))
    if nearest:
        c = pick(_near_candidates(model, max(top, 1.0), want, prev, smax))
        return (c[1], c[2]) if c else ((0, 0), (0.0, 0.0))
    s = top
    while s > -1:
        c = pick(_near_candidates(model, max(s, 1.0), want, prev, smax))
        if c:
            return c[1], c[2]
        s -= 1
    return (0, 0), (0.0, 0.0)


def natural_duration(dist):
    """Seconds for a human-like move of `dist` reference counts (~px): Fitts' law with a 20 px
    target, a = 0.15 s, b = 0.1 s/bit -> 100 px 0.41 s, 1000 px 0.72 s."""
    return 0.15 + 0.1 * math.log2(1 + dist / 20)


def arc_side(start, end, bounds, arc=ARC):
    """+1 or -1: the side a natural move from start to end (pixels) bulges to, so that its arc
    stays inside bounds (x0, y0, x1, y1 - the screen): the pointer stops at an edge, and the arc's
    way back would then end the move off target (a move along the left edge ended 40 px right)."""
    dx, dy = end[0] - start[0], end[1] - start[1]
    d = math.hypot(dx, dy)
    if d < 1 or not bounds:
        return 1
    nx, ny = -dy / d, dx / d

    def margin(sign):
        worst = math.inf
        for k in range(1, 20):
            t = k / 20
            b = sign * arc * d * math.sin(math.pi * t)
            x, y = start[0] + dx * t + nx * b, start[1] + dy * t + ny * b
            worst = min(worst, x - bounds[0], bounds[2] - 1 - x, y - bounds[1], bounds[3] - 1 - y)
        return worst

    m_pos, m_neg = margin(1), margin(-1)
    return 1 if m_pos >= 0 or m_pos >= m_neg else -1


def plan(model, rx, ry, mode="fast", max_speed=None, period_s=0.01, arc=ARC, prev=None, side=1):
    """Packets for a move of rx, ry reference counts. Returns (steps, predicted end): steps are
    /batch acts (mouse_move, or delay where a natural move rests for one packet period). prev:
    the speed of the target's last packet if known; else a model with memory starts with a
    1-count packet. side: +1/-1, the side a natural move's arc bulges to (arc_side)."""
    if mode not in ("fast", "natural", "steady"):
        raise ValueError(f"unknown move mode {mode!r}")
    smax = min(max_speed or model.smax, model.smax)
    if mode == "steady":
        smax = min(smax, REF_SPEED)
    acc = [0.0, 0.0]
    steps = []
    last = [prev]

    def emit(p, o):
        steps.append({"act": "mouse_move", "dx": p[0], "dy": p[1]})
        acc[0] += o[0]
        acc[1] += o[1]
        last[0] = speed(p[0], p[1], model.metric)

    dist = math.hypot(rx, ry)
    if dist < 0.5:
        return [], (0.0, 0.0)
    if model.history != "none" and prev is None:
        p = (int(math.copysign(PRIMER, rx)), 0) if abs(rx) >= abs(ry) else (0, int(math.copysign(PRIMER, ry)))
        emit(p, model.out(*p))
    line = (rx / dist, ry / dist)
    if mode == "natural" and dist >= 2:
        n = max(3, round(natural_duration(dist) / period_s))
        nx, ny = -line[1], line[0]  # perpendicular: the arc bulges to one side, like a hand's
        small = model.o_of(1.0)
        for i in range(1, n + 1):
            t = i / n
            along = 10 * t ** 3 - 15 * t ** 4 + 6 * t ** 5  # minimum-jerk position profile
            off = side * arc * dist * math.sin(math.pi * along)  # by the way made, not by time: no hooks
            want = (rx * along + nx * off - acc[0], ry * along + ny * off - acc[1])
            p, o = (0, 0), None
            if math.hypot(*want) >= 0.75 * small:
                p, o = _packet(model, want, smax, nearest=True, prev=last[0])
                if o is not None and o[0] * line[0] + o[1] * line[1] < 0:
                    p = (0, 0)  # never back along the line (a hand does not jitter)
            if p == (0, 0):
                steps.append({"act": "delay", "ms": round(period_s * 1000)})
            else:
                emit(p, o)
    for _ in range(400):  # fast / steady, and what a natural move left
        res = (rx - acc[0], ry - acc[1])
        before = math.hypot(*res)
        if before < 0.5:
            break
        p, o = _packet(model, res, smax, line=line, pos=acc, prev=last[0])
        if p == (0, 0) or math.hypot(res[0] - o[0], res[1] - o[1]) >= before:
            break  # no packet brings it closer any more (the slowest one moves more than is left)
        emit(p, o)
    while steps and steps[-1]["act"] == "delay":
        steps.pop()
    return steps, (acc[0], acc[1])


def reference_moves(model, rx, ry):
    """Packets for a move of rx, ry reference counts whose end is known best: a primer, then
    REF_SPEED-count packets along one axis at a time (x and y in turn, a staircase), then up to
    two smaller packets per axis. A pure-axis REF_SPEED packet is the model's unit, so the end
    does not depend on how well the model knows the other speeds (a diagonal 7,1 or 5,3 packet
    lies between the measured speeds, where a model from a picture is ~0.1-0.5 % off). Measured
    on Windows 11 from home: within -1..+2 px across 1700 px (diagonal steady packets: +2.6).
    Returns (steps, predicted end)."""
    acc = [0.0, 0.0]
    steps = []
    last = [None]

    def emit(dx, dy):
        o = model.out(dx, dy, last[0])
        acc[0] += o[0]
        acc[1] += o[1]
        last[0] = speed(dx, dy, model.metric)
        steps.append({"act": "mouse_move", "dx": dx, "dy": dy})

    if abs(rx) < 0.5 and abs(ry) < 0.5:
        return [], (0.0, 0.0)
    sx, sy = (1 if rx >= 0 else -1), (1 if ry >= 0 else -1)
    if model.history != "none":
        emit(*((sx * PRIMER, 0) if abs(rx) >= abs(ry) else (0, sy * PRIMER)))
    want, sign = (rx, ry), (sx, sy)
    for _ in range(4000):  # REF_SPEED packets, x and y in turn, while one moves at most 0.5 too far
        moved = False
        for ax in (0, 1):
            if abs(want[ax] - acc[ax]) >= REF_SPEED - 0.5:
                emit(*((sign[0] * REF_SPEED, 0) if ax == 0 else (0, sign[1] * REF_SPEED)))
                moved = True
        if not moved:
            break
    for ax in (0, 1):  # the rest: up to two smaller packets per axis
        for _ in range(2):
            res = want[ax] - acc[ax]
            best = min(range(-REF_SPEED + 1, REF_SPEED),
                       key=lambda r: abs(res - model.out(*((r, 0) if ax == 0 else (0, r)), last[0])[ax]))
            if not best:
                break
            emit(*((best, 0) if ax == 0 else (0, best)))
    return steps, (acc[0], acc[1])


# ---- fitting the model to measured runs ------------------------------------------------------

def _features(breaks, metric, history, seq):
    """Run output as (fx, fy) . theta, where Y(s) = theta . (s, max(0, s - b1), ...)."""
    n = 1 + len(breaks)

    def phi(s):
        return [s] + [max(0.0, s - b) for b in breaks]

    def slope(a):  # Y'(a): which slopes add up in a's segment
        return [1.0] + [1.0 if a >= b else 0.0 for b in breaks]

    def idx(s):
        return sum(1 for b in breaks if b <= s)

    fx, fy = [0.0] * n, [0.0] * n
    prev = None
    for dx, dy, cnt in seq:
        s = speed(dx, dy, metric)
        if s == 0 or cnt < 0:
            continue
        if cnt == 0:  # the packet before the run: sets the memory only
            prev = s
            continue
        if history == "segment_average" and prev is not None and idx(s) > idx(prev):
            first = [(pb + pa + qa * (s - prev)) / 2 for pb, pa, qa in zip(phi(s), phi(prev), slope(prev))]
        else:
            first = phi(s)
        rest = phi(s)
        for i in range(n):
            f = first[i] + (cnt - 1) * rest[i]
            fx[i] += dx / s * f
            fy[i] += dy / s * f
        prev = s
    return fx, fy


def _solve(rows, n):
    a = [[0.0] * n for _ in range(n)]
    b = [0.0] * n
    for f, t, w in rows:
        for i in range(n):
            b[i] += w * f[i] * t
            for j in range(n):
                a[i][j] += w * f[i] * f[j]
    for i in range(n):
        a[i][i] += 1e-9 * (1 + a[i][i])
    for c in range(n):  # Gauss-Jordan with partial pivoting
        r = max(range(c, n), key=lambda k: abs(a[k][c]))
        a[c], a[r], b[c], b[r] = a[r], a[c], b[r], b[c]
        piv = a[c][c] or 1e-12
        for k in range(n):
            if k != c and a[k][c]:
                m = a[k][c] / piv
                for j in range(c, n):
                    a[k][j] -= m * a[c][j]
                b[k] -= m * b[c]
    return [b[i] / (a[i][i] or 1e-12) for i in range(n)]


def _fit_fixed(feats, runs, breaks):
    """Least squares for theta with fixed breaks; error = rms of |predicted - measured| / size."""
    n = 1 + len(breaks)
    rows = []
    for (fx, fy), r in zip(feats, runs):
        w = 1.0 / max(math.hypot(*r["out"]), 20.0) ** 2  # relative errors: long runs do not dominate
        rows.append((fx, r["out"][0], w))
        rows.append((fy, r["out"][1], w))
    th = _solve(rows, n)
    errs = []
    for (fx, fy), r in zip(feats, runs):
        px = sum(a * b for a, b in zip(fx, th))
        py = sum(a * b for a, b in zip(fy, th))
        errs.append(math.hypot(px - r["out"][0], py - r["out"][1]) / max(math.hypot(*r["out"]), 20.0))
    return math.sqrt(sum(e * e for e in errs) / len(errs)), th, errs


def _search(runs, metric, history, breaks=None):
    def try_breaks(br):
        feats = [_features(br, metric, history, r["seq"]) for r in runs]
        e, th, errs = _fit_fixed(feats, runs, br)
        if any(sum(th[:i + 1]) <= 0 for i in range(len(th))):  # a slope <= 0: not a pointer curve
            e += 1.0
        return e, list(br), th, errs

    if breaks is not None:
        return try_breaks(breaks)
    best = None
    c = 2.0
    while c <= 6.0 + 1e-9:  # Windows' curve shape, scaled: one parameter
        r = try_breaks([c * x for x in WIN_BREAKS])
        if best is None or r[0] < best[0]:
            best = r
        c += 0.05
    for _ in range(2):  # then each break on its own
        for i in range(len(WIN_BREAKS)):
            for k in range(31):
                br = list(best[1])
                br[i] *= 0.7 + 0.02 * k
                if br[0] > 0 and all(x < y for x, y in zip(br, br[1:])):
                    r = try_breaks(br)
                    if r[0] < best[0]:
                        best = r
    return best


def fit(runs, fixed=None):
    """Pointer model from measured runs [{"seq": [[dx, dy, n], ...], "out": [ox, oy]}] (output in
    reference counts; each run starts with a 1-count packet, or with [dx, dy, 0]: the packet that
    moved the pointer just before it, which only sets the memory). Tries every speed metric with and
    without memory, Windows-shaped breaks scaled and then moved one by one; fixed = (metric,
    history, breaks) only solves the slopes. Returns (pointer dict, report): the pointer is scaled
    so that Y(8) = 8; report["scale"] is the factor it was divided by (multiply gx/gy with it)."""
    tries = [fixed] if fixed else [(m, h, None) for m in METRICS for h in HISTORIES]
    report = {"fits": {}}
    best = None
    for metric, history, br in tries:
        e, breaks, th, errs = _search(runs, metric, history, br)
        report["fits"][f"{metric}/{history}"] = round(e, 4)
        if best is None or e < best[0]:
            best = (e, metric, history, breaks, th, errs)
    e, metric, history, breaks, th, errs = best
    slopes = [sum(th[:i + 1]) for i in range(len(th))]
    starts = [0.0] + list(breaks)
    m = Model({"speed_metric": metric, "history": history, "segments": [[a, max(k, 1e-6)] for a, k in zip(starts, slopes)]})
    q = m.o_of(REF_SPEED) / REF_SPEED
    segs = [[round(a, 3), round(max(k, 1e-6) / q, 5)] for a, k in zip(starts, slopes)]
    m = Model({"speed_metric": metric, "history": history, "segments": segs})
    pointer = {"speed_metric": metric, "history": history, "segments": segs,
               "gain": [[s, round(m.o_of(s) / s, 4)] for s in (1, 2, 4, 8, 16, 32, 64, 127)]}
    worst = sorted(range(len(errs)), key=lambda i: -errs[i])[:3]
    report.update({"metric": metric, "history": history, "breaks": list(breaks), "scale": q, "rms": round(e, 4),
                   "worst_runs": [[runs[i]["seq"], round(errs[i], 4)] for i in worst]})
    return pointer, report

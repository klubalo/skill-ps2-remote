# SPDX-License-Identifier: GPL-3.0-or-later
"""Self-calibration of a remote target from cursor sightings (the picture only).

Every time `at`, `goto` or `drag` finds a learnt cursor (a template, see ps2.py) in the picture
after a move whose start is known, that sighting is one linear equation per axis:

    o + h[T] = start + g * (ks * slow + kf * fast) - hys * rev

o      where template T matched (its origin, picture px)
h[T]   T's hotspot in template coordinates (unknown)
start  the effective start of moves from a home corner (unknown, with a prior), or the hotspot
       of the sighting the move started from (o1 + h[T1])
slow, fast   the pointer model's output of the packets sent, split into packets of at most
       SLOW_MAX counts and faster ones (reference counts)
g      the calibration's gx / gy
ks, kf corrections of the calibration's gain for slow and fast packets (unknown, ~1)
hys    what a move loses when it turns back (unknown; Windows keeps a sub-pixel remainder of
       the pointer position and truncates it, ~0.5-1 px)
rev    the move's sign on that axis when it turns back against the motion before it, else 0

A cursor seen in the top-left home corner gives  o + h[T] = origin  (exact). A least-squares fit
with weak priors over all sightings gives every unknown at once: the same cursor seen at two
places measures the gain whatever its hotspot; a cursor seen after a move from another corner
places that corner. Sightings far off the fit (a tooltip taken for the cursor) are left out.

A cursor that is never seen in a corner (a pencil over a canvas) gets its hotspot only through
the corners its moves started from. When the picture is the target's whole screen at 1:1, the
corners are physical: the pointer stops on the screen's first and last pixel, and a move away
starts CORNER_E px beyond it (the sub-pixel remainder left by the push), mirrored at both ends;
a pointer measured without a turn-back loss keeps no remainder, and its moves start on the pixel.
The cursor is then also drawn on whole pixels, so a hotspot known well enough is rounded to one.
"""
import math

AXES = (0, 1)
CORNERS = {"top_left": (0, 0), "top_right": (1, 0), "bottom_left": (0, 1), "bottom_right": (1, 1)}  # lo/hi per axis
SLOW_MAX = 16   # packet speed (counts) up to which a packet counts as slow
OBS_MAX = 300   # sightings kept
K_SD = 0.01     # prior: the calibration's gain is right within ~1 %
HYS = 0.5       # prior for hys without a measured one (px)
HYS_SD = 0.5
CORNER_E = 0.7  # px: a move away from a home corner starts this far beyond its last pixel
                # (Windows: 0.7 after the top-left push, 0.68 / 0.94 after the bottom-right one)
CORNER_SD = 0.4  # ... within this, when the picture is the whole screen at 1:1 (see one_to_one())
TIE_SD = 0.2    # ... and the two corners of an axis mirror each other within this
HYS_NONE = 0.1  # px: a measured turn-back loss below this = no sub-pixel remainder (linear pointer,
                # e.g. Windows without "Enhance pointer precision"): corner moves start on the pixel
LO_SD = 1.0     # prior otherwise: moves from the top-left corner start within ~1 px of it
HI_SD = 3.0     # prior for the other corners on a whole-screen picture that is not 1:1
FREE_SD = 1e4   # no prior worth the name
HOT_SD = 30.0   # a template's own first guess of its hotspot, when sightings measure it
OUTLIER_PX = 3.0
N0 = 5          # unknowns before the templates' hotspots: ks, kf, hys, start lo, start hi
ASPECT_MAX = 0.02  # a 1:1 picture shows the same gain on both axes within this share
SNAP_SD = 0.5   # a hotspot known within this (px) ...
SNAP_NEAR = 0.3  # ... and this close to a whole pixel on both axes is rounded to it (1:1 only)
FIX_SD = 2.0    # px: a correction's sighting. It is aimed at a whole pixel from a whole pixel, so it
                # lands there whatever a small gain error is (and one that turns back loses what it
                # was aimed for): it tells almost nothing about the gain or hys and would pull them


def split_output(model, moves, prev=None):
    """Predicted output (reference counts) of `moves` (mouse_move acts) as
    [[slow_x, slow_y], [fast_x, fast_y]]. Without a pointer model a count moves one reference
    count (8-count steps, or 64 on a target without acceleration)."""
    import ballistics
    sl, fa = [0.0, 0.0], [0.0, 0.0]
    for st in moves:
        if st.get("act") != "mouse_move":
            continue
        dx, dy = st["dx"], st["dy"]
        if model is None:
            sl[0] += dx
            sl[1] += dy
            continue
        o = model.out(dx, dy, prev)
        sp = ballistics.speed(dx, dy, model.metric)
        part = sl if sp <= SLOW_MAX else fa
        part[0] += o[0]
        part[1] += o[1]
        prev = sp
    return [sl, fa]


def _sign(v):
    return 1 if v > 0 else -1 if v < 0 else 0


def last_dir(moves, before=None):
    """Direction of the last motion per axis after `moves` (+1 / -1, 0 = not known)."""
    d = list(before or (0, 0))
    for st in moves:
        if st.get("act") == "mouse_move":
            for a, v in enumerate((st["dx"], st["dy"])):
                if v:
                    d[a] = _sign(v)
        elif st.get("act") == "mouse_home":
            c = CORNERS.get(st.get("corner", "top_left"), (0, 0))
            d = [1 if c[0] else -1, 1 if c[1] else -1]
    return d


def reversal(before, moves):
    """Per axis: the sign of the moves' first motion if it turns back against `before`, else 0."""
    rev = [0, 0]
    seen = [False, False]
    for st in moves:
        if st.get("act") != "mouse_move":
            continue
        for a, v in enumerate((st["dx"], st["dy"])):
            if v and not seen[a]:
                seen[a] = True
                if before and before[a] and _sign(v) != before[a]:
                    rev[a] = _sign(v)
    return rev


def _invert(m):
    """Inverse of a symmetric positive definite matrix (Gauss-Jordan, partial pivoting)."""
    n = len(m)
    a = [row[:] + [1.0 if i == j else 0.0 for j in range(n)] for i, row in enumerate(m)]
    for c in range(n):
        p = max(range(c, n), key=lambda r: abs(a[r][c]))
        a[c], a[p] = a[p], a[c]
        pv = a[c][c]
        if abs(pv) < 1e-300:
            raise ValueError("singular")
        inv = 1.0 / pv
        a[c] = [v * inv for v in a[c]]
        for r in range(n):
            if r != c and a[r][c]:
                f = a[r][c]
                ar, ac = a[r], a[c]
                a[r] = [x - f * y for x, y in zip(ar, ac)]
    return [row[n:] for row in a]


def _lsq(n, rows, priors):
    """x, sd and per-row residuals of weighted least squares. rows: (coef {i: c}, value, sd);
    priors: (i or coef {i: c}, value, sd) - like rows, without residuals."""
    nm = [[0.0] * n for _ in range(n)]
    rv = [0.0] * n
    for c, v, sd in list(rows) + [(i if isinstance(i, dict) else {i: 1.0}, mu, sd) for i, mu, sd in priors]:
        w = 1.0 / (sd * sd)
        for i, ci in c.items():
            rv[i] += w * ci * v
            for j, cj in c.items():
                nm[i][j] += w * ci * cj
    inv = _invert(nm)
    x = [sum(inv[i][j] * rv[j] for j in range(n)) for i in range(n)]
    sd = [math.sqrt(max(inv[i][i], 0.0)) for i in range(n)]
    res = [sum(ci * x[i] for i, ci in c.items()) - v for c, v, _ in rows]
    return x, sd, res


def one_to_one(cal, size, exact=None):
    """Whether the picture is the target's whole screen at its own resolution: the calibration
    puts the screen's corner at the picture's (0, 0), the picture's size is known and both axes
    show the same gain. exact: the profile's say (pixel_exact yes/no), None = decide so."""
    whole = size is not None and list(cal.get("origin") or (0, 0)) == [0, 0]
    if exact is not None:
        return bool(exact) and whole
    return whole and abs(cal["gx"] / cal["gy"] - 1.0) <= ASPECT_MAX


def _rows(use, idx, a, g, origin):
    """The sightings' equations on axis a (see the module's docstring)."""
    rows = []
    for o in use:
        c = {idx[o["t"]]: 1.0}
        v = -o["o"][a]
        f = o["from"]
        ms, mf = o.get("ms", [0, 0])[a], o.get("mf", [0, 0])[a]
        sd = FIX_SD if o.get("fix") else 0.5 + 0.0004 * g[a] * (abs(ms) + abs(mf))
        if f == "home":
            rows.append((c, v + origin[a], sd))
            continue
        if ms:
            c[0] = -g[a] * ms
        if mf:
            c[1] = -g[a] * mf
        if o.get("rev", [0, 0])[a]:
            c[2] = float(o["rev"][a])
        if isinstance(f, list):
            t1 = idx[f[0]]
            c[t1] = c.get(t1, 0.0) - 1.0
            if not c[t1]:
                del c[t1]
            v += f[1 + a]
        else:
            c[3 + CORNERS[f][a]] = -1.0
        rows.append((c, v, sd))
    return rows


def _corner_priors(a, origin, size, whole, exact, e=CORNER_E):
    """Priors of the corners' effective starts on axis a (unknowns 3 = low end, 4 = high end);
    e = how far beyond its last pixel a move away from a corner starts."""
    lo = (3, origin[a] - e, CORNER_SD if exact else LO_SD)
    if not whole:
        return [lo, (4, 0.0, FREE_SD)]
    hi = (4, origin[a] + size[a] - 1 + e, CORNER_SD if exact else HI_SD)
    if not exact:
        return [lo, hi]
    return [lo, hi, ({3: 1.0, 4: 1.0}, 2 * origin[a] + size[a] - 1, TIE_SD)]


def snapped(h, exact):
    """A fitted hotspot [x, y, sd] rounded to whole pixels when that is safe, else None."""
    if not exact or h[2] > SNAP_SD:
        return None
    r = [round(h[0]), round(h[1])]
    if abs(h[0] - r[0]) > SNAP_NEAR or abs(h[1] - r[1]) > SNAP_NEAR:
        return None
    return r


def solve(templates, obs, cal, size=None, exact=None):
    """The fit from all sightings. templates: [{"id", "hot0", "sd0"}, ...]; obs: [{"t", "o",
    "from": "home" | corner | [id, ox, oy], "ms", "mf", "rev", "fix"}, ...]; size: the picture's size
    (the other corners' prior when the picture is the target's whole screen); exact: see
    one_to_one(). Returns {"k": [[ks, kf] x, y], "hys": [x, y], "start": {corner: [x, y, sd]},
    "hot": {id: [x, y, sd]}, "snap": {id: [x, y]} (hotspots rounded to whole pixels), "exact",
    "n": sightings used, "dropped": left out}."""
    templates = list({e["id"]: e for e in reversed(templates)}.values())[::-1]  # one per id
    idx = {e["id"]: N0 + i for i, e in enumerate(templates)}
    n = N0 + len(templates)
    origin = list(cal.get("origin") or (0, 0))
    g = (cal["gx"], cal["gy"])
    hys0 = cal.get("hysteresis") or [HYS, HYS]
    measured = bool(cal.get("hysteresis"))
    whole = size is not None and origin == [0, 0]
    exact = one_to_one(cal, size, exact)
    use = [o for o in obs if o["t"] in idx and (not isinstance(o["from"], list) or o["from"][0] in idx)
           and (isinstance(o["from"], list) or o["from"] == "home" or o["from"] in CORNERS)]
    sol = {"k": [], "hys": [], "lo": [], "hi": [], "hot": {}, "snap": {}, "exact": exact, "n": len(use),
           "dropped": 0}
    hot_axis = []
    for a in AXES:
        rows = _rows(use, idx, a, g, origin)
        e = 0.0 if measured and hys0[a] < HYS_NONE else CORNER_E
        priors = [(0, 1.0, K_SD), (1, 1.0, K_SD), (2, hys0[a], HYS_SD)] + _corner_priors(a, origin, size, whole, exact, e)
        priors += [(idx[e["id"]], e["hot0"][a], e.get("sd0", HOT_SD)) for e in templates]
        x, sd, res = _lsq(n, rows, priors)
        bad = [i for i, r in enumerate(res) if abs(r) > max(OUTLIER_PX, 4 * rows[i][2])]
        if bad:
            keep = [r for i, r in enumerate(rows) if i not in set(bad)]
            x, sd, _ = _lsq(n, keep, priors)
            sol["dropped"] = max(sol["dropped"], len(bad))
        sol["k"].append([round(x[0], 5), round(x[1], 5)])
        sol["hys"].append(round(x[2], 2))
        sol["lo"].append((x[3], sd[3]))
        sol["hi"].append((x[4], sd[4]))
        hot_axis.append({e["id"]: (x[idx[e["id"]]], sd[idx[e["id"]]]) for e in templates})
        sol.setdefault("k_sd", []).append([round(sd[0], 5), round(sd[1], 5)])
    for e in templates:
        (hx, sx), (hy, sy) = hot_axis[0][e["id"]], hot_axis[1][e["id"]]
        sol["hot"][e["id"]] = h = [round(hx, 2), round(hy, 2), round(max(sx, sy), 2)]
        r = snapped(h, exact)
        if r:
            sol["snap"][e["id"]] = r
    sol["start"] = {}
    for c, (sx, sy) in CORNERS.items():
        (x0, s0), (y0, s1) = sol["lo" if not sx else "hi"][0], sol["lo" if not sy else "hi"][1]
        sol["start"][c] = [round(x0, 2), round(y0, 2), round(max(s0, s1), 2)]
    del sol["lo"], sol["hi"]
    return sol

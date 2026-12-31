"""Offline test of ps2-remote's remote mouse logic against a simulated remote PC.

No ESP, no card and no input to any real PC: the picture, the pointer and the target's pointer ballistics are
simulated. Needs Pillow. Usage: python -I tests/sim_test.py [STATE_DIR]
STATE_DIR (default: a new temporary folder) is emptied first, so never point it at a real state folder.
Prints one line per check and "all passed"; exit code 1 if any check failed."""
import tempfile
import io
import json
import os
import sys
import time
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
STATE = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(tempfile.mkdtemp(prefix="ps2-sim-"))
STATE.mkdir(parents=True, exist_ok=True)
for f in STATE.glob("*"):
    f.unlink()
os.environ["PS2_STATE_DIR"] = str(STATE)
sys.path.insert(0, str(SCRIPTS))
import ps2common as pc  # noqa: E402
import screen  # noqa: E402
import ps2  # noqa: E402
import math  # noqa: E402
from PIL import Image, ImageDraw  # noqa: E402

pc.take_lock = lambda *a, **k: None
REPO = SCRIPTS.parent.parent.parent

ARROW = [(0, 0), (0, 17), (4, 13), (7, 19), (9, 18), (6, 12), (11, 12)]
PENCIL = [(0, 0), (3, -1), (14, -12), (12, -14), (1, -3)]
CROSS = [(-1, -10), (1, -10), (1, -1), (10, -1), (10, 1), (1, 1), (1, 10), (-1, 10), (-1, 1), (-10, 1), (-10, -1),
         (-1, -1)]  # tip in the middle


class Sim:
    W, H = 800, 600

    def __init__(self, accel=False, pencil_from_x=10**6, curve=False, ps=(1.0, 1.0), trunc=False):
        self.curve, self.ps = curve, ps
        self.trunc, self.rem = trunc, [0.0, 0.0]  # trunc: whole pixels, a remainder kept (Windows)
        self.sw, self.sh = self.W / ps[0], self.H / ps[1]  # the target's screen behind the picture
        self.x = self.y = 300.0
        self.btn = False
        self.ev = 0
        self.accel = accel
        self.pencil_from_x = pencil_from_x
        self.canvas = Image.new("L", (self.W, self.H), 200)
        self.clicks = []
        self.trail = []
        self.prev = None  # speed of the last packet (curve: Windows remembers it)

    # Windows "Enhance pointer precision" as measured on the bench PC (2026-12-24): speed = larger +
    # half the smaller component; a piecewise-linear curve (default SmoothMouseXCurve * 3.5); a packet
    # in a higher segment than the one before it gets the mean of the curve and the previous segment's line
    WIN = [(0.0, 0.57), (1.505, 0.855), (4.375, 1.30), (13.51, 2.68)]

    def _seg(self, s):
        return max(i for i, (b, _) in enumerate(self.WIN) if b <= s)

    def _line(self, i, s):
        y0 = 0.0
        for j in range(i):
            y0 += self.WIN[j][1] * (self.WIN[j + 1][0] - self.WIN[j][0])
        return y0 + self.WIN[i][1] * (s - self.WIN[i][0])

    def gain(self, dx, dy):
        if self.curve:
            s = max(abs(dx), abs(dy)) + min(abs(dx), abs(dy)) / 2
            if s == 0:
                return 1.0
            j = self._seg(s)
            y = self._line(j, s)
            i = self._seg(self.prev) if self.prev else j
            if i < j:
                y = (y + self._line(i, s)) / 2
            self.prev = s
            return y / s
        return 2.3 if self.accel and max(abs(dx), abs(dy)) > 8 else 1.0

    def pic(self):
        return self.x * self.ps[0], self.y * self.ps[1]

    def move(self, dx, dy):
        g = self.gain(dx, dy)
        x0, y0 = self.pic()
        if self.trunc:
            d = [dx * g + self.rem[0], dy * g + self.rem[1]]
            st = [int(v) for v in d]  # toward zero
            self.rem = [d[0] - st[0], d[1] - st[1]]
            mx, my = st
        else:
            mx, my = dx * g, dy * g
        nx = min(max(self.x + mx, 0), self.sw - 1)
        ny = min(max(self.y + my, 0), self.sh - 1)
        if self.btn:
            px, py = nx * self.ps[0], ny * self.ps[1]
            ImageDraw.Draw(self.canvas).line([(x0, y0), (px, py)], fill=0, width=1)
            self.trail.append((round(px), round(py)))
        self.x, self.y = nx, ny
        self.ev += 1

    def shape_at(self, x, y):
        return PENCIL if x >= self.pencil_from_x else ARROW

    def render(self):
        im = self.canvas.convert("RGB")
        d = ImageDraw.Draw(im)
        x, y = (round(v) for v in self.pic())
        shape = self.shape_at(x, y)
        d.polygon([(x + a, y + b) for a, b in shape], fill=(255, 255, 255), outline=(0, 0, 0))
        return im


class FakeP:
    def __init__(self, sim):
        self.sim = sim
        self.src = None

    def snap(self, before=False):
        """The picture source lags: it is shown the screen as it was lag_s ago."""
        if self.src is not None and self.src.lag_s:
            if before and not self.src.hist:
                self.src.hist.append((time.time() - 10, self.sim.render()))
            elif not before:
                self.src.hist.append((time.time(), self.sim.render()))

    def batch(self, steps):
        self.snap(before=True)
        try:
            return self._batch(steps)
        finally:
            self.snap()

    def _batch(self, steps):
        for st in steps:
            if st["act"] == "mouse_home":
                c = st.get("corner", "top_left")
                sx, sy = (1 if c.endswith("right") else -1), (1 if c.startswith("bottom") else -1)
                for _ in range(-(-st.get("distance", 4000) // 127)):
                    self.sim.move(sx * 127, sy * 127)
                self.homes = getattr(self, "homes", []) + [c]
            elif st["act"] == "mouse_move":
                self.sim.move(st["dx"], st["dy"])
        return {"ok": True, "executed": len(steps)}

    def status(self):
        return {k: {"port": {"stats": {"events": self.sim.ev}}} for k in ("keyboard", "mouse")}

    def mouse_button(self, b, down):
        self.sim.btn = down
        self.sim.ev += 1

    def mouse_click(self, b="left", count=1, hold_ms=60):
        x, y = self.sim.pic()
        self.sim.clicks.append((round(x), round(y), b, count))
        self.sim.ev += 1

    def close(self):
        pass


class SimSource(screen.Source):
    settle_s = 0.2
    lag_s = 0.0  # > 0: frames show the screen of this long ago (a capture card)

    def __init__(self, dev, sim):
        super().__init__(dev, "", "sim")
        self.sim = sim
        self.hist = []

    def grab(self):
        if not self.lag_s or not self.hist:
            return self.sim.render()
        ok = [im for t, im in self.hist if t <= time.time() - self.lag_s]
        return ok[-1] if ok else self.hist[0][1]

    def fresh(self, after=None):
        if after is not None and after > time.time():
            time.sleep(after - time.time())
        return self.grab()


HOME_CORNERS = ""


def make_ctx(sim, args, force=False, mode=None, precise=False):
    dev = SimpleNamespace(name="sim", this_pc=False, picture_crop=None, project=REPO, ignore="", home_corners=HOME_CORNERS,
                          check_target=lambda ignore=False: None)
    opts = dict(serial=False, expect=None, wait_s=0, no_guard=False, force=force, ignore_target=True,
                ignore=[], picture=None, mode=mode, precise=precise)
    ctx = ps2.Ctx(dev, list(args), opts)
    ctx._p = FakeP(sim)
    ctx._pic = SimSource(dev, sim)
    ctx._p.src = ctx._pic
    return ctx


def run(sim, fn, *args, **kw):
    ctx = make_ctx(sim, *args, **kw)
    buf = io.StringIO()
    t0 = time.time()
    try:
        with redirect_stdout(buf):
            rc = fn(ctx)
    except ps2.SkillError as e:
        return {"error": str(e), "exc": type(e).__name__}, round(time.time() - t0, 2)
    lines = [ln for ln in buf.getvalue().splitlines() if ln.startswith("{")]
    res = json.loads(lines[-1]) if lines else {}
    res["rc"] = rc
    return res, round(time.time() - t0, 2)


fails = []


def check(name, cond, info=""):
    print(("PASS " if cond else "FAIL ") + name + (f"  [{info}]" if info else ""))
    if not cond:
        fails.append(name)


# steps / line_steps
for n in (0, 1, 7, 8, 9, 63, 64, 65, -100, 560):
    for st in (8, 64):
        s = ps2.steps(n, "x", st)
        check(f"steps({n},{st}) sum", sum(m["dx"] for m in s) == n and all(abs(m["dx"]) <= st for m in s))
for dx, dy in ((0, 0), (100, 0), (37, -91), (-200, 150), (999, 1), (-13, 517), (300, 301)):
    s = ps2.line_steps(dx, dy, 8)
    check(f"line_steps({dx},{dy})", sum(m["dx"] for m in s) == dx and sum(m["dy"] for m in s) == dy
          and all(6.5 ** 2 <= m["dx"] ** 2 + m["dy"] ** 2 <= 9.5 ** 2 for m in s[:-1]))

# A: no acceleration, cursor shape changes right of x=500 (P2 = 560 counts -> pencil)
sim = Sim(accel=False, pencil_from_x=500)
screen.save_shot(SimpleNamespace(name="sim"), sim.render())
res, dt = run(sim, ps2.cmd_calibrate, [])
cal = res.get("calibration", {})
check("A calibrate ok", res.get("ok"), json.dumps(res)[:400])
check("A origin 0,0 / gain 1 / step 64", cal.get("origin") == [0, 0] and abs(cal.get("gx", 0) - 1) < 0.01
      and abs(cal.get("gy", 0) - 1) < 0.01 and cal.get("step") == 64, f"{cal} {dt}s")
check("A gain from a same-shape pair", "counts" in str(cal.get("gain_from")), str(cal.get("gain_from")))
targets = [(200, 150), (420, 330), (650, 450), (100, 500)]
for x, y in targets:
    res, dt = run(sim, lambda c: ps2.cmd_goto(c, click="left"), [str(x), str(y)])
    last = sim.clicks[-1] if sim.clicks else None
    check(f"A at {x},{y}", res.get("ok") and last and abs(last[0] - x) <= 1 and abs(last[1] - y) <= 1,
          f"{res.get('moved')} click {last} {dt}s")
# someone moves the mouse between commands -> not 'from last position'
sim.x, sim.y = 333.0, 222.0
res, dt = run(sim, lambda c: ps2.cmd_goto(c, click="left"), ["210", "160"])
check("A moved by someone -> from home", str(res.get("moved")).startswith("from home") and abs(sim.clicks[-1][0] - 210) <= 1,
      f"{res.get('moved')} {sim.clicks[-1]} {dt}s")

# B: acceleration on, arrow everywhere
sim = Sim(accel=True)
screen.save_shot(SimpleNamespace(name="sim"), sim.render())
res, dt = run(sim, ps2.cmd_calibrate, [])
cal = res.get("calibration", {})
check("B accel -> step 8", res.get("ok") and cal.get("step") == 8 and abs(cal.get("gx", 0) - 1) < 0.01,
      f"{cal.get('step')} {cal.get('gx')} notes={res.get('notes')} {dt}s")
for x, y in [(300, 200), (310, 420)]:
    res, dt = run(sim, lambda c: ps2.cmd_goto(c, click="left"), [str(x), str(y)])
    last = sim.clicks[-1]
    check(f"B at {x},{y}", res.get("ok") and abs(last[0] - x) <= 1 and abs(last[1] - y) <= 1,
          f"{res.get('moved')} click {last} {dt}s")
# drag: a triangle, straight lines although the target accelerates
pts = [(100, 100), (300, 100), (200, 250), (100, 100)]
res, dt = run(sim, ps2.cmd_drag, [str(v) for p in pts for v in p])
check("B drag ok, button up", res.get("ok") and not sim.btn, f"{res} {dt}s")


def on_segments(p, segs, tol=1.5):
    import math
    for (x1, y1), (x2, y2) in segs:
        L = math.hypot(x2 - x1, y2 - y1)
        t = max(0, min(1, ((p[0] - x1) * (x2 - x1) + (p[1] - y1) * (y2 - y1)) / (L * L)))
        if math.hypot(p[0] - (x1 + t * (x2 - x1)), p[1] - (y1 + t * (y2 - y1))) <= tol:
            return True
    return False


segs = list(zip(pts, pts[1:]))
off = [p for p in sim.trail if not on_segments(p, segs)]
check("B drag trail straight", not off and sim.trail and sim.trail[-1] == pts[-1],
      f"{len(sim.trail)} points, off {off[:5]}, end {sim.trail[-1] if sim.trail else None}")

# C: the cursor hidden (not in the picture) -> at refuses, nothing clicked
sim2 = Sim()
sim2.render = lambda: sim2.canvas.convert("RGB")
screen.save_shot(SimpleNamespace(name="sim"), sim2.render())
pc.save_cal(SimpleNamespace(name="sim"), {"origin": [0, 0], "gx": 1, "gy": 1, "step": 64, "source": "sim",
                                          "date": "x"})
res, dt = run(sim2, lambda c: ps2.cmd_goto(c, click="left"), ["200", "200"])
check("C cursor not seen -> refused, no click", res.get("exc") == "GuardError" and not sim2.clicks,
      f"{res.get('error', '')[:90]} {dt}s")


# D: pointer model - Windows-like acceleration, non-square picture scale
sim = Sim(curve=True, ps=(0.9, 0.85))
dev_sim = SimpleNamespace(name="sim")
screen.save_shot(dev_sim, sim.render())
for f in STATE.glob("cal-*"):
    f.unlink()
res, dt = run(sim, ps2.cmd_calibrate, [])
check("D quick calibrate", res.get("ok") and res["calibration"]["step"] == 8,
      f"gx {res.get('calibration', {}).get('gx')} gy {res.get('calibration', {}).get('gy')} {dt}s")
area = "100,80,640,460"
res, dt = run(sim, ps2.cmd_calibrate, ["--full", "--area", area, "--save", "simprof"])
if "error" in res: print("FULL ERROR", res)
ptr = res.get("pointer", {})
def truth(s):
    return Sim._line(sim, Sim._seg(sim, s), s) / s


y8 = truth(8)  # the model's unit: Y(8) = 8
gerr = {s: round(g / (truth(s) / y8) - 1, 4) for s, g in ptr.get("gain", [])}
check("D full: metric + memory found", ptr.get("speed_metric") == "max_plus_half_min"
      and ptr.get("history") == "segment_average", f"{ptr.get('speed_metric')} {ptr.get('history')} "
      f"fit {res.get('fit')} {dt}s")
check("D full: scale", abs(res.get("gx", 0) / (0.9 * y8) - 1) < 0.003 and abs(res.get("gy", 0) / (0.85 * y8) - 1) < 0.003,
      f"{res.get('gx')} {res.get('gy')}")
check("D full: gain curve within 1.5 %", gerr and all(abs(v) < 0.015 for v in gerr.values()), str(gerr))
check("D full: check moves ok, <= 3 px", res.get("check", {}).get("ok") and res["check"]["max_err_px"] <= 3,
      str(res.get("check")))
for mode in (None, "natural"):
    for x, y in [(150, 120), (700, 500), (420, 300), (60, 540)]:
        n0 = sim.ev
        res, dt = run(sim, lambda c: ps2.cmd_goto(c, click="left"), [str(x), str(y)], mode=mode)
        last = sim.clicks[-1]
        check(f"D at {mode or 'fast'} {x},{y}", res.get("ok") and abs(last[0] - x) <= 2 and abs(last[1] - y) <= 2,
              f"{res.get('moved')} click {last[:2]} packets {sim.ev - n0 - 1} {dt}s")
# a model 4 % off above speed 8: the cursor stops near the target -> corrected, then clicked
cal = pc.load_cal(dev_sim)
cal["pointer"]["segments"] = [[a, k * (1.04 if a > 8 else 1)] for a, k in cal["pointer"]["segments"]]
pc.save_cal(dev_sim, cal)
pc.forget_cursor(dev_sim)
res, dt = run(sim, lambda c: ps2.cmd_goto(c, click="left"), ["700", "520"])
last = sim.clicks[-1]
check("D off model -> corrected", res.get("ok") and ("again from home" in str(res.get("moved")) or "tip moved by" in str(res.get("moved"))) and abs(last[0] - 700) <= 3
      and abs(last[1] - 520) <= 3, f"{res.get('moved')} click {last[:2]} {dt}s")
# profiles
res, _ = run(sim, ps2.cmd_calibrate, ["list"])
check("D profile listed", any(r["name"] == "simprof" for r in res.get("profiles", [])), str(res)[:200])
prof = json.loads((pc.state_dir() / "profiles" / "simprof.json").read_text(encoding="utf-8"))
other = dict(pc.load_cal(dev_sim), gx=0.95)  # still the 4 % off model from above
pc.save_cal(dev_sim, other)
res, _ = run(sim, ps2.cmd_calibrate, ["load", "simprof", "--pointer-only"])
now = pc.load_cal(dev_sim)
check("D profile loaded (pointer only)", res.get("ok") and now.get("pointer") == prof["pointer"] and now["gx"] == 0.95,
      str(res)[:200])
pc.save_cal(dev_sim, dict(now, gx=prof["gx"]))
res, dt = run(sim, ps2.cmd_calibrate, ["verify"])
check("D verify", res.get("ok"), f"{res.get('check', {})} {dt}s")
# drag with the model: straight lines
sim.trail.clear()
pts = [(150, 150), (650, 150), (400, 500), (150, 150)]
res, dt = run(sim, ps2.cmd_drag, [str(v) for p in pts for v in p])
segs = list(zip(pts, pts[1:]))
off = [p for p in sim.trail if not on_segments(p, segs, tol=2.5)]  # integer trail points: +-0.7 of rounding


def seg_dev(trail, segs):
    """Per segment: (max distance of the trail points nearest to it, distance at its start, at its end)."""
    res = []
    for (x1, y1), (x2, y2) in segs:
        L = math.hypot(x2 - x1, y2 - y1)
        ds = [((px - x1) * (y2 - y1) - (py - y1) * (x2 - x1)) / L for px, py in trail
              if 15 <= ((px - x1) * (x2 - x1) + (py - y1) * (y2 - y1)) / L <= L - 15]
        near = [d for d in ds if abs(d) < 10]  # signed, away from the corners
        res.append((round(min(near), 1), round(sum(near) / len(near), 1), round(max(near), 1)) if near else None)
    return res


check("D drag straight with the model", res.get("ok") and not off and not sim.btn,
      f"{len(sim.trail)} points, off {off[:4]} per segment {seg_dev(sim.trail, segs)} start {sim.trail[0] if sim.trail else None} end {sim.trail[-1] if sim.trail else None} {dt}s")
# E: other cursor shapes - a cross (tip in the middle), a pencil (tip bottom-left): each tip is learnt
# once (from home at reference speed), later clicks use it; a model 1 % off is then corrected in place
cal = pc.load_cal(dev_sim)
cal.update(pointer=prof["pointer"], gx=prof["gx"], gy=prof["gy"])
pc.save_cal(dev_sim, cal)
sim.shape_at = lambda x, y: CROSS if x >= 450 else (PENCIL if y >= 400 else ARROW)
for x, y in [(600, 200), (700, 300), (520, 150), (200, 450), (300, 500), (150, 150), (650, 420)]:
    res, dt = run(sim, lambda c: ps2.cmd_goto(c, click="left"), [str(x), str(y)])
    last = sim.clicks[-1]
    check(f"E at {x},{y}", res.get("ok") and abs(last[0] - x) <= 2 and abs(last[1] - y) <= 2,
          f"{res.get('moved')} click {last[:2]} {dt}s")
cal = pc.load_cal(dev_sim)
cal["pointer"]["segments"] = [[a, k * (1.01 if a > 8 else 1)] for a, k in cal["pointer"]["segments"]]
pc.save_cal(dev_sim, cal)
pc.forget_cursor(dev_sim)
HOME_CORNERS = "top_left"  # a long move from the top-left corner, where 1 % shows
res, dt = run(sim, lambda c: ps2.cmd_goto(c, click="left"), ["700", "520"])
HOME_CORNERS = ""
last = sim.clicks[-1]
check("E model 1 % off, known cross -> tip moved", res.get("ok") and "tip moved by" in str(res.get("moved"))
      and abs(last[0] - 700) <= 2 and abs(last[1] - 520) <= 2, f"{res.get('moved')} click {last[:2]} {dt}s")
tips = json.loads((pc.state_dir() / "tips-sim.json").read_text(encoding="utf-8"))
check("E a template per cursor", len(tips["cursors"]) == 3,
      str([(len(e["px"]), e["hot"], e["err"], e["n"], e["how"]) for e in tips["cursors"]]))

# F: one arrow on three backgrounds (gray, white: its white fill does not show, dark: its black
# outline does not show); home lies on dark, so it is first learnt as its fill alone - the
# templates learnt on other backgrounds must end up as one, and every click within 2 px
cal = pc.load_cal(dev_sim)
cal.update(pointer=prof["pointer"], gx=prof["gx"], gy=prof["gy"])
pc.save_cal(dev_sim, cal)
(pc.state_dir() / "tips-sim.json").unlink()
pc.forget_cursor(dev_sim)
sim.shape_at = lambda x, y: ARROW
d = ImageDraw.Draw(sim.canvas)
d.rectangle((0, 0, 120, 90), fill=25)       # dark corner (home)
d.rectangle((150, 120, 400, 330), fill=255)  # white
d.rectangle((450, 120, 700, 330), fill=25)   # dark
d.rectangle((150, 380, 700, 560), fill=200)  # gray
screen.save_shot(dev_sim, sim.render())
homes = 0
for x, y in [(250, 200), (600, 450), (550, 250), (300, 300), (650, 200), (200, 500), (380, 150), (500, 420)]:
    res, dt = run(sim, lambda c: ps2.cmd_goto(c, click="left"), [str(x), str(y)])
    last = sim.clicks[-1]
    homes += "from home" in str(res.get("moved"))
    check(f"F at {x},{y}", res.get("ok") and abs(last[0] - x) <= 2 and abs(last[1] - y) <= 2,
          f"{res.get('moved')} click {last[:2]} {dt}s")
tips = json.loads((pc.state_dir() / "tips-sim.json").read_text(encoding="utf-8"))
check("F one template for the arrow", len(tips["cursors"]) == 1,
      str([(len(e["px"]), e["hot"], e["err"], e["n"], e["how"]) for e in tips["cursors"]]) + f" from home {homes}x")
# G: a small template (a piece of a cursor) must not be taken for a bigger cursor it is part of
bg = Image.new("RGB", (100, 100), (200, 200, 200))
fg_ = bg.copy()
ImageDraw.Draw(fg_).polygon([(40 + a, 40 + b) for a, b in ARROW], fill=(255, 255, 255), outline=(0, 0, 0))
seen = screen.cursor_pixels(bg, fg_, (38, 38, 54, 62))
whole = {(x - 40, y - 40): v for (x, y), v in seen.items()}
piece = {(x - 46, y - 52): v for (x, y), v in seen.items() if x >= 46 and y >= 52}
mw = screen.match_cursor(whole, fg_, seen)
mp = screen.match_cursor(piece, fg_, seen)
check("G whole template found, a piece of it not", mw and mw[:2] == (40, 40) and mp is None,
      f"whole {mw} piece ({len(piece)} of {len(seen)} px) {mp}")

# H: self-calibration. A target that keeps a sub-pixel remainder and truncates (Windows), a
# calibration with its gain 0.5 % off: clicks learn the gain corrections and the loss when turning
# back, land within 1 px, and moves start from the nearest home corner once its place is known.
import selfcal  # noqa: E402
sim = Sim(curve=True, trunc=True)
for f in list(STATE.glob("cal-*")) + list(STATE.glob("tips-*")) + list(STATE.glob("cursor-*")):
    f.unlink()
screen.save_shot(dev_sim, sim.render())
res, dt = run(sim, ps2.cmd_calibrate, [])
res, dt = run(sim, ps2.cmd_calibrate, ["--full", "--area", "100,80,640,460"])
hy = res.get("hysteresis")
check("H full: hysteresis measured", hy and all(0.3 <= h <= 1.3 for h in hy) and abs(res["gx"] / truth(8) / 8 * 8 - 1) < 0.002,
      f"hysteresis {hy} gx {res.get('gx')} gy {res.get('gy')} (true {truth(8):.5f}) check {res.get('check')} {dt}s")
full_g = (res.get("gx"), res.get("gy"))
res, dt = run(sim, ps2.cmd_calibrate, ["refit"])
check("H refit from the stored runs = the same", res.get("ok") and abs(res["gx"] - full_g[0]) < 2e-5
      and abs(res["gy"] - full_g[1]) < 2e-5, f"{res} vs {full_g}")
cal = pc.load_cal(dev_sim)
true_g = truth(8)
cal["gx"], cal["gy"] = round(cal["gx"] * 1.005, 5), round(cal["gy"] * 0.996, 5)
pc.save_cal(dev_sim, cal)
pc.forget_cursor(dev_sim)
pts = [(600, 450), (150, 120), (700, 500), (420, 300), (60, 540), (750, 80), (300, 560), (520, 200),
       (720, 560), (90, 90), (680, 330), (250, 400), (760, 520), (40, 300), (590, 70), (330, 230),
       (700, 470), (120, 500), (450, 580), (770, 40), (200, 180), (640, 540)]
errs, labels = [], []
for i, (x, y) in enumerate(pts):
    if i % 2:  # someone moved the mouse: not from the last position
        sim.x, sim.y = (sim.x + 53) % 700 + 20, (sim.y + 37) % 500 + 20
    res, dt = run(sim, lambda c: ps2.cmd_goto(c, click="left"), [str(x), str(y)])
    last = sim.clicks[-1]
    errs.append((last[0] - x, last[1] - y))
    labels.append(str(res.get("moved")))
    check(f"H at {x},{y}", res.get("ok") and abs(last[0] - x) <= 2 and abs(last[1] - y) <= 2,
          f"{res.get('moved')} click {last[:2]} {dt}s")
tips = json.loads((pc.state_dir() / "tips-sim.json").read_text(encoding="utf-8"))
(STATE / "h_tips.json").write_text(json.dumps(tips), encoding="utf-8")
(STATE / "h_cal.json").write_text(json.dumps(pc.load_cal(dev_sim)), encoding="utf-8")
fit = selfcal.solve([e for e in tips["cursors"]], tips["obs"], pc.load_cal(dev_sim), (Sim.W, Sim.H))
ks = (fit["k"][0][0] * cal["gx"] / true_g - 1, fit["k"][1][0] * cal["gy"] / true_g - 1)
check("H gain learnt within 0.15 % or 2.5 sd", all(abs(v) < max(0.0015, 2.5 * sd[0]) for v, sd in zip(ks, fit["k_sd"])),
      f"slow gain error after the fit {ks[0]:+.4f},{ks[1]:+.4f} (before +0.0050,-0.0040); k {fit['k']} sd {fit['k_sd']} "
      f"hys {fit['hys']} n {fit['n']} dropped {fit['dropped']}")
late = errs[-10:]
check("H last 10 clicks within 1 px", all(abs(a) <= 1 and abs(b) <= 1 for a, b in late), str(late))
corners = [l for l in labels if "corner" in l]
check("H other home corners used", len(corners) >= 2, f"{len(corners)}x: {corners[:3]}")
check("H corners placed", all(fit["start"][c][2] < 1.5 for c in ("bottom_right",)), str(fit["start"]))
pc.forget_cursor(dev_sim)
res, dt = run(sim, lambda c: ps2.cmd_goto(c), ["710", "530"])
check("H goto (no click) from a corner", "corner" in str(res.get("moved")) and abs(sim.x - 710) <= 2 and abs(sim.y - 530) <= 2,
      f"{res.get('moved')} cursor {sim.x},{sim.y} {dt}s")
# I: a corner that opens something on hover (a panel, like Windows 11 widgets): nothing is clicked
orig_batch = FakeP.batch


def batch_with_panel(self, steps):
    if any(st.get("act") == "mouse_home" and st.get("corner") == "bottom_left" for st in steps):
        ImageDraw.Draw(self.sim.canvas).rectangle((0, 150, 300, 600), fill=60)
    return orig_batch(self, steps)


FakeP.batch = batch_with_panel
pc.forget_cursor(dev_sim)
n_clicks = len(sim.clicks)
res, dt = run(sim, lambda c: ps2.cmd_goto(c, click="left"), ["60", "560"])
check("I panel opened at a corner -> refused, no click", "picture changed away" in str(res.get("error"))
      and len(sim.clicks) == n_clicks, f"{str(res)[:160]} {dt}s")
FakeP.batch = orig_batch
# J: a cursor never seen in a home corner (a pencil right of x=300, as over a paint canvas), a
# truncating target, the calibration's gain 0.5 % off. Its hotspot comes only through the corners'
# places; on this 1:1 picture it is rounded to a whole pixel once known, the reported tip is then
# where the click lands, and --precise puts it exactly on the target.
import re  # noqa: E402
sim = Sim(curve=True, trunc=True)
for f in list(STATE.glob("cal-*")) + list(STATE.glob("tips-*")) + list(STATE.glob("cursor-*")):
    f.unlink()
screen.save_shot(dev_sim, sim.render())
res, dt = run(sim, ps2.cmd_calibrate, [])
res, dt = run(sim, ps2.cmd_calibrate, ["--full", "--area", "100,80,640,460"])
SimSource.lag_s = 0.3  # from here on the picture lags like a capture card's
if os.environ.get("SIM_NO_SINCE"):  # the bug of 2026-12-25: frames older than the move accepted
    _wc = ps2.wait_cursor
    ps2.wait_cursor = lambda *a, since=None, **k: _wc(*a, **k)
sim.pencil_from_x = 300  # calibrated over a plain area with the arrow; the canvas shows the pencil
cal = pc.load_cal(dev_sim)
cal["gx"], cal["gy"] = round(cal["gx"] * 1.005, 5), round(cal["gy"] * 0.996, 5)
pc.save_cal(dev_sim, cal)
pc.forget_cursor(dev_sim)
pts = [(500, 300), (700, 500), (400, 120), (760, 380), (600, 200), (450, 540), (720, 100), (550, 400),
       (760, 560), (380, 250), (650, 260), (480, 470), (740, 220), (600, 560), (420, 160), (680, 420),
       (520, 330), (770, 90), (360, 500), (640, 150)]
jerr, jrep, jlab = [], [], []
for i, (x, y) in enumerate(pts):
    if i % 2:
        sim.x, sim.y = (sim.x + 53) % 400 + 330, (sim.y + 37) % 500 + 20
    res, dt = run(sim, lambda c: ps2.cmd_goto(c, click="left"), [str(x), str(y)], precise=True)
    last = sim.clicks[-1]
    m = re.findall(r"tip at (-?\d+),(-?\d+)", str(res.get("moved")))
    jerr.append((last[0] - x, last[1] - y))
    jrep.append((last[0] - int(m[-1][0]), last[1] - int(m[-1][1])) if m else None)
    jlab.append(str(res.get("moved")))
    print(f"  J {x},{y}: click {last[:2]} reported {m[-1] if m else None} {res.get('moved')} {dt}s")
tips = json.loads((pc.state_dir() / "tips-sim.json").read_text(encoding="utf-8"))
(STATE / "j_tips.json").write_text(json.dumps(tips), encoding="utf-8")
(STATE / "j_cal.json").write_text(json.dumps(pc.load_cal(dev_sim)), encoding="utf-8")
fit = selfcal.solve(tips["cursors"], tips["obs"], pc.load_cal(dev_sim), (Sim.W, Sim.H))
pencil = [e for e in tips["cursors"] if e["how"].startswith("from home")]
check("J picture 1:1 detected, pencil hotspot rounded", fit["exact"] and pencil and pencil[0]["id"] in fit["snap"],
      f"exact {fit['exact']} hot {fit['hot']} snap {fit['snap']}")
check("J reported tip = click, last 12", all(r == (0, 0) for r in jrep[-12:]), str(jrep))
check("J --precise: last 12 clicks exact", all(e == (0, 0) for e in jerr[-12:]), str(jerr))
fixes = sum(lab.count("tip moved by") for lab in jlab)
check("J corrections per click <= 1.5", fixes <= 1.5 * len(pts), f"{fixes} corrections for {len(pts)} clicks")
print(f"  J corners {fit['start']} hys {fit['hys']} k {fit['k']}")

# K: feedback 2026-12-30 - rel reports the cursor, click --at, a moved cursor refuses a click, the
# look-first marker, find without a home corner, goto that changes nothing
for f in STATE.glob("*-sim.json"):
    f.unlink()
sim = Sim()
dev_sim = SimpleNamespace(name="sim")
screen.save_shot(dev_sim, sim.render())
res, dt = run(sim, ps2.cmd_calibrate, [])
res, dt = run(sim, lambda c: ps2.cmd_goto(c, click="left"), ["300", "200"])
check("K at 300,200", res.get("ok") and abs(sim.clicks[-1][0] - 300) <= 1, f"{res.get('moved')}")
res, dt = run(sim, ps2.cmd_rel, ["40", "0"])
cur = res.get("cursor")
check("K rel reports the cursor", cur and abs(cur[0] - 340) <= 1 and abs(cur[1] - 200) <= 1, f"{res}")
n = len(sim.clicks)
res, dt = run(sim, lambda c: ps2.cmd_mouse(c, "click"), ["--at", "340", "200"])
check("K click --at where it stands", res.get("ok") and len(sim.clicks) == n + 1, f"{res}")
res, dt = run(sim, lambda c: ps2.cmd_mouse(c, "click"), ["--at", "500", "200"])
check("K click --at elsewhere refused", res.get("exc") == "GuardError" and len(sim.clicks) == n + 1,
      res.get("error", "")[:90])
sim.x, sim.y = 520.0, 410.0  # the user moves the mouse
res, dt = run(sim, lambda c: ps2.cmd_mouse(c, "click"), [])
check("K moved cursor -> click refused", res.get("exc") == "GuardError" and "moved" in res.get("error", "")
      and len(sim.clicks) == n + 1, res.get("error", "")[:90])
pc.need_look(dev_sim, "test refusal")  # main() sets it after a refused command
res, dt = run(sim, lambda c: ps2.cmd_mouse(c, "click"), [])
check("K look-first: refused until screen shot", res.get("exc") == "GuardError" and "screen shot" in res.get("error", ""),
      res.get("error", "")[:90])
res, dt = run(sim, ps2.cmd_screen, ["shot", "--crop", "10,10,100,50", "--scale", "2"])
crop = res.get("crop", {})
check("K screen shot clears it, crop saved", pc.pending_look(dev_sim) is None and crop
      and Image.open(crop["picture"]).size == (200, 100), f"{crop}")
res, dt = run(sim, ps2.cmd_find, [])
cur, real = res.get("cursor"), sim.pic()
check("K find", res.get("ok") and cur and abs(cur[0] - real[0]) <= 1 and abs(cur[1] - real[1]) <= 1,
      f"{res} real {real}")
res, dt = run(sim, lambda c: ps2.cmd_goto(c, click="left"), ["450", "300"])
check("K at after find: from last position", str(res.get("moved")).startswith("from last position")
      and abs(sim.clicks[-1][0] - 450) <= 1, f"{res.get('moved')}")
sim3 = Sim()
sim3.render = lambda: sim3.canvas.convert("RGB")  # the cursor never shows (another monitor)
screen.save_shot(dev_sim, sim3.render())
pc.forget_cursor(dev_sim)
res, dt = run(sim3, ps2.cmd_goto, ["200", "200"])
check("K goto that changes nothing -> ok false", res.get("ok") is False and res.get("rc") == 1, f"{res}")
res, dt = run(sim3, ps2.cmd_find, [])
check("K find without a cursor -> ok false", res.get("ok") is False and res.get("cursor") is None, f"{res}")
print("\nFAILED: " + ", ".join(fails) if fails else "\nall passed")
sys.exit(1 if fails else 0)

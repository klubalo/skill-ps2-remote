# SPDX-License-Identifier: GPL-3.0-or-later
"""The picture of the target, for checks before and after input.

Sources (`picture_source` in devices.ini, or `ps2.py --picture SPEC`):
  video[:CARD]   a capture card or any other video device (webcam at a monitor ...), through
                 the hdmi-capture skill's live picture (`hdmi_capture.py live`, 3 frames/s; started
                 by `screen start` unless it already runs). CARD = VID:PID or a name; default = that
                 skill's default card; picture_size = its --size. Found in $HDMI_CAPTURE_SCRIPTS or
                 ~/.claude/skills/hdmi-capture/scripts.
  screen         screenshot of this PC's desktop, all monitors, physical pixels
                 (0,0 = top-left corner of the leftmost / topmost monitor)
  window:TEXT    the client area of a window on this PC - TEXT = program.exe or part of its
                 title (Quick Assist, a remote-desktop or VNC viewer). Read with PrintWindow,
                 so it may be covered by other windows; programs that cannot render that way
                 give black, and then the window must be visible.
  file:PATH      an image file another program keeps updating
  cmd:COMMAND    a command that writes the image to stdout, or to {out} if it contains it
  url:URL        an image fetched over HTTP (IP-KVM, IP camera snapshot)
Default: `screen` for target = this-pc, `video` otherwise.

`picture_crop` (x,y,w,h) cuts the target's picture out of the source's frame; all
coordinates (goto, at, ignore, calibration) are pixels of that cut picture.
Comparing pictures needs Pillow (pip install pillow).
"""
import importlib.util
import io
import json
import math
import os
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from ps2common import SkillError, dpi_aware, state_dir

HDMI_SCRIPTS = Path(os.environ.get("HDMI_CAPTURE_SCRIPTS") or
                    Path.home() / ".claude" / "skills" / "hdmi-capture" / "scripts")


def _pil():
    try:
        from PIL import Image, ImageChops  # noqa: F401
    except ImportError as e:
        raise SkillError("picture checks need Pillow: pip install pillow") from e
    from PIL import Image, ImageChops
    return Image, ImageChops


def _open(data_or_path):
    Image, _ = _pil()
    src = io.BytesIO(data_or_path) if isinstance(data_or_path, (bytes, bytearray)) else data_or_path
    im = Image.open(src)
    im.load()
    return im.convert("RGB")


def picture(dev, override=None):
    spec = (override or dev.picture_source or ("screen" if dev.target == "this-pc" else "video")).strip()
    kind, _, arg = spec.partition(":")
    cls = {"video": Video, "screen": Screen, "window": Window, "file": File, "cmd": Cmd, "url": Url}.get(kind.lower())
    if cls is None:
        raise SkillError(f"unknown picture source {spec!r}: video[:CARD], screen, window:TEXT, file:PATH, "
                         "cmd:COMMAND, url:URL")
    if cls.needs_arg and not arg.strip():
        raise SkillError(f"picture source {kind}: needs a value ({spec!r})")
    return cls(dev, arg.strip(), spec)


class Source:
    """Takes a picture when asked (`fresh`); `check` says why it cannot."""
    needs_arg = True
    live = False  # True: a background process delivers frames (start/stop)
    settle_s = 0.5  # an unchanged picture for this long counts as settled (wait_stable)
    lag_s = 0.0     # how late a frame shows the screen

    def __init__(self, dev, arg, spec):
        self.dev, self.arg, self.spec = dev, arg, spec
        self.crop = tuple(int(v) for v in dev.picture_crop.split(",")) if dev.picture_crop else None

    def check(self):
        return None

    def available(self):
        return self.check() is None

    def status(self):
        why = self.check()
        return {"source": self.spec, "ready": why is None, **({"problem": why} if why else {})}

    def start(self):
        im = self.fresh()
        return dict(self.status(), size=im.size)

    def stop(self):
        return {"source": self.spec, "note": "nothing runs for this source"}

    def grab(self):
        raise NotImplementedError

    def fresh(self, after=None):
        im = self.grab()
        if self.crop:
            x, y, w, h = self.crop
            im = im.crop((x, y, x + w, y + h))
        return im


def _wait_file(path, after, timeout, what):
    """A copy of `path` written after `after`, as an RGB image (the writer may be busy)."""
    end = time.time() + timeout
    tmp = state_dir() / "frame.png"
    while time.time() < end:
        try:
            if path.stat().st_mtime > after:
                shutil.copyfile(path, tmp)
                return _open(tmp)
        except OSError:
            pass  # being written: try again
        time.sleep(0.1)
    raise SkillError(f"no fresh picture from {what} within {timeout:.0f} s")


# ---- capture card / video device: the hdmi-capture skill's live picture ------------------

class Video(Source):
    """Frames of `hdmi_capture.py live` (one process holds the card and publishes 3 frames/s;
    its grab / wait-change / wait-stable read the same frames). A live picture that is already
    running is used as it is; `screen stop` ends it only if `screen start` started it."""
    needs_arg = False
    live = True
    settle_s = 1.2  # frames lag the screen by ~0.5-0.7 s (capture card + live)
    lag_s = 0.8
    _mod = None

    @classmethod
    def _hdmi(cls):
        if cls._mod is None:
            path = HDMI_SCRIPTS / "hdmi_capture.py"
            if not path.is_file():
                raise SkillError(f"picture source video needs the hdmi-capture skill ({path}; or set "
                                 "$HDMI_CAPTURE_SCRIPTS) - or use another source (screen, window:, ...)")
            spec = importlib.util.spec_from_file_location("hdmi_capture", path)
            cls._mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(cls._mod)
        return cls._mod

    @staticmethod
    def _mine_path():
        return state_dir() / "video-live.json"   # pid of the live picture `screen start` started

    def _live(self):
        hc = self._hdmi()
        return hc.live_status(hc.live_dir())

    LIVE_S = 4 * 3600  # how long `screen start` keeps the live picture running

    def _ran_out(self, st):
        """The live picture ps2-remote started ended because its time was up (not an error)."""
        return (not st.get("running") and not st.get("error") and st.get("until")
                and time.time() >= st["until"] - 5 and self._mine() == st.get("pid"))

    def check(self):
        st = self._live()
        if self._ran_out(st):
            print("note: the live picture ps2-remote started had run its time out: started again", file=sys.stderr)
            self.start()
            st = self._live()
        if not st.get("running"):
            return "no live picture: `ps2.py screen start` (runs `hdmi_capture.py live start`)"
        age = time.time() - st.get("t", 0)
        if not st.get("seq") or age > 5:
            return f"the live picture publishes no frames (last {age:.0f} s ago; `hdmi_capture.py live status`)"
        size = st.get("size") or [0, 0]
        if self.crop and (self.crop[0] + self.crop[2] > size[0] or self.crop[1] + self.crop[3] > size[1]):
            return (f"live frames are {size[0]}x{size[1]}, picture_crop {self.dev.picture_crop} does not fit "
                    "(live started with another --size? `screen stop`, `screen start`)")
        return None

    def status(self):
        st = self._live()
        keys = ("running", "pid", "seq", "size", "mode", "fps", "device") if st.get("running") else ("running",)
        keep = {k: st.get(k) for k in keys if k in st}
        mine = self._mine()
        keep["started_by_ps2_remote"] = bool(mine and mine == st.get("pid"))
        return dict(super().status(), **keep)

    def _mine(self):
        try:
            return json.loads(self._mine_path().read_text(encoding="utf-8")).get("pid")
        except (OSError, ValueError):
            return None

    def start(self):
        if self._live().get("running"):
            return dict(self.status(), note="live picture already running: used as it is")
        cmd = [sys.executable, "-I", str(HDMI_SCRIPTS / "hdmi_capture.py"), "live", "start",
               "--duration", str(self.LIVE_S)]
        if self.arg:
            cmd += ["--device", self.arg]
        if self.dev.picture_size:
            cmd += ["--size", self.dev.picture_size]
        if self.dev.picture_fps:
            cmd += ["--fps", self.dev.picture_fps]
        r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=90)
        if r.returncode:
            raise SkillError("hdmi_capture.py live start failed: " + (r.stderr or r.stdout).strip()[-500:])
        self._mine_path().write_text(json.dumps({"pid": self._live().get("pid"), "started": time.time()}),
                                     encoding="utf-8")
        return self.status()

    def stop(self):
        st, mine = self._live(), self._mine()
        try:
            self._mine_path().unlink()
        except FileNotFoundError:
            pass
        if not st.get("running"):
            return {"source": self.spec, "running": False}
        if mine != st.get("pid"):
            return {"source": self.spec, "running": True,
                    "note": "this live picture was not started by ps2-remote: left running (`hdmi_capture.py live stop`)"}
        r = subprocess.run([sys.executable, "-I", str(HDMI_SCRIPTS / "hdmi_capture.py"), "live", "stop"],
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
        return {"source": self.spec, "running": False, "stopped": (r.stdout or r.stderr).strip()}

    def fresh(self, after=None, timeout=8.0):
        why = self.check()
        if why:
            raise SkillError(f"no picture: {why}")
        hc = self._hdmi()
        after = time.time() if after is None else after
        for attempt in range(3):  # the capture keeps only its last 8 frames: a slow reader may miss one
            try:
                st, path = hc.live_frame(hc.live_dir(), after, timeout)
                im = _open(path)  # frames/<seq>.png is final once published
                break
            except OSError as e:
                if attempt == 2:
                    raise SkillError(f"no picture from the live capture: {e}")
            except hc.CaptureError as e:
                raise SkillError(f"no picture from the live capture: {e}")
        # A source mode change restarts the live capture: for ~5 s its frames show the card's own
        # no-picture output, and the frame size may differ afterwards. Neither is the target's screen.
        if st.get("screen") or st.get("kind") == "bars":
            raise SkillError(f"no picture: the card shows {st.get('screen') or 'colour bars'} "
                             "(source mode change or no signal?) - wait a few seconds and try again")
        if self.crop and (self.crop[0] + self.crop[2] > im.size[0] or self.crop[1] + self.crop[3] > im.size[1]):
            raise SkillError(f"the live frame is {im.size[0]}x{im.size[1]} now, picture_crop "
                             f"{self.dev.picture_crop} does not fit: did the source change its mode?")
        if self.crop:
            x, y, w, h = self.crop
            im = im.crop((x, y, x + w, y + h))
        return im


# ---- this PC: whole desktop or one window ------------------------------------------------

def _grab_desktop():
    from PIL import ImageGrab
    dpi_aware()
    im = ImageGrab.grab(all_screens=True, include_layered_windows=True)
    return im.convert("RGB")


def _virtual_origin():
    import ctypes
    u = ctypes.windll.user32
    return u.GetSystemMetrics(76), u.GetSystemMetrics(77)  # SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN


class Screen(Source):
    needs_arg = False

    def check(self):
        return None if sys.platform == "win32" else "screen works on Windows only here"

    def grab(self):
        _pil()
        return _grab_desktop()


class Window(Source):
    method = None

    def find(self):
        import ctypes
        import ctypes.wintypes as wt
        import focus  # exe_of; sets DPI awareness
        user32 = ctypes.WinDLL("user32")
        want = self.arg.lower()
        by_exe = want.endswith(".exe")
        found = []

        @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
        def cb(hwnd, _):
            if user32.IsWindowVisible(hwnd):
                buf = ctypes.create_unicode_buffer(512)
                user32.GetWindowTextW(hwnd, buf, 512)
                title = buf.value
                if title and ((by_exe and focus.exe_of(hwnd) == want) or (not by_exe and want in title.lower())):
                    rc = wt.RECT()
                    user32.GetClientRect(hwnd, ctypes.byref(rc))
                    pt = wt.POINT(0, 0)
                    user32.ClientToScreen(hwnd, ctypes.byref(pt))
                    found.append({"hwnd": hwnd, "title": title, "iconic": bool(user32.IsIconic(hwnd)),
                                  "rect": (pt.x, pt.y, pt.x + rc.right, pt.y + rc.bottom)})
            return True

        user32.EnumWindows(cb, 0)
        shown = [w for w in found if not w["iconic"] and w["rect"][2] - w["rect"][0] > 50]
        if not shown:
            return None, ("minimised" if found else f"no visible window matches {self.arg!r}")
        return max(shown, key=lambda w: (w["rect"][2] - w["rect"][0]) * (w["rect"][3] - w["rect"][1])), None

    def check(self):
        if sys.platform != "win32":
            return "window works on Windows only"
        w, why = self.find()
        return None if w else why

    def status(self):
        st = super().status()
        w, _ = self.find() if sys.platform == "win32" else (None, None)
        if w:
            st.update(window=w["title"], rect=w["rect"], method=self.method)
        return st

    def grab(self):
        _pil()
        w, why = self.find()
        if not w:
            raise SkillError(f"picture source {self.spec}: {why}")
        im = _print_window(w["hwnd"], w["rect"])
        if im is not None and im.convert("L").getextrema()[1] > 8:
            self.method = "PrintWindow"
            return im
        if not _uncovered(w["hwnd"], w["rect"]):
            raise SkillError(f"{w['title']!r} does not render off-screen (PrintWindow gives black) and other "
                             "windows cover it: bring it to the front, or use picture source screen")
        self.method = "screen copy"
        l, t, r, b = w["rect"]
        vx, vy = _virtual_origin()
        return _grab_desktop().crop((l - vx, t - vy, r - vx, b - vy))


def _print_window(hwnd, rect):
    import ctypes
    import ctypes.wintypes as wt
    from PIL import Image
    user32, gdi32 = ctypes.WinDLL("user32"), ctypes.WinDLL("gdi32")
    H = ctypes.c_void_p
    user32.GetDC.argtypes, user32.GetDC.restype = [wt.HWND], H
    user32.ReleaseDC.argtypes = [wt.HWND, H]
    user32.PrintWindow.argtypes, user32.PrintWindow.restype = [wt.HWND, H, wt.UINT], wt.BOOL
    gdi32.CreateCompatibleDC.argtypes, gdi32.CreateCompatibleDC.restype = [H], H
    gdi32.CreateCompatibleBitmap.argtypes, gdi32.CreateCompatibleBitmap.restype = [H, ctypes.c_int, ctypes.c_int], H
    gdi32.SelectObject.argtypes, gdi32.SelectObject.restype = [H, H], H
    gdi32.DeleteObject.argtypes = [H]
    gdi32.DeleteDC.argtypes = [H]
    gdi32.GetDIBits.argtypes = [H, H, wt.UINT, wt.UINT, ctypes.c_void_p, ctypes.c_void_p, wt.UINT]

    class BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [("biSize", wt.DWORD), ("biWidth", wt.LONG), ("biHeight", wt.LONG), ("biPlanes", wt.WORD),
                    ("biBitCount", wt.WORD), ("biCompression", wt.DWORD), ("biSizeImage", wt.DWORD),
                    ("biXPelsPerMeter", wt.LONG), ("biYPelsPerMeter", wt.LONG), ("biClrUsed", wt.DWORD),
                    ("biClrImportant", wt.DWORD)]

    w, h = rect[2] - rect[0], rect[3] - rect[1]
    wdc = user32.GetDC(hwnd)
    mem = gdi32.CreateCompatibleDC(wdc)
    bmp = gdi32.CreateCompatibleBitmap(wdc, w, h)
    old = gdi32.SelectObject(mem, bmp)
    try:
        if not user32.PrintWindow(hwnd, mem, 3):  # PW_CLIENTONLY | PW_RENDERFULLCONTENT
            return None
        bi = BITMAPINFOHEADER(40, w, -h, 1, 32, 0, 0, 0, 0, 0, 0)  # top-down 32-bit
        buf = ctypes.create_string_buffer(w * h * 4)
        if gdi32.GetDIBits(mem, bmp, 0, h, buf, ctypes.byref(bi), 0) != h:
            return None
        return Image.frombuffer("RGB", (w, h), buf.raw, "raw", "BGRX", 0, 1)
    finally:
        gdi32.SelectObject(mem, old)
        gdi32.DeleteObject(bmp)
        gdi32.DeleteDC(mem)
        user32.ReleaseDC(hwnd, wdc)


def _uncovered(hwnd, rect, n=5):
    import focus
    l, t, r, b = rect
    for i in range(n):
        for j in range(n):
            x, y = l + (r - l) * (2 * i + 1) // (2 * n), t + (b - t) * (2 * j + 1) // (2 * n)
            if focus.root_at(x, y) != hwnd:
                return False
    return True


# ---- other programs' pictures ------------------------------------------------------------

class File(Source):
    def check(self):
        p = Path(self.arg)
        if not p.is_file():
            return f"{p} does not exist"
        age = time.time() - p.stat().st_mtime
        return None if age < 10 else f"{p} was last written {age:.0f} s ago (is its writer running?)"

    def fresh(self, after=None, timeout=8.0):
        im = _wait_file(Path(self.arg), time.time() if after is None else after, timeout, self.arg)
        if self.crop:
            x, y, w, h = self.crop
            im = im.crop((x, y, x + w, y + h))
        return im


class Cmd(Source):
    def grab(self):
        out = state_dir() / "cmd-frame.png"
        out.unlink(missing_ok=True)
        r = subprocess.run(self.arg.replace("{out}", str(out)), shell=True, capture_output=True, timeout=30)
        if r.returncode:
            raise SkillError(f"picture command failed ({r.returncode}): "
                             f"{r.stderr.decode(errors='replace').strip()[-300:]}")
        try:
            return _open(out if "{out}" in self.arg else r.stdout)
        except OSError as e:
            raise SkillError(f"picture command gave no image: {e}")


class Url(Source):
    def grab(self):
        try:
            with urllib.request.urlopen(self.arg, timeout=10) as r:
                return _open(r.read())
        except OSError as e:
            raise SkillError(f"picture URL failed: {e}")


# ---- the last picture Claude looked at, and comparing pictures ---------------------------

def shot_path(dev):
    return state_dir() / f"shot-{dev.name}.png"


def save_shot(dev, im):
    im.save(shot_path(dev))
    return str(shot_path(dev))


def last_shot(dev):
    try:
        return _open(shot_path(dev))
    except OSError:
        return None


def parse_rects(text):
    out = []
    for part in (text or "").replace(";", " ").split():
        v = [int(x) for x in part.split(",")]
        if len(v) == 4:
            out.append(tuple(v))
    return out


def boxes(a, b, ignore=(), cell=40, thr=40, min_px=12):
    """Changed regions between two pictures, as (x0, y0, x1, y1), merged when
    they touch; `ignore` = (x, y, w, h) regions left out (clock, local title bar)."""
    _, ImageChops = _pil()
    if a.size != b.size:
        return [(0, 0) + a.size]
    d = ImageChops.difference(a.convert("L"), b.convert("L")).point(lambda v: 255 if v > thr else 0)
    for x, y, w, h in ignore:
        d.paste(0, (x, y, x + w, y + h))
    W, H = d.size
    raw = []
    for y in range(0, H, cell):
        for x in range(0, W, cell):
            c = d.crop((x, y, min(x + cell, W), min(y + cell, H)))
            if c.histogram()[255] > min_px:
                bb = c.getbbox()
                raw.append([x + bb[0], y + bb[1], x + bb[2], y + bb[3]])
    merged = _merge(raw)
    # A cell with few changed pixels was left out above (noise), but next to a change it is the
    # thin rest of it - an arrow's tip, a cross's arm: without it a cursor's box jumps by up to
    # ~10 px with where the cell borders cut it. So take every changed pixel around each box.
    for _ in range(2):
        for m in merged:
            x0, y0 = max(0, m[0] - 12), max(0, m[1] - 12)
            bb = d.crop((x0, y0, min(W, m[2] + 12), min(H, m[3] + 12))).getbbox()
            if bb:
                m[:] = [min(m[0], x0 + bb[0]), min(m[1], y0 + bb[1]), max(m[2], x0 + bb[2]), max(m[3], y0 + bb[3])]
        merged = _merge(merged)
    return [tuple(m) for m in merged]


def _merge(rects):
    """Rectangles merged where they touch (4 px apart or less)."""
    merged = []
    for r in rects:
        for m in merged:
            if r[0] <= m[2] + 4 and m[0] <= r[2] + 4 and r[1] <= m[3] + 4 and m[1] <= r[3] + 4:
                m[:] = [min(m[0], r[0]), min(m[1], r[1]), max(m[2], r[2]), max(m[3], r[3])]
                break
        else:
            merged.append(list(r))
    return merged


def cursor_like(bx, max_w=48, max_h=48):
    return [b for b in bx if b[2] - b[0] <= max_w and b[3] - b[1] <= max_h]


def cursor_pixels(before, cur, box, thr=40, pad=2):
    """The cursor as the picture shows it in `box`: {(x, y): luma} of the pixels of `cur` that
    differ from `before` (a picture without it there). Where the cursor has the colour of what
    lies under it, it does not show: a black outline on black, a white fill on white."""
    _pil()
    W, H = cur.size
    x0, y0, x1, y1 = max(0, box[0] - pad), max(0, box[1] - pad), min(W, box[2] + pad), min(H, box[3] + pad)
    if x1 <= x0 or y1 <= y0:
        return {}
    a = before.crop((x0, y0, x1, y1)).convert("L").getdata()
    b = cur.crop((x0, y0, x1, y1)).convert("L").getdata()
    w = x1 - x0
    return {(x0 + i % w, y0 + i // w): v for i, (u, v) in enumerate(zip(a, b)) if abs(u - v) > thr}


LUMA_TOL = 40  # how far a template pixel's luma may be from the picture's


def match_cursor(tpl, cur, seen, min_fit=0.85, min_cover=0.3, cand=12, near=None):
    """Where a learnt cursor `tpl` ({(dx, dy): luma} around its origin) lies in frame `cur`, given
    the cursor pixels `seen` there (cursor_pixels()): (ox, oy, fit, shown, cover) of the best
    origin, or None. Every template pixel must have its luma in `cur` (fit: the share that has) -
    also where it does not stand out from the background, so one template serves on any
    background; shown: how many of them are among `seen` (on a background of its own colour a
    template proves nothing); cover: shown / all of `seen` - a small template that fits a part of
    a bigger cursor (a corner piece on an arrow's edge) explains little of it and is not taken.
    Candidate origins come from votes of a seen and a template pixel of a like luma.
    near: where the origin is expected - of the candidates that fit about equally well (a
    tooltip or an icon next to the cursor can fit too), the nearest one."""
    if not tpl or not seen:
        return None
    bins = {}
    for q, lum in tpl.items():
        bins.setdefault(lum // 32, []).append(q)
    votes = {}
    for (px, py), lum in seen.items():
        k = lum // 32
        for kk in (k - 1, k, k + 1):
            for qx, qy in bins.get(kk, ()):
                o = (px - qx, py - qy)
                votes[o] = votes.get(o, 0) + 1
    if not votes:
        return None
    W, H = cur.size
    xs = [q[0] for q in tpl]
    ys = [q[1] for q in tpl]
    best = None
    for o in sorted(votes, key=votes.get, reverse=True)[:cand]:
        x0, y0 = max(0, o[0] + min(xs)), max(0, o[1] + min(ys))
        x1, y1 = min(W, o[0] + max(xs) + 1), min(H, o[1] + max(ys) + 1)
        if x1 <= x0 or y1 <= y0:
            continue
        pix = cur.crop((x0, y0, x1, y1)).convert("L").load()
        on = agree = shown = 0
        for (qx, qy), lum in tpl.items():
            x, y = o[0] + qx, o[1] + qy
            if not (x0 <= x < x1 and y0 <= y < y1):
                continue  # off the screen (a cursor in a corner)
            on += 1
            if abs(pix[x - x0, y - y0] - lum) <= LUMA_TOL:
                agree += 1
                if (x, y) in seen:
                    shown += 1
        if not on:
            continue
        fit = agree / on
        cover = shown / len(seen)
        if fit >= min_fit and shown >= max(6, 0.2 * on) and cover >= min_cover:
            dist = math.hypot(o[0] - near[0], o[1] - near[1]) if near else 0.0
            key = (round(fit / 0.05), -dist, shown)  # fit in steps of 0.05 first, then nearness
            if best is None or key > best[0]:
                best = (key, (o[0], o[1], round(fit, 3), shown, round(cover, 3)))
    return best[1] if best else None


def wait_stable(src, ref, ignore, limit_s=3.0, need=1, quiet_s=None, min_s=None):
    """After an action: wait until the picture changed (>= `need` regions against
    `ref`) and two frames agree; if nothing changes, stop once the picture stayed
    as it was for `quiet_s` (default: the source's settle_s); at most `limit_s`.
    Never before min_s (default: the source's lag_s): a frame of a lagging source
    can show a hover effect of a moment before the input and nothing of the input
    yet. Returns the last frame. A program slower than that may still change the
    picture later - the next guard then refuses and asks for a new look."""
    quiet_s = src.settle_s if quiet_s is None else quiet_s
    min_s = getattr(src, "lag_s", 0.0) if min_s is None else min_s
    start = time.time()
    last = src.fresh()
    while time.time() - start < limit_s:
        if not src.live:
            time.sleep(0.15)  # a live source waits for its next frame itself
        cur = src.fresh()
        if not boxes(last, cur, ignore) and time.time() - start >= min_s:
            if len(boxes(ref, cur, ignore)) >= need or time.time() - start >= quiet_s:
                return cur
        last = cur
    return last

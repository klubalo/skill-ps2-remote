# SPDX-License-Identifier: GPL-3.0-or-later
"""Bring a program's window to the front on THIS PC by clicking its title bar
with the emulated mouse - only after checking that the point really is that
window's caption (asked from the window itself with WM_NCHITTEST) and that no
other window covers it. A click on the caption only activates the window; a
click into the client area would also act there (a dot in a paint program,
the caret moved in an editor). Windows whose title bar is drawn by the
program itself may answer "client" everywhere: then nothing is clicked and
the caller should click a known-safe point with `at X Y --expect EXE`.
"""
import ctypes
import ctypes.wintypes as wt
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from bench_cursor import cursor, move_to  # noqa: E402
from ps2common import SkillError, connect, dpi_aware  # noqa: E402

dpi_aware()  # cursor, window and HDMI picture coordinates in the same physical pixels

user32 = ctypes.WinDLL("user32")
kernel32 = ctypes.WinDLL("kernel32")
dwmapi = ctypes.WinDLL("dwmapi")
user32.WindowFromPoint.argtypes = [wt.POINT]
user32.WindowFromPoint.restype = wt.HWND
user32.GetAncestor.argtypes = [wt.HWND, wt.UINT]
user32.GetAncestor.restype = wt.HWND
user32.GetForegroundWindow.restype = wt.HWND
user32.SendMessageTimeoutW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM, wt.UINT, wt.UINT,
                                       ctypes.POINTER(ctypes.c_size_t)]
user32.SendMessageTimeoutW.restype = ctypes.c_size_t

WM_NCHITTEST = 0x0084
HTCAPTION = 2
SMTO_ABORTIFHUNG = 0x0002
DWMWA_EXTENDED_FRAME_BOUNDS = 9


def exe_of(hwnd):
    pid = wt.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    h = kernel32.OpenProcess(0x1000, False, pid.value)
    if not h:
        return ""
    buf = ctypes.create_unicode_buffer(512)
    n = wt.DWORD(512)
    ok = kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n))
    kernel32.CloseHandle(h)
    return buf.value.rsplit("\\", 1)[-1].lower() if ok else ""


def visible_rect(hwnd):
    """Window rectangle without the invisible resize borders (physical pixels)."""
    r = wt.RECT()
    if dwmapi.DwmGetWindowAttribute(wt.HWND(hwnd), DWMWA_EXTENDED_FRAME_BOUNDS,
                                    ctypes.byref(r), ctypes.sizeof(r)) != 0:
        user32.GetWindowRect(wt.HWND(hwnd), ctypes.byref(r))
    return r.left, r.top, r.right, r.bottom


def windows_of(exe):
    found = []

    @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def cb(hwnd, _):
        if user32.IsWindowVisible(hwnd) and not user32.IsIconic(hwnd) and exe_of(hwnd) == exe:
            left, top, right, bottom = visible_rect(hwnd)
            title = ctypes.create_unicode_buffer(256)
            user32.GetWindowTextW(hwnd, title, 256)
            if right - left > 200 and bottom - top > 150 and title.value:
                found.append((hwnd, (left, top, right, bottom), title.value))
        return True

    user32.EnumWindows(cb, 0)
    return found


def cursor_pos():
    return cursor()


def root_at(x, y):
    """Top-level window at screen point x,y (physical pixels)."""
    hwnd = user32.WindowFromPoint(wt.POINT(x, y))
    return user32.GetAncestor(hwnd, 2) if hwnd else None  # GA_ROOT


def owner_at(x, y):
    root = root_at(x, y)
    return exe_of(root) if root else ""


def hit_test(hwnd, x, y):
    """What the window says is at physical screen point x,y (HT* code), None if it does not answer.
    The point is converted to the window's own coordinates first: a DPI-unaware window works in
    scaled (logical) pixels."""
    pt = wt.POINT(x, y)
    try:
        user32.PhysicalToLogicalPointForPerMonitorDPI(wt.HWND(hwnd), ctypes.byref(pt))
    except AttributeError:
        pass
    lparam = ((pt.y & 0xFFFF) << 16) | (pt.x & 0xFFFF)
    res = ctypes.c_size_t()
    if not user32.SendMessageTimeoutW(hwnd, WM_NCHITTEST, 0, lparam, SMTO_ABORTIFHUNG, 300,
                                      ctypes.byref(res)):
        return None
    return ctypes.c_int32(res.value & 0xFFFFFFFF).value  # LRESULT can be negative (HTERROR)


def caption_point(hwnd, rect):
    """A point of the window's title bar that is the caption itself (not a button, menu or tab)
    and not covered by another window, or None."""
    left, top, right, bottom = rect
    try:
        scale = (user32.GetDpiForWindow(wt.HWND(hwnd)) or 96) / 96
    except AttributeError:
        scale = 1.0
    w = right - left

    def caption(x, y):
        return root_at(x, y) == hwnd and hit_test(hwnd, x, y) == HTCAPTION

    # the cursor gets there within ~3 px: the points around must be caption too (the resize
    # border reaches ~8 px into the top of the title bar, buttons and tabs sit next to it)
    for dy in (16, 12, 20, 10, 24, 28):
        y = top + round(dy * scale)
        for fx in (0.3, 0.7, 0.2, 0.8, 0.4, 0.6, 0.5, 0.12):
            x = left + round(w * fx)
            if all(caption(x + ex, y + ey) for ex, ey in ((0, 0), (-4, -4), (4, -4), (-4, 4), (4, 4))):
                return x, y
    return None


def focus(dev, exe, dry_run=False):
    if not dev.this_pc:
        raise SkillError(f"{dev.name} is not this PC: focus a remote window from a screenshot instead")
    exe = exe.lower() if exe.lower().endswith(".exe") else exe.lower() + ".exe"
    wins = windows_of(exe)
    if not wins:
        raise SkillError(f"no visible (not minimised) window of {exe}")
    hwnd, rect, title = wins[0]
    pt = caption_point(hwnd, rect)
    if pt is None:
        raise SkillError(f"no free title-bar point found on '{title}' ({exe}, window {rect}): it is covered, "
                         f"or the program draws its own title bar; not clicking into the window. Look at "
                         f"the screen and click a harmless point with: at X Y --click left --expect {exe}")
    x, y = pt
    if dry_run:
        return {"ok": True, "window": title, "rect": list(rect), "would_click": [x, y]}
    p = connect(dev, timeout=15)
    try:
        n, pos = move_to(p, x, y)
        if (abs(pos[0] - x) > 3 or abs(pos[1] - y) > 3 or root_at(*pos) != hwnd
                or hit_test(hwnd, *pos) != HTCAPTION):
            raise SkillError(f"cursor ended at {pos} ({owner_at(*pos) or 'nothing'}), not on the title bar "
                             f"of {exe}; not clicking")
        p.mouse_click("left")
    finally:
        p.close()
    deadline = time.time() + 1.0
    while time.time() < deadline and user32.GetAncestor(user32.GetForegroundWindow(), 2) != hwnd:
        time.sleep(0.05)
    fg = user32.GetAncestor(user32.GetForegroundWindow(), 2)
    out = {"ok": fg == hwnd, "window": title, "clicked": list(pos), "moves": n,
           "foreground": exe_of(fg) if fg else ""}
    if fg != hwnd:
        out["error"] = f"clicked the title bar of {exe}, but {out['foreground'] or 'nothing'} is in the foreground"
    return out

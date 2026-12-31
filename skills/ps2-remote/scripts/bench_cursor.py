# SPDX-License-Identifier: GPL-3.0-or-later
"""Mouse positioning with feedback (target = this PC): the cursor position is
read back from Windows after each move, so pointer acceleration and speed
do not matter. On a remote PC use screenshots instead (hdmi-capture).

usage: bench_cursor.py [-d DEVICE] [--serial] where
       bench_cursor.py [-d DEVICE] [--serial] step DX DY     one move, prints the pixels it gave
       bench_cursor.py [-d DEVICE] [--serial] to X Y         closed loop to screen pixel X,Y (+-2)
Coordinates are this PC's virtual-screen pixels (GetCursorPos).
"""
import ctypes
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ps2common import GUARD_EXIT, GuardError, SkillError, connect, dpi_aware, get_device, take_lock  # noqa: E402

dpi_aware()  # physical pixels, as in the HDMI picture of this PC


class POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


def cursor():
    p = POINT()
    ctypes.windll.user32.GetCursorPos(ctypes.byref(p))
    return p.x, p.y


def move_to(ps2, tx, ty, tol=2, max_iter=12):
    gain = 1.0  # pixels per count, learnt from each move (acceleration changes it)
    for i in range(max_iter):
        x, y = cursor()
        ex, ey = tx - x, ty - y
        if abs(ex) <= tol and abs(ey) <= tol:
            return i, (x, y)
        dx, dy = int(ex / gain), int(ey / gain)
        dx = dx or (1 if ex > 0 else -1 if ex < 0 else 0)
        dy = dy or (1 if ey > 0 else -1 if ey < 0 else 0)
        ps2.mouse_move(dx, dy)
        time.sleep(0.05)
        nx, ny = cursor()
        moved, sent = abs(nx - x) + abs(ny - y), abs(dx) + abs(dy)
        if moved and sent:
            gain = max(0.3, min(4.0, moved / sent))
    return max_iter, cursor()


def main(argv):
    args = list(argv[1:])
    name = None
    if "-d" in args:
        i = args.index("-d")
        name = args[i + 1]
        del args[i:i + 2]
    serial = "--serial" in args
    args = [a for a in args if a != "--serial"]
    if not args or args[0] not in ("where", "step", "to"):
        print(__doc__)
        return 2
    if args[0] == "where":
        print({"cursor": cursor()})
        return 0
    try:
        dev = get_device(name)
        if not dev.this_pc:
            raise SkillError(f"{dev.name} is not this PC: the cursor here says nothing about it")
        dev.check_target()
        take_lock(dev)
        p = connect(dev, serial, timeout=15)
    except GuardError as e:
        print(f"error: {e}", file=sys.stderr)
        return GUARD_EXIT
    except SkillError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    try:
        if args[0] == "step":
            dx, dy = int(args[1]), int(args[2])
            a = cursor()
            p.mouse_move(dx, dy)
            time.sleep(0.05)
            b = cursor()
            print({"sent": (dx, dy), "from": a, "to": b, "pixels": (b[0] - a[0], b[1] - a[1])})
            return 0
        n, pos = move_to(p, int(args[1]), int(args[2]))
        ok = abs(pos[0] - int(args[1])) <= 2 and abs(pos[1] - int(args[2])) <= 2
        print({"ok": ok, "iterations": n, "cursor": pos})
        return 0 if ok else 1
    finally:
        p.close()


if __name__ == "__main__":
    sys.exit(main(sys.argv))

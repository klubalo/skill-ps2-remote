# SPDX-License-Identifier: GPL-3.0-or-later
"""Bench check (target = this PC): send relative mouse moves through the
emulator and count the reports Windows gets from the converter (Raw Input,
filtered to converter_vid), independent of other mice and of acceleration.
Moves right then left again, so the cursor ends where it started.

usage: bench_mouse.py [-d DEVICE] [--serial] [count] [dx]     (defaults 3, 20)
Expect `count*2` reports and net x 0. 0 reports while the API said ok: the
converter's USB is not plugged in, or the host has not enabled the mouse.
"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ps2common import GUARD_EXIT, LOCK_EXIT, GuardError, LockError, SkillError, connect, get_device, take_lock  # noqa: E402,E501
from rawinput import Listener  # noqa: E402


def main(argv):
    args = list(argv[1:])
    name = None
    if "-d" in args:
        i = args.index("-d")
        name = args[i + 1]
        del args[i:i + 2]
    serial = "--serial" in args
    args = [a for a in args if a != "--serial"]
    count = int(args[0]) if args else 3
    dx = int(args[1]) if len(args) > 1 else 20
    try:
        dev = get_device(name)
        if not dev.this_pc or not dev.converter_vid:
            raise SkillError(f"{dev.name}: needs target = this-pc and converter_vid in devices.ini")
        dev.check_target()  # the converter must really be here, or the moves land on another PC
        take_lock(dev)
        lis = Listener("mouse", dev.converter_vid)
        p = connect(dev, serial, timeout=15)
    except (GuardError, LockError) as e:
        print(f"error: {e}", file=sys.stderr)
        return GUARD_EXIT if isinstance(e, GuardError) else LOCK_EXIT
    except SkillError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    try:
        time.sleep(0.3)
        for _ in range(count):
            p.mouse_move(dx, 0)
            p.mouse_move(-dx, 0)
            time.sleep(0.1)
        time.sleep(0.5)
    finally:
        p.close()
    ev = lis.events
    print(f"sent {count} x (+{dx}, -{dx}); converter reports {len(ev)} (expected {2 * count}), "
          f"net x {sum(e[1] for e in ev)}, net y {sum(e[2] for e in ev)}")
    for dname, n in lis.per_device.items():
        print(f"  {n:4d} reports from {dname[:80]}")
    return 0 if len(ev) == 2 * count else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))

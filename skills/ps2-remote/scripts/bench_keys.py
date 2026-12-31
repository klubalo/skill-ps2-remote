# SPDX-License-Identifier: GPL-3.0-or-later
"""Bench check (target = this PC): type text through the emulator and compare
the key presses Windows gets from the converter (Raw Input, filtered to
converter_vid) with the ones sent, by scan code, so the layout does not
matter. Finds lost or doubled keys (e.g. a converter that drops events).

usage: bench_keys.py [-d DEVICE] [--serial] --expect EXE [--wait-focus S] [--layout NAME] [--idle S] TEXT
The text really is typed: EXE (e.g. pspad.exe) must have the focus, as
with `ps2.py type`. --idle waits S seconds before typing (idle tests).
"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import layout  # noqa: E402
from ps2common import GUARD_EXIT, LOCK_EXIT, GuardError, LockError, SkillError, connect, get_device, guard, take_lock  # noqa: E402,E501
from rawinput import Listener  # noqa: E402


def opt(args, name, default=None):
    if name in args:
        i = args.index(name)
        val = args[i + 1]
        del args[i:i + 2]
        return val
    return default


def main(argv):
    args = list(argv[1:])
    name, expect = opt(args, "-d"), opt(args, "--expect")
    lay, idle = opt(args, "--layout"), float(opt(args, "--idle", 0))
    wait_s = float(opt(args, "--wait-focus", 0))
    serial = "--serial" in args
    args = [a for a in args if a != "--serial"]
    if not args or not expect:
        print(__doc__)
        return 2
    text = " ".join(args)
    try:
        dev = get_device(name)
        if not dev.this_pc or not dev.converter_vid:
            raise SkillError(f"{dev.name}: needs target = this-pc and converter_vid in devices.ini")
        dev.check_target()  # the converter must really be here, or the moves land on another PC
        take_lock(dev)
        table = layout.load(lay or dev.layout)
        strokes = layout.strokes(text, table)
        lis = Listener("keyboard", dev.converter_vid)
        p = connect(dev, serial)
    except (GuardError, LockError) as e:
        print(f"error: {e}", file=sys.stderr)
        return GUARD_EXIT if isinstance(e, GuardError) else LOCK_EXIT
    except (SkillError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    try:
        time.sleep(idle)
        caps = bool(p.status().get("keyboard", {}).get("leds", {}).get("caps"))
        guard(dev, expect, wait_s=wait_s)
        t0 = time.perf_counter()
        for chunk in layout.batches(strokes, 0, caps):
            p.batch(chunk)
        t1 = time.perf_counter()
        time.sleep(1.5)
    except GuardError as e:
        print(f"error: {e}", file=sys.stderr)
        return GUARD_EXIT
    finally:
        p.close()
    sent = [layout.SCANCODE[k] for s in strokes for k in s.split("+")]
    if caps:
        sent = [0x3A] + sent + [0x3A]
    # A press = a key going down that was up. Skips auto-repeat and duplicate
    # downs, and the fake left Ctrl Windows adds to AltGr (VK_CONTROL with a
    # make code other than Ctrl's own 0x1D).
    seen, held = [], set()
    for _, vk, mc, up in lis.events:
        if vk == 0x11 and mc != 0x1D:
            continue
        if up:
            held.discard(mc)
        elif mc not in held:
            held.add(mc)
            seen.append(mc)
    print(f"typed {len(text)} chars as {len(strokes)} strokes in {1000 * (t1 - t0):.0f} ms; "
          f"key presses sent {len(sent)}, seen {len(seen)}")
    if seen == sent:
        print("OK: every key press arrived, in order")
        return 0
    i = next((k for k, (a, b) in enumerate(zip(sent, seen)) if a != b), min(len(sent), len(seen)))
    print(f"MISMATCH from press {i}: sent {[hex(x) for x in sent[i:i + 8]]}, seen {[hex(x) for x in seen[i:i + 8]]}")
    print("raw events (ms vk make up):", " ".join(f"{1000 * (t - t0):.0f}:{vk:02X}/{mc:X}{'^' if up else ''}"
                                                     for t, vk, mc, up in lis.events[:120]))
    for dname, n in lis.per_device.items():
        print(f"  {n:4d} raw events from {dname[:80]}")
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))

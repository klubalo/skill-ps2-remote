# SPDX-License-Identifier: GPL-3.0-or-later
"""Reset the ESP through its USB serial port (RTS pulse on EN, like esptool's
hard reset) and print its boot log: Wi-Fi settings source, join time, IP.
Needs the D1 mini's own USB cable and pyserial. The reset makes both PS/2
devices restart (the host sees a fresh BAT); the firmware keeps running.

usage: bench_bootlog.py PORT [seconds]        e.g. bench_bootlog.py COM3 8
"""
import sys
import time


def main(argv):
    if len(argv) < 2:
        print(__doc__)
        return 2
    import serial  # pyserial
    port, secs = argv[1], float(argv[2]) if len(argv) > 2 else 6
    s = serial.Serial()
    s.port, s.baudrate, s.timeout = port, 115200, 0.1
    s.dtr = False  # released before open: asserting DTR/RTS resets or boot-straps the ESP
    s.rts = False
    s.open()
    s.rts = True
    time.sleep(0.1)
    s.rts = False
    t0, buf = time.monotonic(), b""
    while time.monotonic() - t0 < secs:
        buf += s.read(4096)
    s.close()
    sys.stdout.write(buf.decode("utf-8", errors="replace"))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))

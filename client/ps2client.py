#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tiny client for the ESP8266 PS/2 emulator API (Wi-Fi or serial port).

Usable from the command line or as a library by humans and AI agents.
HTTP needs only the Python standard library; the serial port needs
pyserial (pip install pyserial). Give a host/URL for Wi-Fi, or a serial
port name (COM3, /dev/ttyUSB0, serial:<name>) for the USB cable; the
serial API needs no token and the same calls work over both.

Every action call returns only after the firmware delivered the data to
the host PC, so a screenshot taken right after it shows the result.

Library use:
    from ps2client import Ps2
    p = Ps2("192.0.2.60", token="...")      # or "http://ps2emu.local"
    p.type("Hello, world!")
    p.hotkey(["lctrl", "lalt", "delete"])
    p.mouse_home()                            # cursor to the top-left corner
    p.mouse_move(120, 40)                     # screen coords: dy > 0 = down
    p.mouse_click("left", count=2)
    print(p.status())

Command line (token from --token or the PS2_TOKEN environment variable):
    ps2client.py 192.0.2.60 type "echo hi"
    ps2client.py 192.0.2.60 move 100 20      # right 100, down 20
    ps2client.py 192.0.2.60 home
    ps2client.py 192.0.2.60 click left
    ps2client.py 192.0.2.60 hotkey lctrl+lalt+delete
    ps2client.py 192.0.2.60 status
    ps2client.py COM3 status                  # over the serial port
    ps2client.py COM3 probe 20000             # wiring check, see docs/wiring.md
    ps2client.py 192.0.2.60 ota fw/.pio/build/d1_mini/firmware.bin   # update over Wi-Fi
    ps2client.py COM3 wifi                    # Wi-Fi settings in use
    ps2client.py COM3 wifi-scan               # networks the ESP can see
    ps2client.py COM3 wifi-set ssid=home password=- dhcp=1           # '-' = prompt
    ps2client.py 192.0.2.105 wifi-set dhcp=0 ip=192.0.2.60 mask=255.255.255.0 gateway=192.0.2.1
    ps2client.py COM3 wifi-reset              # back to the config.h settings
                                              # wifi-set/-reset exit 1 if reverted or failed

Key names are the exact lowercase names of the firmware table
(GET /kb/keys): a..z, 0..9, lctrl, lshift, lsuper, ralt, f1..f12,
kp0..kp9, return, escape, backspace, space ...
"""
import base64
import getpass
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request


class Ps2Error(RuntimeError):
    pass


class Ps2NotSent(Ps2Error):
    """The request did not reach the firmware (no connection, refused, or the
    send failed): nothing was executed, it is safe to repeat."""


class Ps2Unknown(Ps2Error):
    """The request was sent, but the answer was lost (connection reset, time-
    out while waiting). The firmware finishes an accepted action - a /batch
    runs to its end - so it may have been executed: never repeat clicks or
    keys blindly; compare the `events` counters of /status instead."""


class _SerialLink:
    """One request per line ('POST /kb/type {...}'); the firmware answers
    with one line '@<status> <json>'. Other lines are its log output."""

    def __init__(self, port, baud=115200):
        try:
            import serial  # pyserial
        except ImportError as e:
            raise Ps2Error("serial transport needs pyserial: pip install pyserial") from e
        s = serial.Serial()
        s.port = port
        s.baudrate = baud
        s.timeout = 0.05
        # Keep DTR/RTS released: on boards with the auto-reset circuit,
        # asserting one of them resets the ESP or puts it into the bootloader.
        s.dtr = False
        s.rts = False
        try:
            s.open()
        except Exception as e:
            raise Ps2NotSent(f"cannot open {port}: {e}") from e
        self.s = s
        self.port = port
        self.log = []  # recent firmware log lines

    def close(self):
        self.s.close()

    def request(self, method, path, body, timeout):
        s = self.s
        # Terminate a partial line a previous client may have left, then
        # drop whatever the firmware said about it.
        s.write(b"\n")
        s.flush()
        time.sleep(0.03)
        s.reset_input_buffer()
        line = f"{method} {path}"
        if body is not None:
            line += " " + json.dumps(body, separators=(",", ":"))
        s.write(line.encode() + b"\n")
        s.flush()
        buf = b""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            buf += s.read(max(1, s.in_waiting))
            while b"\n" in buf:
                raw, buf = buf.split(b"\n", 1)
                txt = raw.decode(errors="replace").strip()
                # The answer may follow boot-ROM noise (74880 Bd) on the same line.
                m = _ANSWER.search(txt)
                if m:
                    return int(m.group(1)), m.group(2)
                if txt:
                    self.log = (self.log + [txt])[-20:]
        raise Ps2Unknown(f"{path}: sent, but no answer on {self.port} within {timeout:.0f} s "
                         f"(last log: {self.log[-3:]})")


_ANSWER = re.compile(r"@(\d{3}) ([\[{].*)$")


def _is_serial(target):
    return target.startswith("serial:") or re.fullmatch(r"(?i)com\d+|/dev/\S+", target)


class Ps2:
    def __init__(self, host, port=80, timeout=60.0, token=None):
        host = host.strip()
        # Long texts take ~5 ms per character on the wire; keep this generous.
        self.timeout = timeout
        self.token = token if token is not None else os.environ.get("PS2_TOKEN")
        self.link = None
        if _is_serial(host):
            self.link = _SerialLink(host[len("serial:"):] if host.startswith("serial:") else host)
            self.base = f"serial:{self.link.port}"
            return
        if "://" not in host:
            host = f"http://{host}"
        host = host.rstrip("/")
        if ":" not in host.split("://", 1)[1] and port != 80:
            host = f"{host}:{port}"
        self.base = host

    def close(self):
        if self.link:
            self.link.close()
            self.link = None

    def _req(self, method, path, body=None, timeout=None):
        timeout = timeout or self.timeout
        if self.link:
            code, txt = self.link.request(method, path, body, timeout)
            try:
                out = json.loads(txt) if txt.strip() else {}
            except ValueError as e:
                raise Ps2Error(f"{path}: bad answer {txt!r}") from e
            if code >= 400:
                msg = out.get("error", txt) if isinstance(out, dict) else txt
                raise Ps2Error(f"{path}: status {code} {msg}")
            return out
        data = None
        headers = {"Accept": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=data,
                                     headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                txt = r.read().decode()
        except urllib.error.HTTPError as e:
            txt = e.read().decode(errors="replace")
            try:
                msg = json.loads(txt).get("error", txt)
            except Exception:
                msg = txt
            raise Ps2Error(f"{path}: HTTP {e.code} {msg}") from e
        except urllib.error.URLError as e:
            # urllib wraps only errors of connecting and sending: an incomplete
            # request is never executed by the firmware.
            raise Ps2NotSent(f"{path}: not sent: {e.reason}") from e
        except Exception as e:  # reset / time-out while waiting for the answer
            raise Ps2Unknown(f"{path}: sent, but the answer was lost ({e!r}): "
                             "the action may have run") from e
        try:
            return json.loads(txt) if txt.strip() else {}
        except ValueError as e:
            raise Ps2Error(f"{path}: bad answer {txt[:200]!r}") from e

    # -- liveness / info ----------------------------------------------------
    def ping(self):
        return self._req("GET", "/ping")

    def status(self):
        return self._req("GET", "/status")

    def help(self):
        return self._req("GET", "/help")

    def keys(self):
        return self._req("GET", "/kb/keys")

    def kb_config(self, event_gap_ms):
        """Gap between keyboard events in ms (1..100; firmware 2.3.3+). RAM only:
        a restart brings the default back. Returns event_gap_ms and default_ms."""
        return self._req("POST", "/kb/config", {"event_gap_ms": int(event_gap_ms)})

    # -- keyboard -----------------------------------------------------------
    def kb_down(self, key):
        return self._req("POST", "/kb/down", {"key": key})

    def kb_up(self, key):
        return self._req("POST", "/kb/up", {"key": key})

    def kb_tap(self, key):
        return self._req("POST", "/kb/tap", {"key": key})

    def type(self, text, char_delay_ms=0):
        """US-ASCII only; the target must use the US keyboard layout."""
        # ~25 ms per character on the wire (key event gap), plus the delay
        timeout = max(self.timeout, 15 + len(text) * (0.03 + char_delay_ms / 1000))
        return self._req("POST", "/kb/type",
                         {"text": text, "char_delay_ms": int(char_delay_ms)}, timeout=timeout)

    def hotkey(self, keys, hold_ms=50):
        return self._req("POST", "/kb/hotkey",
                         {"keys": list(keys), "hold_ms": int(hold_ms)})

    def kb_raw(self, byte_list):
        return self._req("POST", "/kb/raw",
                         {"bytes": [int(b) for b in byte_list]})

    # -- mouse (relative counts, screen coordinates) -------------------------
    def mouse_move(self, dx=0, dy=0, wheel=0):
        """dx > 0 right, dy > 0 down, wheel > 0 scroll up."""
        return self._req("POST", "/mouse/move",
                         {"dx": int(dx), "dy": int(dy), "wheel": int(wheel)})

    def mouse_home(self, corner="top_left", distance=4000):
        """Push the cursor into a screen corner to get a known position."""
        return self._req("POST", "/mouse/home",
                         {"corner": corner, "distance": int(distance)})

    def mouse_button(self, button, down):
        return self._req("POST", "/mouse/button",
                         {"button": button, "down": bool(down)})

    def mouse_click(self, button="left", hold_ms=60, count=1):
        return self._req("POST", "/mouse/click",
                         {"button": button, "hold_ms": int(hold_ms),
                          "count": int(count)})

    # -- macros -------------------------------------------------------------
    def batch(self, steps):
        """Run an ordered list of action dicts; each step is delivered
        before the next one starts, e.g.::

            [{"act": "mouse_home"},
             {"act": "mouse_move", "dx": 200, "dy": 150},
             {"act": "mouse_click", "button": "left"},
             {"act": "delay", "ms": 300},
             {"act": "type", "text": "hello"}]
        """
        return self._req("POST", "/batch", {"steps": steps})

    # -- diagnostics ----------------------------------------------------------
    def probe(self, ms=10000):
        """Wiring check: releases both ports for `ms` and reports which line
        the host pulls low first (= CLK). Plug in or power up the host (or
        the USB converter) while it runs. Ports restart with BAT afterwards."""
        return self._req("POST", "/probe", {"ms": int(ms)},
                         timeout=int(ms) / 1000.0 + 10)

    # -- Wi-Fi settings --------------------------------------------------------
    def wifi_config(self):
        """Station settings in use (stored in flash, or config.h) and the state
        of the last change. The password is never returned."""
        return self._req("GET", "/wifi/config")

    def wifi_scan(self):
        """2.4 GHz networks the ESP can see: ssid, bssid, channel, rssi, enc."""
        return self._req("GET", "/wifi/scan", timeout=max(self.timeout, 20))

    def wifi_set(self, wait=True, **fields):
        """Change the station settings: ssid, password, dhcp (bool), ip, mask,
        gateway, dns ("0.0.0.0" = gateway), bssid ("" = any access point).
        Fields left out keep their value; a new ssid needs a password. The ESP
        tries the settings for 30 s and stores them only if it connects,
        otherwise it goes back to the previous ones. With wait, follows the
        change (serial port, or the old and the new address) and returns the
        final /wifi/config plus the address that answered."""
        out = self._req("POST", "/wifi/config", fields)
        if not wait or not out.get("applying"):
            return out
        return self._follow_change(out.get("address"))

    def wifi_reset(self, wait=True):
        """Erase the stored settings and go back to config.h (same trial)."""
        out = self._req("POST", "/wifi/config/reset", {})
        if not wait or not out.get("applying"):
            return out
        return self._follow_change(out.get("address"))

    def _follow_change(self, address, limit_s=50.0):
        targets = [self]
        if not self.link and address not in (None, "dhcp", "none"):
            new = Ps2(address, timeout=3, token=self.token)
            if new.base != self.base:
                targets.append(new)
        deadline = time.monotonic() + limit_s
        time.sleep(1.0)
        while time.monotonic() < deadline:
            for t in targets:
                try:
                    cfg = t._req("GET", "/wifi/config", timeout=3)
                except Ps2Error:
                    continue
                if cfg.get("change", {}).get("state") in ("saved", "reverted", "failed"):
                    cfg["answered_at"] = t.base
                    return cfg
            time.sleep(1.5)
        raise Ps2Error(f"wifi: no final answer within {limit_s:.0f} s at "
                       + " or ".join(t.base for t in targets)
                       + " (a new network may have given it another address: see the router's DHCP list)")

    # -- firmware update ------------------------------------------------------
    def ota(self, path, timeout=120.0, reboot_wait=60.0):
        """Firmware update over Wi-Fi: uploads an image built by PlatformIO
        (fw/.pio/build/d1_mini/firmware.bin) to POST /update (HTTP Basic,
        user "ota", password = the API token). The ESP writes it, restarts
        and rejoins Wi-Fi; returns once it answers again with a fresh uptime."""
        if self.link:
            raise Ps2Error("ota: needs Wi-Fi; over USB flash with pio/esptool")
        if not self.token:
            raise Ps2Error("ota: needs the API token (--token or PS2_TOKEN)")
        with open(path, "rb") as f:
            image = f.read()
        if not image or image[0] != 0xE9:
            raise Ps2Error(f"ota: {path} is not an ESP8266 firmware image")
        before = self.status()  # also checks the token
        if not before.get("ota"):
            raise Ps2Error(f"ota: firmware {before.get('version')} on the ESP has no OTA "
                           "(or no token): flash it over USB once")
        boundary = "----ps2client" + os.urandom(8).hex()
        body = b"".join([
            f"--{boundary}\r\n".encode(),
            f'Content-Disposition: form-data; name="firmware"; '
            f'filename="{os.path.basename(path)}"\r\n'.encode(),
            b"Content-Type: application/octet-stream\r\n\r\n",
            image,
            f"\r\n--{boundary}--\r\n".encode(),
        ])
        auth = base64.b64encode(f"ota:{self.token}".encode()).decode()
        req = urllib.request.Request(self.base + "/update", data=body, method="POST", headers={
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Authorization": f"Basic {auth}"})
        t0 = time.monotonic()
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                txt = r.read().decode(errors="replace")
        except urllib.error.HTTPError as e:
            raise Ps2Error(f"ota: HTTP {e.code} {e.read().decode(errors='replace')[:200]}") from e
        except Exception as e:
            raise Ps2Error(f"ota: {e}") from e
        # The update server answers 200 for errors too; only this text means success.
        if "Update Success" not in txt:
            raise Ps2Error(f"ota: {txt.strip()[:200]}")
        t_done = time.monotonic()
        time.sleep(2)
        while True:
            try:
                st = self._req("GET", "/status", timeout=3)
                if st["uptime_s"] <= time.monotonic() - t_done + 2:  # booted after the upload
                    break
            except Ps2Error:
                pass
            if time.monotonic() - t_done > reboot_wait:
                raise Ps2Error(f"ota: image accepted, but the ESP did not answer within {reboot_wait:.0f} s")
            time.sleep(1)
        return {"ok": True, "bytes": len(image), "upload_s": round(t_done - t0, 1),
                "back_after_s": round(time.monotonic() - t_done, 1),
                "version_before": before.get("version"), "version": st.get("version"),
                "uptime_s": st.get("uptime_s")}


def _main(argv):
    token = None
    if "--token" in argv:
        i = argv.index("--token")
        token = argv[i + 1]
        argv = argv[:i] + argv[i + 2:]
    if len(argv) < 3:
        print(__doc__)
        return 2
    host, cmd, args = argv[1], argv[2], argv[3:]
    try:
        p = Ps2(host, token=token)
    except Ps2Error as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    try:
        if cmd == "status":
            out = p.status()
        elif cmd == "ping":
            out = p.ping()
        elif cmd == "type":
            out = p.type(" ".join(args))
        elif cmd == "tap":
            out = p.kb_tap(args[0])
        elif cmd == "down":
            out = p.kb_down(args[0])
        elif cmd == "up":
            out = p.kb_up(args[0])
        elif cmd == "hotkey":
            out = p.hotkey(args[0].split("+"))
        elif cmd == "move":
            dx = int(args[0]) if len(args) > 0 else 0
            dy = int(args[1]) if len(args) > 1 else 0
            wheel = int(args[2]) if len(args) > 2 else 0
            out = p.mouse_move(dx, dy, wheel)
        elif cmd == "home":
            out = p.mouse_home(args[0] if args else "top_left")
        elif cmd == "click":
            out = p.mouse_click(args[0] if args else "left",
                                count=int(args[1]) if len(args) > 1 else 1)
        elif cmd == "button":
            out = p.mouse_button(args[0], args[1] == "down")
        elif cmd == "probe":
            out = p.probe(int(args[0]) if args else 10000)
        elif cmd == "help":
            out = p.help()
        elif cmd == "ota":
            out = p.ota(args[0])
        elif cmd == "wifi":
            out = p.wifi_config()
        elif cmd == "wifi-scan":
            out = p.wifi_scan()
        elif cmd == "wifi-reset":
            out = p.wifi_reset()
        elif cmd == "wifi-set":
            fields = {}
            for a in args:
                key, sep, val = a.partition("=")
                if not sep:
                    print(f"wifi-set: expected key=value, got {a!r}", file=sys.stderr)
                    return 2
                if key == "dhcp":
                    fields[key] = val.lower() in ("1", "true", "yes", "on")
                elif key == "password" and val == "-":
                    fields[key] = getpass.getpass("Wi-Fi password: ")
                else:
                    fields[key] = val
            out = p.wifi_set(**fields)
        else:
            print(f"unknown command: {cmd}")
            return 2
    except Ps2Error as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    finally:
        p.close()
    print(json.dumps(out, indent=2))
    state = out.get("change", {}).get("state") if isinstance(out, dict) else None
    if cmd in ("wifi-set", "wifi-reset") and state in ("reverted", "failed"):
        print(f"{cmd}: not applied ({state}): {out['change'].get('error', '')}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv))

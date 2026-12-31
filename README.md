# ESP8266 PS/2 keyboard + mouse emulator

An ESP8266 (Wemos D1 mini) that acts as a PS/2 keyboard and a PS/2 mouse
at the same time, controlled over Wi-Fi by a JSON HTTP API designed for
AI agents. Through a PS/2->USB converter it also drives PCs that only have
USB; through a PS/2->DIN adapter it drives AT-era PCs.

```
AI agent --HTTP/JSON--> ESP8266 --3.3 V--> BSS138 level shifter --5 V-->
    PS/2 ports of the PC  |  PS/2->USB converter  |  PS/2->DIN adapter
```

## What's inside

- `fw/lib/ps2dev/` - hardware-independent PS/2 device library: wire core
  (device-generated clock in both directions, abort/retransmit, parity),
  keyboard (Set 2) and mouse (wheel and buttons 4/5 extensions). It depends
  only on a small `Ps2Hal` interface, so the same code is tested on a PC.
- `fw/test/` - spec-based simulated PS/2 host (8042-style inhibits, aborts,
  parity errors, power cycles) and the tests that run the library against it.
- `fw/src/main.cpp` - the same API over Wi-Fi (token-protected HTTP, STA
  with an optional WPA2 AP) and over the USB serial port, PS/2 serviced
  from a 1 ms ticker, wiring probe, optional host power sensing, firmware
  update over Wi-Fi, network settings kept in flash, activity LED.
- `fw/lib/netcfg/` - network settings: validation and the flash image.
- `client/ps2client.py` - Python client and CLI for both transports
  (HTTP: standard library only; serial: pyserial).
- `docs/API.md`, `docs/wiring.md` - API reference, pins, wiring and power.
- `skills/ps2-remote/` - Claude Code skill that drives a PC through the
  emulator: layout-aware typing, focus and picture guards, mouse positioning,
  status, OTA and Wi-Fi settings (`skills/ps2-remote/SKILL.md`). Link the folder
  into `~/.claude/skills/` and copy `devices.example.ini` to `devices.ini`.
- `tools/gen_scancodes.py` - regenerates `fw/lib/ps2dev/src/scancode2.h`.

## Install the skill

As a Claude Code plugin:

```
/plugin marketplace add klubalo/skill-ps2-remote
/plugin install ps2-remote@skill-ps2-remote
```

A plugin update replaces the plugin's folder, so keep your `devices.ini`
elsewhere and point `PS2_DEVICES_INI` at it. Or clone the repository and link
`skills/ps2-remote` into `~/.claude/skills/` (Linux `ln -s`, Windows
`mklink /J`); `devices.ini` can then stay in the skill folder (git ignores it).

## Versions

One number for firmware, client and skill. A release: set it in
`fw/src/main.cpp` (`kVersion`), `.claude-plugin/plugin.json` and
[CHANGELOG.md](CHANGELOG.md), check with
`python -I skills/ps2-remote/tests/version_check.py`, then tag it `vX.Y.Z`.

## Quick API tour

```bash
T="Authorization: Bearer $PS2_TOKEN"
curl -H "$T" http://ps2emu.local/kb/type     -d '{"text":"echo hi\n"}'
curl -H "$T" http://ps2emu.local/kb/hotkey   -d '{"keys":["lctrl","lalt","delete"]}'
curl -H "$T" http://ps2emu.local/mouse/home  -d '{}'
curl -H "$T" http://ps2emu.local/mouse/move  -d '{"dx":120,"dy":40}'
curl -H "$T" http://ps2emu.local/mouse/click -d '{"button":"left"}'
curl -H "$T" http://ps2emu.local/status
```

Actions return after the host has accepted the data. Mouse values use
screen coordinates (`dy > 0` = down) and are relative. Full reference:
[docs/API.md](docs/API.md).

## Build & flash

```bash
cd fw
cp src/config.h.example src/config.h   # Wi-Fi, API token, host sensing
pio run -e d1_mini -t upload           # or -e nodemcuv2
pio device monitor                     # prints IP and timing
```

Without `config.h` Wi-Fi stays off and the API is served only on the
serial port (115200 Bd), e.g. `python client/ps2client.py COM3 status`.
A fallback access point is started only with `PS2_AP_PASSWORD` (at least 8
characters): there is no default password, because one derived from the
chip id could be computed by anyone from the AP's BSSID.

First check after wiring: `python client/ps2client.py COM3 probe 20000`
and plug in (or power up) the host meanwhile; it tells whether CLK and
DATA are swapped ([docs/wiring.md](docs/wiring.md#checking-the-wiring)).

Later updates can go over Wi-Fi (firmware 2.2+, token set):
`pio run -e d1_mini_ota -t upload --upload-port http://<esp-ip>` with the
token in `PS2_TOKEN` ([docs/API.md](docs/API.md#firmware-update-over-wi-fi)).

SSID, password, DHCP or static address, mask, gateway, DNS and a pinned
access point can be changed through the API (firmware 2.3+). They are kept
in flash, survive power loss and updates, and are tried for 30 s before
they are stored, so a wrong value cannot lock the ESP out
([docs/API.md](docs/API.md#network-settings)):
`python client/ps2client.py <esp-ip> wifi-set dhcp=0 ip=... mask=... gateway=...`.

The blue LED of the D1 mini (D4) lights while key events or mouse packets
go to the host. The LED of a PS/2->USB converter is driven by its own chip
and cannot be used for this.

Prerequisite: PlatformIO (`pip install platformio`).

## Host-side tests

```bash
g++ -std=c++17 -Wall -Wextra -I fw/test -I fw/lib/ps2dev/src \
    fw/lib/ps2dev/src/*.cpp fw/test/test_ps2host.cpp -o test_ps2host
./test_ps2host     # -> ALL TESTS PASSED (67 checks)
g++ -std=c++17 -Wall -Wextra -I fw/lib/netcfg/src \
    fw/lib/netcfg/src/netcfg.cpp fw/test/test_netcfg.cpp -o test_netcfg
./test_netcfg      # -> ALL TESTS PASSED (75 checks)
```

On Windows the MSYS2 MinGW g++ works (`C:\msys64\mingw64\bin`).

The skill's mouse logic has an offline test against a simulated remote PC (Python 3 + Pillow, no hardware):

```bash
python -I skills/ps2-remote/tests/sim_test.py   # -> all passed
```

## Wiring (short version)

Default pins: keyboard CLK=D1/GPIO5, DATA=D2/GPIO4; mouse CLK=D6/GPIO12,
DATA=D5/GPIO14; one 4-channel BSS138 level shifter for all four lines.
Power the ESP either from its own supply with host sensing on A0
(recommended) or from the PS/2 port. Details and the trade-offs:
[docs/wiring.md](docs/wiring.md).

## Protocol notes

- Keyboard: Set 2, FF reset (FA, then AA), F2 -> FA AB 83, ED LEDs, F3
  typematic, F0 set/query (query answers 02), F4/F5/F6, EE echo, FE
  resend. Each make/break sequence is one chunk: if the host aborts it,
  the whole chunk is sent again.
- Mouse: FF reset (FA AA 00), stream/remote/wrap, sample rate, resolution,
  scaling, E9 status, EB read, wheel/5-button extension probing (200/100/80 -> ID 03,
  then 200/200/80 -> ID 04). Motion is sent at the host's sample rate in
  steps of at most +-127, never with overflow bits.
- While a command waits for its parameter byte, or during BAT, no
  scancodes or motion packets are sent.

## Hardware verification status

Library and simulator agree (67 checks), network settings 75 checks; the
firmware builds for d1_mini and nodemcuv2. Tested on a Wemos D1 mini with a PS2-04H PS/2->USB
converter on Windows 11: keyboard (over 2000 key presses), mouse with
wheel (ID 4), wiring probe, serial API, Wi-Fi control with the ESP
powered from the converter, update over Wi-Fi, and network settings over
the API (static IP, wrong password rolled back, reset to `config.h`). Converter quirks:
[docs/wiring.md](docs/wiring.md#ps2---usb-converter). Not yet tested: a
real PS/2 port of an old PC. First checks on a new host: `GET /status`
after power-up (`host_bytes` should show the host's commands, mouse
`reporting` true once the host sent F4), then `/kb/type` into a text editor.

## License

Copyright (C) 2026 the esp_ps2_key_mouse authors

This program is free software: you can redistribute it and/or modify it
under the terms of the GNU General Public License as published by the Free
Software Foundation, either version 3 of the License, or (at your option)
any later version.

This program is distributed in the hope that it will be useful, but WITHOUT
ANY WARRANTY; without even the implied warranty of MERCHANTABILITY or
FITNESS FOR A PARTICULAR PURPOSE. See the GNU General Public License
([LICENSE](LICENSE)) for more details.

Additional permission under GNU GPL version 3 section 7: if you modify this
Program, or any covered work, by linking or combining it with the Espressif
ESP8266 SDK libraries (the binary libraries shipped with the ESP8266 Arduino
core, or a modified version of those libraries), containing parts covered by
the terms of the ESPRESSIF MIT License, the licensors of this Program grant
you additional permission to convey the resulting work.

The PS/2 scan code tables in `fw/lib/ps2dev/src/scancode2.h` are under the
MIT License: see [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

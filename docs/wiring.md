# Wiring

## Pins (Wemos D1 mini / NodeMCU)

| Signal | Label | GPIO |
|---|---|---|
| Keyboard CLK | D1 | GPIO5 |
| Keyboard DATA | D2 | GPIO4 |
| Mouse CLK | D6 | GPIO12 |
| Mouse DATA | D5 | GPIO14 |
| spare | D7 | GPIO13 |
| Host +5 V sense (optional) | A0 | ADC |

Do not use:

- **D3 (GPIO0), D4 (GPIO2):** must be high at reset (10k pull-ups on the
  board). A host may hold CLK low (inhibit) exactly when the ESP resets;
  the ESP would then start in flash mode or not boot. GPIO2 also drives the
  on-board LED and outputs UART1 while flashing. The firmware uses that LED
  as activity light (`PS2_ACTIVITY_LED`, active low): it only pulls GPIO2
  low after boot, so the boot strapping is not affected. Do not wire
  anything else to D4.
- **D8 (GPIO15):** must be low at reset (10k pull-down on the board); an
  idle PS/2 line is high, so the ESP would not boot.
- **D0 (GPIO16):** no open-drain mode.
- **TX/RX (GPIO1/3):** serial log and flashing; the boot ROM prints on TX at
  every start.

GPIO4, 5, 12 and 14 are plain inputs during boot, so the ESP leaves the
PS/2 lines released until the firmware runs.

### Checking the wiring

Not sure which wire is CLK and which DATA? Wrong order damages nothing
(all lines are open drain), it just does not work. Run the probe over the
serial port and plug in (or power up) the host meanwhile:

```bash
python client/ps2client.py COM3 probe 20000
```

`verdict` per port is `ok`, `swapped` (exchange the two pin numbers in
`config.h`, or the wires), or `no_activity` (the host did nothing during
the probe: plug the converter in while it runs). See
[API.md](API.md#wiring-probe).

## Level shifting: 3.3 V vs 5 V, open drain

PS/2 is a 5 V open-drain bus: the host pulls CLK and DATA up to 5 V, both
sides only ever pull a line low. ESP8266 pins are 3.3 V parts; do not tie
them to the 5 V lines directly.

Use one **4-channel bidirectional BSS138 module** ("I2C level shifter",
10k pull-ups on both sides) for all four lines:

- `LV` = 3V3 of the D1 mini, `LV1..LV4` = D1, D2, D6, D5
- `HV` = +5 V from the PS/2 side, `HV1..HV4` = keyboard CLK/DATA, mouse CLK/DATA
- `GND` common to the ESP, the module and the PS/2 side

The firmware never drives a line high: it only enables the output driver
of a pin whose latch is low (open drain), which is exactly what the
shifter expects.

## Connectors

PS/2 (6-pin mini-DIN) and AT (5-pin DIN) carry the same signals and the
same protocol, so a passive PS/2<->DIN adapter is enough for an AT PC.

| Signal | PS/2 mini-DIN | AT DIN-5 |
|---|---|---|
| CLK | 5 | 1 |
| DATA | 1 | 2 |
| GND | 3 | 4 |
| +5 V | 4 | 5 |
| not connected | 2, 6 | 3 |

XT-class PCs (8088) use a different, one-way keyboard protocol and are not
supported. Most AT-era PCs have no PS/2 mouse port; only the keyboard part
works there.

### PS/2 -> USB converter

A "PS/2 keyboard + mouse to USB" converter (Y cable, two PS/2 sockets)
makes the emulator usable on PCs without PS/2 ports: the converter is the
PS/2 host and presents a USB keyboard and mouse to the PC. Both sockets
carry the PC's USB 5 V. Either use two PS/2 male plugs or open the
converter and solder the four lines, +5 V and GND directly.

Cheap converters differ: some do not probe the wheel (the mouse then stays
at device ID 0), some re-initialise the devices only on USB power-up. The
`host_bytes` field of `GET /status` shows what the converter sent. A port
the converter never initialises (no host bytes at all after the emulator
starts) usually has CLK and DATA swapped.

Tested with a PS2-04H converter (USB `13BA:0018`, named "Barcode Reader",
low-speed USB with an 8 ms report interval):

- Keyboard: it loses key events, and stops sending USB reports for about
  1 s (the PC then auto-repeats the last key), when two events arrive
  closer together than its 8 ms report interval, e.g. a make and its break
  sent back to back. It never inhibits the bus or asks for a resend, so the
  emulator cannot see the loss. The firmware therefore waits
  `PS2_KB_EVENT_GAP_MS` (default 12 ms since firmware 2.3.6, 10 ms before)
  between key events: typing then runs at about 35 characters per second.
  At 10 ms over 2000 key presses
  arrived intact, also after pauses of 10 s to 3 min and right after an
  ESP reset. Two early test runs still lost a few keys with the same 1 s
  stall and the cause was not found; a later count (2026-12-31, 30 lines of
  142 events) gave 5 of 12 bad lines at 10 ms and 0 of 18 at 12, 15 and
  20 ms, hence the 12 ms default. Still check the screen after typing
  anything important.
- Mouse: it sends both extension knocks (sample rates 200/100/80 and
  200/200/80) back to back and asks for the ID only once afterwards; the
  emulator then reports ID 4 (wheel and buttons 4/5).

## Power

### Option A: own supply + host sensing (recommended)

Power the D1 mini from its own USB supply and enable `PS2_HOST_SENSE`:

```
PS/2 +5 V ---- 220k ---- A0 (D1 mini)
```

The D1 mini already has a 220k/100k divider on A0; with the extra 220k,
5 V reads about 950 of 1023. The firmware then ignores the bus while the
PC is off and sends BAT (keyboard `AA`, mouse `AA 00`) 0.5 s after the
host's 5 V appears, like a real keyboard that has just been powered up.

Pros: the ESP stays on Wi-Fi across PC power cycles, so an agent can type
in the POST/BIOS screens right after power-on.

Watch out: while the PC is off, the shifter's pull-ups feed roughly 0.5 mA
through the BSS138 body diodes into the PC's (or converter's) 5 V rail. If
a converter does not start cleanly when the PC is switched on, suspect
this back-feeding first.

### Option B: powered from the PS/2 port

Connect PS/2 +5 V to the `5V` pin of the D1 mini (one port is enough;
with a converter both ports share the same 5 V). Leave `PS2_HOST_SENSE`
at 0.

- Current: about 80 mA on average with Wi-Fi on, short peaks of
  200-300 mA while transmitting. A PS/2 port is specified for 275 mA per
  device and is usually fused at about 1 A; a USB 2.0 port gives 500 mA.
  A 220-470 uF capacitor on the 5 V pin smooths the peaks.
- Timing: the firmware releases the lines and answers the host within
  about 0.1-0.2 s of power-up, well inside the 0.3-0.75 s a real keyboard
  spends in its power-on self-test, and sends BAT 0.3 s after start. The
  slow part is Wi-Fi: the API is reachable 1-3 s after power-on with DHCP
  or well under 1 s with `PS2_STATIC_IP`. Late enough to miss the hotkey
  window of a fast-booting UEFI PC, usually fine for the long POST of an
  old PC.
- The ESP restarts with every PC power-off; a warm reset keeps it running.
- Do not plug the D1 mini's USB in at the same time unless your board has
  a diode between USB VBUS and the 5V pin (the original Wemos board has
  one, clones vary).

In both options GND of the ESP, the shifter and the PS/2 side must be
connected.

### Option C: straight on the PC's two PS/2 ports, with supercapacitors

Powered from either port through one diode each (no current between the
ports), supercapacitors to ride through a PC restart, one shifter on the
combined 5 V and a reset supervisor: [direct-ps2-supercap.md](direct-ps2-supercap.md).

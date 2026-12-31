# API

Base URL: `http://<device-ip>/` or `http://ps2emu.local/` (mDNS). All
requests and responses are JSON (`Content-Type: application/json`).

The same endpoints are served on the USB serial port (115200 8N1), see
[Serial transport](#serial-transport).

- **Authentication:** when the firmware has `PS2_API_TOKEN`, every endpoint
  except `/ping` needs `Authorization: Bearer <token>` (or
  `X-Auth-Token: <token>`); otherwise HTTP 401.
- **Synchronous:** an action returns only after all its bytes have been
  accepted by the host PC on the PS/2 wire. A screenshot taken right after
  the response therefore shows the result. `ms` in the response is the time
  the action took.
- **Errors:** `{"ok": false, "error": "..."}` with HTTP 400 (bad request),
  409 (host state: powered off, keyboard disabled, mouse not enabled by the
  host), 504 (host does not accept data, e.g. bus inhibited) or 401.
- **Warnings:** `{"ok": true, "warning": "..."}` when the data went out but
  something looks wrong (e.g. no host has ever talked to the keyboard port).

Machine-readable catalogue: `GET /help`.

## Liveness / info

| Method | Path | Description |
|---|---|---|
| GET | `/ping` | `{"ok":true}`, no authentication |
| GET | `/status` | Wi-Fi, host power, keyboard LEDs/scanning, mouse mode/ID/rate, per-port line levels, counters and the last bytes exchanged with the host |
| GET | `/help` | endpoint catalogue |
| GET | `/kb/keys` | array of all valid key names |

Wi-Fi settings: see [Network settings](#network-settings).

`/status` example (abridged):

```json
{
  "ok": true, "version": "2.3.4", "uptime_s": 123, "auth": true, "ota": true,
  "reset": {"reason": "Power On", "code": 0},
  "wifi": {"mode": "sta", "ip": "192.0.2.60", "ssid": "my-wifi", "status": "connected",
           "rssi": -58, "bssid": "AA:BB:CC:DD:EE:FF", "channel": 6, "connect_ms": 1630,
           "config": "stored", "change": "saved"},
  "host": {"power_sense": true, "powered": true, "adc": 948},
  "keyboard": {
    "scanning": true, "bat_pending": false, "event_gap_ms": 12,
    "leds": {"caps": false, "num": true, "scroll": false},
    "port": {"enabled": true, "queued": 0, "replies_queued": 0, "clk": 1, "data": 1,
             "stats": {"tx_bytes": 412, "rx_bytes": 9, "tx_aborts": 0, "rx_aborts": 0,
                       "rx_parity_errors": 0, "rx_framing_errors": 0, "dropped": 0,
                       "events": 64, "stalls": 0, "stall_max_ms": 0, "stall_ms": 0},
             "host_bytes": "FF ED 02 F3 20 F4", "sent_bytes": "FA AA FA FA FA FA"}
  },
  "mouse": {"reporting": true, "mode": "stream", "device_id": 3, "sample_rate": 100,
            "resolution": 3, "bat_pending": false, "port": {"...": "same as keyboard"}}
}
```

`reset` (2.3.4+) says why the ESP last started: `reason` / `code` from the SDK -
0 Power On, 1 Hardware Watchdog, 2 Exception, 3 Software Watchdog, 4 Software/System
restart (after an OTA update), 5 Deep-Sleep Wake, 6 External System (the RST pin). A watchdog
or an exception adds `exccause`, `epc1`, `excvaddr` and `depc` (look the addresses up in
the firmware's .elf with `xtensa-lx106-elf-addr2line -e firmware.elf <addr>`). A short
`uptime_s` with `Power On` means the supply dropped (the host's USB port, a sleeping PC).

`stalls` (2.3.5+) counts the times the host held the bus (CLK low or the lines busy)
for 100 ms or more while the port had data to send; `stall_max_ms` is the longest,
`stall_ms` their sum. A PS2-04H converter (USB 13BA:0018) silently drops a few key events
and then holds the bus for ~1 s, so a stall during typing means text was probably lost.

`host_bytes` / `sent_bytes` (last 16 each) are the first thing to look at
when a host or PS/2->USB converter does not recognise a device.
`event_gap_ms` is the minimum time between two key events
(`PS2_KB_EVENT_GAP_MS`, see docs/wiring.md, "PS/2 -> USB converter").
`events` counts the key events and mouse reports delivered to the host
since boot (the activity LED follows it).

`wifi` fields:

- `status`: the Wi-Fi stack's own view: `connected`, `wrong_password`,
  `no_ssid_avail`, `connect_failed`, `connection_lost`, `disconnected`,
  `idle`. `rssi`, `bssid`, `channel` and `connect_ms` (how long the last
  join took, start to IP address) only while connected.
- `config`: `stored` (set through the API, kept in flash) or `build`
  (`config.h`).
- `change` / `change_error`: result of the last settings change since boot
  (`pending`, `trying`, `saved`, `reverted`, `failed`); absent before the
  first change.

## Serial transport

One request per line, `<GET|POST> <path> [json body]`, for example

```
GET /status
POST /kb/type {"text":"hello"}
```

The answer is one line `@<status> <json>` with the same status code and
JSON as over HTTP. All other lines are the firmware's log and can be
ignored. No token is needed: the serial port requires physical access.
Lines are limited to 4095 bytes. Open the port with DTR and RTS released
(`ps2client.py` does): on boards with the auto-reset circuit asserting
one of them resets the ESP. `ps2client.py COM3 <command>` uses this
transport.

## Wiring probe

| Method | Path | Body |
|---|---|---|
| POST | `/probe` | `{"ms": 10000}` (100..60000) |

Releases both ports for `ms` and watches what the host does: from an idle
bus a host always pulls CLK low first. Plug in or power up the host (or
the USB converter) while the probe runs. Per port the answer gives, for
the line configured as CLK and the one configured as DATA, the pin, the
levels at start and end, `falls` and `leads` (times the line went low
alone from an idle bus), plus `verdict`:

| verdict | meaning |
|---|---|
| `ok` | only the configured CLK line led |
| `swapped` | only the configured DATA line led: swap the pins in `config.h` or the wires |
| `no_activity` | the host never touched the lines |
| `undetermined` | lines changed, but never from an idle bus (5 V side of the level shifter unpowered?) |
| `ambiguous` | both lines led: noise or a floating line |

Traffic is lost while probing; both devices restart with BAT afterwards.

## Keyboard

Key names are the lowercase identifiers of the scancode table (see
`GET /kb/keys`): `a`..`z`, `0`..`9`, `lctrl`, `lshift`, `lalt`, `lsuper`,
`rctrl`, `rshift`, `ralt`, `rsuper`, `capslock`, `numlock`, `scrollock`,
`f1`..`f12`, `return`, `escape`, `backspace`, `space`, `tab`, `kp0`..`kp9`,
`kp_enter`, `up`, `down`, `left`, `right`, `home`, `end`, `pageup`,
`pagedown`, `insert`, `delete`, `print`, `pause`, `menu`, punctuation
(`minus`, `equals`, `comma`, `period`, `slash`, `semicolon`, `quote`,
`leftbracket`, `rightbracket`, `backslash`, `backquote`), plus ACPI/media
keys.

| Method | Path | Body | Effect |
|---|---|---|---|
| POST | `/kb/down` | `{"key":"a"}` | press (make code) |
| POST | `/kb/up` | `{"key":"a"}` | release (break code) |
| POST | `/kb/tap` | `{"key":"a"}` | press + release |
| POST | `/kb/type` | `{"text":"Hello!","char_delay_ms":0}` | type text, shift handled per character |
| POST | `/kb/hotkey` | `{"keys":["lctrl","lalt","delete"],"hold_ms":50}` | press in order, hold, release in reverse order |
| POST | `/kb/raw` | `{"bytes":[28,240,28]}` | raw Set 2 bytes (here make A, break A), max 64 |
| POST | `/kb/config` | `{"event_gap_ms":10}` | minimum time between two key events, 1..100 ms; RAM only (a restart brings the build's default, `PS2_KB_EVENT_GAP_MS`, back); `GET /status` shows it as `keyboard.event_gap_ms` |

Notes:
- `type` accepts printable US-ASCII plus `\n`/`\r` (Enter), `\t`, `\b` and
  DEL (backspace), at most 2000 characters. Any other character rejects
  the whole request before anything is typed (the error names its index).
  Characters are mapped for the **US layout**: on a host with another
  layout (e.g. Czech) use `kb_tap` with key names instead.
- `type` compensates for an active Caps Lock (read from the host's LED
  state), so the text comes out as given.
- `char_delay_ms` (0..1000) slows typing down for hosts that lose fast
  input (e.g. DOS programs with a 16-key BIOS buffer).
- There is no auto-repeat: a key held with `kb_down` repeats only if the
  host generates the repeat itself.

## Mouse

The PS/2 mouse is **relative**. The API uses screen coordinates:
`dx > 0` = right, `dy > 0` = down, `wheel > 0` = scroll up. How many
pixels one count moves depends on the host's mouse speed and
acceleration; for predictable movement switch off acceleration ("Enhance
pointer precision") on the target, or verify the position from a
screenshot.

| Method | Path | Body | Effect |
|---|---|---|---|
| POST | `/mouse/move` | `{"dx":10,"dy":-5,"wheel":1}` | relative move; omitted fields = 0; each value max +-30000 |
| POST | `/mouse/home` | `{"corner":"top_left","distance":4000}` | push the cursor into a corner (`top_left`, `top_right`, `bottom_left`, `bottom_right`) to get a known position |
| POST | `/mouse/button` | `{"button":"left","down":true}` | hold/release one button |
| POST | `/mouse/click` | `{"button":"left","hold_ms":60,"count":1,"gap_ms":80}` | click; `count` 2 = double click |

Buttons: `left`, `right`, `middle`, `btn4`, `btn5`. Buttons 4/5 reach the
host only after it has switched the mouse to the 5-button extension (device ID 4).

Mouse actions fail with 409 until the host has enabled the mouse (PS/2
command F4). On a PC that means a PS/2 mouse port and an active driver;
behind a PS/2->USB converter the converter does it.

## Batch macros

`POST /batch` runs up to 200 action objects in order, each one delivered
before the next starts:

```json
{"steps":[
  {"act":"mouse_home"},
  {"act":"mouse_move","dx":300,"dy":200},
  {"act":"mouse_click","button":"left"},
  {"act":"delay","ms":300},
  {"act":"type","text":"echo hello\n"},
  {"act":"hotkey","keys":["lctrl","c"]}
]}
```

Actions: `kb_down`, `kb_up`, `kb_tap` (`key`), `type` (`text`,
`char_delay_ms`), `hotkey` (`keys`, `hold_ms`), `raw` (`bytes`),
`mouse_move` (`dx`, `dy`, `wheel`), `mouse_home` (`corner`, `distance`),
`mouse_button` (`button`, `down`), `mouse_click` (`button`, `hold_ms`,
`count`, `gap_ms`), `delay` (`ms`, max 30000).

Response: `{"ok":true,"executed":N,"total":M,"ms":T}`. It stops at the
first failing step: `{"ok":false,"executed":N,"failed_step":N,"error":"..."}`.

Every single endpoint also accepts an explicit `"act"` field.

### When the answer is lost

The firmware runs an accepted request to its end even when the connection
breaks meanwhile (seen: a 150-step `/batch` finished although the client got
a connection reset on weak Wi-Fi, RSSI -77). A client error therefore does not
mean "not executed". `client/ps2client.py` raises `Ps2NotSent` when the
request never reached the firmware (safe to repeat) and `Ps2Unknown` when it
was sent but the answer was lost. After `Ps2Unknown` compare the `events`
counters of `/status` (`keyboard.port.stats.events`, `mouse.port.stats.events`)
with the values from before, or look at the screen. Repeat only sequences
whose result does not depend on what already ran - moves that start with
`mouse_home` - never keys or clicks. Smaller batches lose less.

## Examples

```bash
T="Authorization: Bearer $PS2_TOKEN"
curl -s -H "$T" http://ps2emu.local/kb/tap -d '{"key":"return"}'
curl -s -H "$T" http://ps2emu.local/kb/type -d '{"text":"make test && ./run\n"}'
curl -s -H "$T" http://ps2emu.local/mouse/move -d '{"dx":120,"dy":40}'
curl -s -H "$T" http://ps2emu.local/mouse/click -d '{"button":"left","count":2}'
curl -s -H "$T" http://ps2emu.local/status
```

Python: `client/ps2client.py` (standard library only).

## Firmware update over Wi-Fi

| Method | Path | Body |
|---|---|---|
| POST | `/update` | multipart/form-data, one file part with the image (`firmware.bin`) |
| GET | `/update` | HTML upload form for a browser |

Enabled when `/status` shows `"ota": true`: Wi-Fi on, `PS2_API_TOKEN` set
and `PS2_OTA` not 0. Authentication is HTTP Basic with user `ota` and the
API token as password. The ESP writes the image next to the running one,
checks it, answers `Update Success! Rebooting...` and restarts; it is back
on Wi-Fi a few seconds later and the host sees a fresh BAT. A failed
update answers `Update error: ...` (also with status 200) and keeps the
old firmware. The first firmware with OTA (2.2) has to be flashed over
USB.

```bash
export PS2_TOKEN=...
python client/ps2client.py 192.0.2.105 ota fw/.pio/build/d1_mini/firmware.bin
# or build and upload in one step:
cd fw && pio run -e d1_mini_ota -t upload --upload-port http://192.0.2.105
```

`ota` refuses images that do not start with the ESP8266 magic byte and
waits until the ESP answers again. Keyboard and mouse should be left alone
during the ~10-20 s update. The upload form sends the token as a browser
login, which the browser then keeps: close the browser afterwards.

## Network settings

| Method | Path | Body / answer |
|---|---|---|
| GET | `/wifi/config` | settings in use, where they come from, state of the last change |
| POST | `/wifi/config` | any of `ssid`, `password`, `dhcp`, `ip`, `mask`, `gateway`, `dns`, `bssid`; fields left out keep their value |
| POST | `/wifi/config/reset` | erase the stored settings, back to `config.h` |
| GET | `/wifi/scan` | 2.4 GHz networks the ESP can see (`ssid`, `bssid`, `channel`, `rssi`, `enc`); blocks ~2 s |

The values in `config.h` are only defaults. Settings set through the API
are stored in flash (with a checksum) and win from then on. They survive a
power loss, a reset, an OTA update and a USB flash; only
`/wifi/config/reset` removes them. The serial port serves the same
endpoints without a token: the way in for the first set-up, or after the
ESP has lost its network.

```json
{"ok": true, "source": "stored",
 "config": {"ssid": "my-wifi", "password_set": true, "dhcp": false,
            "ip": "192.0.2.60", "mask": "255.255.255.0", "gateway": "192.0.2.1",
            "dns": "0.0.0.0", "bssid": ""},
 "change": {"state": "saved"}}
```

The password is never returned, only `password_set`. `ip`, `mask`,
`gateway` and `dns` are listed only with `"dhcp": false`.

**A change is tried before it is stored.** `POST /wifi/config` answers
first (`"applying": true`, `"trial_s": 30`, `"address"`: the new static IP,
`"dhcp"` or `"none"`), then the ESP reconnects with the new settings. It
stores them once it is connected (a join takes 1-4 s); if it does not
connect within 30 s it goes back to the previous settings and reports why:

```json
"change": {"state": "reverted",
           "error": "no connection within 30 s (last state wrong_password); previous settings restored"}
```

So a typo cannot lock the ESP out. Follow the change with
`GET /wifi/config` at the new or the old address: `pending` -> `trying` ->
`saved`, `reverted` or `failed` (connected, but the flash write failed).
`ps2client.py wifi-set` / `wifi-reset` do this and exit 1 on `reverted` or
`failed`.

Rules (HTTP 400 otherwise, with the reason):

- `ssid` 1-32 bytes. A new `ssid` needs `password` in the same request
  (`""` for an open network).
- `password`: `""` (open network), 8-63 characters, or the 64 hex digits
  of a pre-shared key.
- `dhcp`: `true` or `false`. With `false`: `mask` contiguous, /1 to /30;
  `ip` and `gateway` in the same subnet, different, neither the network
  nor the broadcast address. `dns` `"0.0.0.0"` = use the gateway.
- `bssid` `"AA:BB:CC:DD:EE:FF"` pins one access point when several share
  the SSID and one of them does not work for the ESP; `""` = any.
- Unknown fields are refused, so a misspelt `"pasword"` is not ignored.

The same values as in use answer `"changed": false` (and store them if
they came from `config.h`). While a change runs, every change request
answers 409. A reset when nothing is stored answers `"changed": false`.
When `config.h` has no SSID, a reset would turn the station off, so it is
accepted only over the serial port.

```bash
python client/ps2client.py 192.0.2.50 wifi-set dhcp=0 ip=192.0.2.60 mask=255.255.255.0 gateway=192.0.2.1
python client/ps2client.py 192.0.2.60 wifi-set password=-       # prompts for the new password
python client/ps2client.py COM3 wifi-reset
```

After a switch to DHCP over Wi-Fi the new address is not known in advance:
the client waits at the old address and gives up after 50 s even though
the change worked. Look the ESP up in the router's DHCP list, or use
`http://ps2emu.local/` where the network passes mDNS, or change it over the
serial port.

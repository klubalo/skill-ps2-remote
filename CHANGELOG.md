# Changelog

One version number for the whole repository: firmware (`kVersion` in
`fw/src/main.cpp`), client and skill (`.claude-plugin/plugin.json`).
`skills/ps2-remote/tests/version_check.py` checks that they agree.

## 2.3.6 - 2026-12-31

First version in this repository; earlier versions were developed without
version control.

- Firmware: default gap between key events 12 ms (was 10 ms). With a PS2-04H
  PS/2->USB converter, 5 of 12 test lines at 10 ms hit a ~1 s converter stall
  (lost keys, or a key left down and auto-repeated), 0 of 30 at 12 ms and more.
- Firmware (2.3.5): `stalls`, `stall_max_ms`, `stall_ms` in the port
  statistics - how often the host held the bus for 100 ms or more while data
  was waiting.
- Skill: `type` reports the ESP's delivery counters (`esp`) and, with the
  converter on the same PC, the Raw Input count (`esp.host`); any mismatch or
  stall gives `"ok": false`.
- Skill: `find`, `click --at X Y`, `rel` returns the cursor position,
  look-first after a refusal, `type --review`, `--tolerance`, `ignore add`,
  `screen shot --crop/--scale/--out`, `--help` for every command.

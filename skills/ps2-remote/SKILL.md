---
name: ps2-remote
license: GPL-3.0-or-later (LICENSE in the repository root)
description: Type text, press keys and hotkeys, move and click the mouse on a PC through the user's ESP8266 PS/2 keyboard+mouse emulator (Wemos D1 mini "ps2emu", JSON API over Wi-Fi or USB serial, PS2-04H PS/2->USB converter) - on the PC Claude runs on or on another PC seen in a picture (HDMI capture card, a screenshot or window of this PC such as Quick Assist / remote desktop / VNC, an IP-KVM or camera snapshot) - with Czech/other keyboard layouts handled, guards that refuse to type into the wrong window or click a changed screen, pixel-accurate mouse positioning (goto/at with calibration), and feedback from Raw Input, the cursor position or the picture. Also checks and maintains the emulator - status/doctor, firmware update over Wi-Fi (OTA), Wi-Fi settings (SSID, password, DHCP or static IP, mask, gateway, DNS, pinned access point), wiring problems. Use it whenever the user wants Claude to operate a computer by keyboard/mouse through the emulator or the ESP - "napiš na tom PC", "napiš do PSPadu", "zmáčkni Ctrl+Alt+Del", "klikni na tlačítko", "pohni myší", "ovládej ten počítač", "Rychlá pomoc", "vzdálené PC", "PS/2 emulátor", "ps2emu", "D1 mini", "převodník PS/2", "nahraj firmware do ESP", "změň IP / Wi-Fi na ESP" - even when the emulator is not named.
---

# ps2-remote - keyboard and mouse of a PC through the ESP PS/2 emulator

An ESP8266 (Wemos D1 mini) plays a PS/2 keyboard and a PS/2 mouse. It hangs on a
PC's PS/2 port or on a PS/2->USB converter and takes commands as JSON over
Wi-Fi (token) or its USB serial port (no token). Everything goes through
`scripts/ps2.py`: it picks the profile from `devices.ini`, reads the token,
checks that the input is going where you think, and calls the project's client.

- The skill lives in the firmware repository (`<repo>/skills/ps2-remote`) and
  uses that repository's `client/`, `fw/` (OTA builds, `fw/src/config.h` =
  token) and `docs/` (`docs/API.md` = full API, `docs/wiring.md` = pins,
  converter quirks, power). Install it by linking the folder into
  `~/.claude/skills/` (Windows `mklink /J`, Linux `ln -s`); a plain copy
  elsewhere needs `project` in `devices.ini`.
- Python 3, Windows for the this-PC checks; Pillow for pictures; pyserial for
  `--serial`; ffmpeg and the `hdmi-capture` skill only for the `video` picture
  source (§3a).
- Set `PYTHONIOENCODING=utf-8` in Git Bash so Czech text prints correctly.

```bash
S=~/.claude/skills/ps2-remote/scripts          # Windows: %USERPROFILE%\.claude\skills\ps2-remote\scripts
python $S/ps2.py devices                       # profiles; WARNING if one contradicts where the converter is
python $S/ps2.py doctor                        # reachable? host talking to both ports? lock, picture, Wi-Fi
# the converter is in THIS PC (profile bench)
python $S/ps2.py focus pspad.exe               # click its title bar (checked first)
python $S/ps2.py type --expect pspad.exe --wait-focus 60 "Příliš žluťoučký kůň"
python $S/ps2.py goto 640 400                  # real cursor to screen pixel 640,400
# the converter is in ANOTHER PC, seen in a picture (profile bench-remote, §3a)
python $S/ps2.py -d bench-remote screen start  # video source: start the live picture (others need no start)
python $S/ps2.py -d bench-remote screen shot   # save shot-bench-remote.png, then Read it
python $S/ps2.py -d bench-remote at 812 455    # cursor there, seen there, click, wait, new shot
python $S/ps2.py -d bench-remote type "text"   # only after you looked at the picture
```

## 1. Which PC gets the input - pick the right profile

The same ESP can drive this PC or another one, depending on where the user
plugged the converter. The checks differ completely, so every profile says
which (`target` in `devices.ini`):

- `this-pc` - the converter's USB is in the PC Claude runs on: the focused
  window, the cursor position and Raw Input are read here.
- `remote` - another PC, seen only in a picture (its HDMI on the capture card,
  or a Quick Assist / remote-desktop window on this PC, §3a): every check uses
  that picture.
- `auto` - decided each time by whether `converter_vid` is plugged in here.

Every input command checks the profile against reality (is a USB device with
`converter_vid` in this PC?) and refuses with **exit 3** when they disagree -
otherwise a `this-pc` focus check would look at the wrong machine, or remote
input would land here unchecked. Switch the profile (`-d bench-remote` /
`-d bench`) instead of editing `target`; `--ignore-target` only when the user
explains why the check is wrong (e.g. a second converter with the same VID).
`doctor --active` proves it: two one-count moves must show up in this PC's
Raw Input when the converter is here.

## 2. One session at a time

Two Claude sessions driving one ESP push each other's cursor around (it
happened: a bench test here moved the cursor on the remote PC another session
was working on). Every input command takes a lock on the ESP for its session
(10 min, renewed by each command; `%LOCALAPPDATA%\ps2-remote\lock-*.json`).
Another session's command then stops with **exit 4**, nothing sent. Tell the
user who holds it; `unlock --force` only with their OK. `lock --ttl 60 --note
"what"` holds it longer for a long job; `unlock` when done.

## 3. Safety: input goes to whatever is in front

The emulator is a real keyboard and mouse. A stray `Ctrl+W`, `Enter`, text in
a chat or terminal, or a click on the wrong button cannot be undone, and the
user (or someone else) may be working on that PC.

**This PC** - `type`, `tap`, `down`, `up`, `hotkey`, `batch` with keys need
`--expect <program.exe>`; the foreground program is checked right before
sending (exit 3 if it is another one). `click`, `button .. down` and `at`
check the window **under the cursor** instead. The user answers you in another
window (VS Code), so the focus is usually gone when you act: add
`--wait-focus 60` and tell the user to click into the program now - or, when
they say so ("klikni si tam sám"), `focus <program.exe>`: it finds the window,
asks it where its caption is (a title-bar point that is not a button, menu or
tab, and not covered by another window), moves there with feedback, checks
again and clicks - a caption click only activates the window, it does nothing
inside. It then checks that the program is in the foreground (exit 1 if not).
`--dry-run` only says where it would click. A covered window, or one that draws
its own title bar and calls it all "client" area, is refused (exit 1): look at
the screen and click a harmless spot with `at X Y --click left --expect EXE`.

**Remote PC** - you see it only in the picture, so the picture is the guard:

1. `screen shot` saves the current picture to `shot-<profile>.png` in the
   state folder: **Read it** and decide what to do. `--crop X,Y,W,H [--scale
   F] [--out FILE]` also saves a zoomed part (small text) in the same step. (Source `video` needs
   `screen start` once before: it starts the hdmi-capture skill's live picture,
   or uses one that already runs. hdmi-capture's `grab`, `wait-change` and
   `wait-stable` keep working on the same frames. `screen stop` ends it only if
   `screen start` started it. It runs for 4 h; when the one `screen start`
   started has run out, the next command starts it again and says so.)
2. Keys and clicks are refused (exit 3) when the picture changed since that
   shot (more than 4 regions or 2500 px²): someone else may be working, a
   dialog may have popped up. The refusal saves the new frame as the shot, and
   **every further key or click is refused until `screen shot`** - look, then
   repeat (a `;` after a refused command used to slip through: 2026-12-30 a
   `type 'cmd'` went into a dialog on a monitor the picture did not show). A
   change that does not matter (a clock, a title bar, a taskbar preview, a
   growing log): `--ignore x,y,w,h` (repeatable), `ignore add x,y,w,h [--ttl
   MIN]` for the rest of the task (30 min, gone with `unlock`; `ignore list`,
   `ignore clear`), permanent ones in `ignore` in `devices.ini`, or `--force`.
   A **click** is also refused when the place the cursor was last seen at
   changed (a cursor-sized change there: someone moved the mouse) - small
   enough to pass the rule above (a moved cursor is ~450 px²).
3. After every input command the script waits until the picture is stable,
   saves it as the new shot and prints the changed regions: Read it before
   the next step.
4. **One command per Bash call when it changes something**, or `set -o
   pipefail` and `&&`: `a; b` runs `b` after a refused `a`, and `| tail -1`
   swallows the exit code. Never `type ... && tap return` for a command
   line that changes anything: `type --review`, read the text in a `screen
   shot`, then `tap return` (§6).
5. A dialog the picture does not show (a UAC prompt on the secure desktop, a
   window on another monitor) is never answered blind: tell the user and ask.

### 3a. Where the picture comes from

`picture_source` in the profile, or `--picture SPEC` for one command
(`screen status` says whether it is ready):

| source | use it when | notes |
|---|---|---|
| `video[:CARD]` | the target's own HDMI goes into the capture card: BIOS, boot, old PCs, no network | hdmi-capture's live picture (`screen start`); a new frame every ~0.33 s (`picture_fps`); CARD = VID:PID or name, default = hdmi-capture's card; `picture_size` = its `--size` |
| `screen` | the target is shown full screen on THIS PC (Quick Assist, RDP, VNC) | this PC's desktop, physical pixels, ~50 ms; `picture_crop` cuts out a part |
| `window:PROGRAM.exe` or `window:TITLE` | the target is in one window on this PC | client area only, ~50-80 ms, works while other windows cover it (PrintWindow; a program that gives black must be visible); coordinates follow the window when it moves |
| `file:PATH` | another program keeps writing a picture (e.g. another session's live capture) | must be updated at least every 10 s |
| `cmd:COMMAND` | any tool that writes an image to stdout or to `{out}` (`vncsnapshot`, a script) | runs per picture, 30 s limit |
| `url:URL` | an IP-KVM / IP camera snapshot | fetched per picture |

Coordinates (goto, at, ignore, calibration) are pixels of the picture after
`picture_crop`; switching to a source that shows the target at another place
or scale needs `calibrate` again (a note says when the calibration was made
with another source). Not verified yet: whether the remote PC's cursor shows
in a `screen` / `window` picture of a Quick Assist window (this PC's own cursor
is never in a screenshot). If `calibrate` and `at` do not find the cursor
there, use `video`.

If the picture keeps changing although you did nothing, or the cursor moves by
itself, **someone is using that PC: stop and ask the user**.

Mouse moves alone (`move`, `home`, `goto`, `rel`) are not guarded - they input
nothing - but a wheel value scrolls whatever is under the cursor. Never type
passwords or other secrets unless the user gives them for that purpose.

## 4. When the answer is lost (exit 5)

On weak Wi-Fi (RSSI below about -75, `doctor` warns) the connection can break
**after** the ESP received a command: it still runs it (a 150-step batch
completed although the client got WinError 10054). So the client tells two
cases apart:

- *not sent* (connect failed) - nothing ran; `ps2.py` retries once by itself.
- *answer lost* - it may have run fully, partly or not at all. `ps2.py`
  compares the ESP's event counters and stops with **exit 5** and what it saw.

Rule: **never repeat keys or clicks after exit 5** - Read a fresh shot first
(a repeated `type` doubles the text, a repeated click may confirm a dialog).
Only moves that start with `mouse_home` are safe to repeat (the home makes the
end position independent of what ran before); `goto`, `at`, `home` and
`calibrate` retry those by themselves. Large batches are sent in chunks of 80.

## 5. Mouse positioning

The PS/2 mouse is relative and the target accelerates fast packets. Windows
("Enhance pointer precision", measured on Windows 11; details in
`scripts/ballistics.py`): an 8-count packet moves ~1 px per count, a 1-count
one 0.57, a 127-count one up to 2.5; the curve is piecewise linear (Windows'
default curve), and Windows **remembers the packet before**: 127 counts move
196 px right after a slow packet and 321 px after a fast one - a pause, even
3 s, does not reset that. The host takes one packet per 10 ms (100 Hz).

Without a model of the target, moves go in 8-count steps, x first, then y
(predictable, ~2.5 s across 1920 px). `calibrate --full` measures the target's
pointer model (below); with it `goto`/`at`/`drag` plan **straight moves** for
that target, in one of these modes:
`--fast` (goto/at default: the largest packets, ~0.1 s for any distance),
`--natural` (human-like: bell-shaped speed, slight arc, ~0.3-0.8 s),
`--steady` (8-count packets, within ~1 px of the line; drag default),
`--axis` (the old 8-count steps). Each planned move starts with one 1-count
packet: whatever moved the pointer before, the rest then lands as predicted.

- **This PC**: `goto X Y` - a planned straight move (with a local pointer
  model; else 8-count steps), then corrections from the real cursor
  (GetCursorPos, physical pixels = the HDMI picture of this PC), within 2 px.
- **Remote**: `goto X Y` = steps with the calibration (`origin` = where the
  cursor's tip (hot spot) lands after `home`, `gx`/`gy` = picture pixels per
  count). Coordinates are picture pixels (`picture_crop`). The skill remembers
  where it left the cursor (`cursor-<profile>.json`, 15 min): when the picture
  shows nothing changed since the last shot, the next `goto`/`at`/`drag` starts
  from where the cursor was last seen ("moved": "from last position", ~0.4 s
  for a short way); otherwise - someone may have moved the mouse - from a home
  corner: the top-left one ("from home"), or another one that is clearly
  nearer once the self-calibration knows where it is ("from the bottom-right
  corner"; below). If the cursor does not show up where expected, the move is
  repeated from the top-left corner.
  - `calibrate` measures it: home, then 160x120, 560x420 (and, if needed,
    360x270) counts in steps, a frame each. The cursor may look different at the
    points (arrow, text cursor, a paint program's pencil with its tip at the
    bottom-left): the gain comes from the two points where it had the same size,
    the origin from the home corner (there the cursor's box starts at its tip
    whatever the shape). Only if every point showed another shape is the gain
    taken from the corner, with a note (off by the tip's place in the cursor).
    Needs a calm screen and the corner not covered by an ignore region;
    otherwise `calibrate set OX OY X Y [CX CY]` from a shot you read yourself:
    the tip at home and after CX x CY counts (the error message names the
    counts its shot shows; default 560 420). Recalibrate when the remote window
    moves or changes size.
  - It then repeats the move in 64-count steps. If the cursor lands within 3 px
    of the same point, the target does not accelerate ("Enhance pointer
    precision" off) and the calibration stores `step: 64`: goto/at are 8x
    faster. Otherwise it keeps `step: 8` and says so (`fast_step_offset` = how
    far the big steps went off). `calibrate set` always stores 8.
  - `at X Y [--click left|right|double|none]` - picture guard, the move (from
    the last position or from home), then the cursor must **show up at X,Y**
    in the picture (in two frames in a row, none older than the move plus the
    source's lag: a capture card's frames show the screen of ~0.5 s ago, and
    after a 1 px correction such a frame still shows the cursor where it was -
    taken for the result, it once put `--precise` dots 3-4 px off) and its **tip** (the
    pixel it is drawn on) must be within 1 px of X,Y - exactly on it with
    `--precise` - else nothing is clicked (exit 3). Where the tip is comes from
    the cursor's template (below). A tip 2-12 px off is moved onto X,Y ("tip
    moved by dx,dy px", up to 3 corrections, each aimed at the pixel; one that
    turns back is aimed 0.8 px further, because it loses the remainder of the
    motion before it; one that did not move it is sent again 1 px further).
    With `--precise` the move itself aims 0.5 px short, so a miss is mostly
    short and its correction goes on in the same direction (not on a pointer
    whose `calibrate --full` measured no turn-back loss: an exact aim lands
    there). `drag` starts its
    line as with `--precise`. Cost: about one extra correction (~1 s) per
    click in two (simulation: 24 corrections in 20 clicks). An unknown cursor, a bigger
    miss, or a cursor not found again sends it home and to X,Y at reference
    speed, learning that cursor on the way ("again from home at reference
    speed (learnt this cursor's tip)") and its tip is then moved onto X,Y the
    same way; the answer ends with "tip at X,Y". When a correction gives up,
    `moved` says why in brackets (not found again, "moved" further than asked
    = a tooltip or highlight was taken for the cursor, too far off) - quote it
    in feedback. A tip that is still not within the tolerance after the move
    from home is refused too (exit 3, nothing clicked; it used to click 11 px
    off on 2026-12-30). `--tolerance N` (px) for big targets.
    Then it clicks and waits for the picture to settle (or stays unchanged for
    the source's settle time - a click that changes nothing does not wait the
    full limit). That wait never ends before the source's lag (0.8 s for
    video), so a hover effect seen first cannot pass for the click's result.
  - `rel DX DY [--y-first]` - relative move in picture pixels, small steps.
    The answer has `cursor`: where the learnt cursor was recognised afterwards
    (kept for the next `goto`/`at` and for `click --at`), or null.
    Negative numbers: `rel -40 10` (or `rel -- -40 10`).
  - `click [BUTTON [COUNT]] --at X Y` - clicks where the cursor stands only if
    it was last seen within 3 px of X,Y (`--tolerance N`) and that place has
    not changed since (no move, so an open menu stays open). Prefer it to a bare
    `click` after `rel`: on 2026-12-30 the user moved the mouse between a `rel`
    and a `click`, and two clicks landed elsewhere.
  - `find` - a 64-count move right (or back left); the cursor is the pair of
    equal changes that far apart (a status bar showing the pointer's
    coordinates does not pair up - it fooled the first version on 2026-12-30),
    and its place is kept: the next `goto`/`at` starts there without a home
    corner. A cursor shape not learnt yet gives `ok: false` with
    `cursor_box`: its tip cannot be told from the picture (an arrow's is its
    top-left pixel, Paint's pencil its bottom-left one); `at` learns it on
    its way from home at reference speed - that works also with the corner
    outside the picture as long as the calibration's `origin` holds (tested
    live 2026-12-30 with the origin at -960,0).
  - **Desktop over two monitors** (seen 2026-12-30: after the display slept,
    a cloned output came back as an extended desktop; the card sees one
    monitor): the top-left home corner lies on the other monitor, so `home`
    leaves no change in the picture (the answer's `note` says so), `goto`
    answers `ok: false` with "the cursor did not show up", `at` refuses with
    "cursor not seen". Then: `find`, and `at` works from there (from the last
    position) as long as the picture stays unchanged; after a change `find`
    again. New windows may open on the invisible monitor: `hotkey
    lsuper+lshift+right` (or `left`) moves the active window over. `Win+P`
    (projection mode) only with the user's OK - it changes their setup.
  - Measured without a pointer model (a Windows PC through the HDMI card,
    acceleration on, live picture at 10 fps): `at` from the last position 1.7-3 s (most of it is
    waiting for the picture), from home ~5 s; `calibrate` ~9 s. Clicks landed
    1-3 px from the target; with a corner-based gain (the cursor changed its
    shape at every point - over text and toolbars it does) the error grows to
    ~0.5 % of the distance (5-6 px at 700 px). For drawing or tiny targets,
    calibrate with the points over a plain area - and measure the pointer model.
  - Measured with a pointer model (same set-up, `calibrate --full` through the
    picture): `at` with a click from home 3.5-3.7 s (`--fast`), 4.3-4.6 s
    (`--natural`), 6.7-7.4 s (`--steady`); from the last position 1.6-2.6 s;
    a 3-segment drag of ~500 px: `--fast` 2.2 s, `--steady` 3.1 s,
    `--natural` 4.1 s. 18 clicks from home to x 1080-1580, y 900-980 (moves
    of 1400-1800 px) landed 1-4 px off; with a profile measured without the
    127/64 legs (below) 2-7 px - a long move is mostly 127-count packets, so
    their gain decides. About +2 px remained with every profile, the
    real-cursor one too: see "Accuracy limit" below.
  - Measured with cursor templates (same set-up, 2026-12-24, a drawing in a
    paint program: lines, rectangles, an ellipse, fills, airbrush, brush,
    eyedropper, eraser, text, moving and resizing its window): 8 cursor
    shapes (cross, bucket, airbrush, eyedropper, brush, eraser, resize arrow,
    arrow) were each learnt once from home and found again afterwards; clicks
    and drag starts landed within 1-2 px.
  - Measured with the self-calibration and home corners (same set-up,
    2026-12-25, refitted profile, 16 pencil dots spread over a 850x950 px
    canvas, every second one forced to start without a known position,
    measured from the picture alone): 14 of 16 within 1 px, worst 2 px, mean
    offset -0.1 / -0.4 px; 2.6-3.4 s per dot; 8 started from the bottom-right
    or top-right corner, none refused. The same day with the corners pinned,
    the hotspot rounded and the frame lag rule: 16 of 16 within 1 px (worst
    1 px, mean +0.1 / -0.1, 3.5-4.0 s per dot), and with `--precise` **16 of
    16 exactly on the pixel** (3.6-5.9 s, one 16 s that went home once).
  - Measured through a remote desktop (2026-12-25: a Linux PC's paint program
    in a full-screen remote-desktop client on the same HDMI display, the
    calibration loaded from the profile above, only the two left home
    corners usable): the first 16 brush dots 14 within 1 px (worst 3 px,
    while a new cursor with a brush outline was learnt), the next 16 all
    within 1 px (8 exact, ~3 s per dot), 8 with `--precise` 7 exact and one
    1 px off; a 23-stroke drawing joined cleanly.
  - Measured on Windows 7 with pointer acceleration off (2026-12-25, its own
    HDMI into the card, Paint full screen): `calibrate` + `calibrate --full`
    (61 s) found 1.000 px per count for every packet size and no turn-back
    loss (check moves 0.0 px). With those rules: 12 pencil dots 10 exact, the
    first 2 within 1 px (they started from a position stored before the fix);
    8 with `--precise` all exact without a correction, ~3.5 s per dot.

**Where the tip is: cursor templates.** The picture shows the cursor, not
where in it the pointer is (its hotspot: the tip of an arrow or a pencil, the
middle of a cross or an I-beam, anywhere in a custom cursor). Each cursor
shape is learnt as a template - its pixels and their brightness around the
hotspot - from positions known without the picture:
- after `home` the hotspot is exactly the home corner (+-0.5 px). The corner
  must not lie in an ignore region; at home Windows often shows a resize
  cursor, of which only a quarter is visible.
- a move from home at **reference speed** (pure-axis 8-count packets, the
  calibration's own unit) puts it where the calibration says, +-(0.5 px +
  0.12 % of the distance).

A template is found again on any background: candidate places come from
pixels of similar brightness; a place counts when >= 85 % of the template's
pixels agree with the picture there and it explains >= 30 % of what changed
(a tooltip or menu next to the cursor is not taken for it; among equally good
places the one nearest the expected spot wins). One cursor learnt on two
backgrounds is merged as soon as both templates match the same sighting; each
new measurement refines the hotspot, weighted by its uncertainty; a clean,
close match adds the pixels the template lacked (up to 2500). So a new cursor
(a tool, a resize arrow, a text cursor, a hand) costs one extra trip from
home, once. Templates are kept in `tips-<profile>.json` (40 at most, the
least recently used go) and hold while the calibration's origin and gain
stay. `PS2_DEBUG=1` prints what was matched, corrected and fitted.

**Self-calibration from every `at` (picture only).** Each time a known cursor
is found after a move whose start is known (a home corner, or the place it was
last seen), that sighting is kept (`tips-<profile>.json`, the last 300) as one
equation per axis: where the template matched + its hotspot = start + gain x
the pointer model's output of the packets sent - the loss when the move turned
back. A least-squares fit over all sightings (`scripts/selfcal.py`) gives at
once: the templates' hotspots, two corrections of the calibration's gain (slow
packets up to 16 counts, faster ones), what a move loses when it turns back,
and where moves from each home corner start. The same cursor seen at two places
measures the gain whatever its hotspot, so ordinary clicking keeps sharpening
the calibration; sightings far off the fit (a tooltip taken for the cursor)
are left out. Moves are planned with it: gain corrected, a move that turns back
aimed that much further. Measured in the simulation (a Windows-like target, the
calibration's gain 0.5 % off on purpose): after ~20 clicks the gain was right
within 0.05-0.2 % and the last 10 clicks landed 0-1 px off.

A cursor never seen in a home corner (a pencil over a canvas: in the corner
the pointer is an arrow) gets its hotspot only through the moves that brought
it, i.e. through the corners they started from. When the picture is the
target's **whole screen at its own resolution** (`pixel_exact`, below), those
corners are physical: the pointer stops on the screen's first and last pixel,
and a move away starts ~0.7 px beyond it (the remainder the push left; Windows:
0.7 after the top-left push, 0.68 / 0.94 after the bottom-right one, measured),
the same at both ends of an axis. A pointer whose `calibrate --full` measured
no turn-back loss keeps no remainder (Windows without "Enhance pointer
precision": 1 px per count at any speed), so there its moves start on the pixel;
with 0.7 assumed, a Windows 7 pencil's hotspot came out 0.7 px off and every dot
landed (+1, +1). The fit then pins the hotspot to ~0.4 px, and
because the cursor is drawn on whole pixels, a hotspot known within 0.5 px and
within 0.3 px of a whole pixel is **rounded to it** - from then on the reported
tip is the pixel the click lands on. On the live Paint data of 2026-12-25 this
gave the pencil's hotspot (-1, 0), exactly what its dots showed (the earlier
fit had drifted to (-1.1, +1.0), and the last 7 dots landed 1 px high); in the
simulation the pencil was rounded after 2 clicks and all 18 clicks after that
landed exactly with `--precise`. `pixel_exact` in `devices.ini`: `auto`
(default: the calibration's origin is 0,0, the picture's size is known and
both axes show the same gain within 2 %), `yes` or `no` - say `no` when the
picture is scaled (a 2560x1440 screen captured at 1920x1080, a remote-desktop
window): then corners stay loose and nothing is rounded.

**Home corners.** A move from home is the more exact the shorter it is, so a
move whose start is not known goes from the nearest corner the fit knows
(`mouse_home` into `top_right`, `bottom_left`, `bottom_right`) when it is
clearly nearer than the top-left one. Cursors are learnt in the top-left corner
only (in the others most of the cursor is off the screen). When the picture is
the target's whole screen (`origin` 0,0 and the picture's size from
`calibrate`), the other corners start at the picture's last pixel + 0.7
(+0 on a pointer without turn-back loss; +-0.4 px at 1:1, +-3 px otherwise); otherwise a corner is used only
once sightings placed it (that needs moves from it, so: the top-left one).
The pointer passes another corner without waiting there, but a corner can
open something on hover (Windows 11 widgets in the bottom-left corner,
GNOME's activities top-left, macOS hot corners): when the picture changed a lot
away from the cursor's way after such a move, `at` clicks nothing (exit 3,
"REFUSED: the picture changed away from the cursor"). Leave such corners out:
`home_corners = top_left,top_right,bottom_right` in `devices.ini` (default
all; top-left is always used).

**A remote desktop on the PC with the converter** (RDP or a VNC viewer full
screen on the display the picture shows): the mouse moves that PC's pointer and
the client passes the position on, so the pointer model is the client PC's. A
calibration made on the same display under another profile can be loaded
(`calibrate load`) and checked with a few clicks. The cursor in the picture is
the client's, drawn in the remote shape. Things seen there: home corners that
lie on another monitor of the client leave the picture (`home_corners`); the
client's connection bar drops down when the pointer touches the top edge
(`ignore` it); programs that mark the pointer elsewhere (rulers, a coordinate
readout) need `ignore` too; a running selection outline changes the picture all
the time, so the guard refuses until you have looked and pass `--force`. With
home corners on one side only, a new cursor's hotspot settles slowly in that
axis (~40 sightings): `--precise` is exact only after a while, the default 1-px
tolerance is not affected.

**Accuracy limit (Windows, measured).** Windows keeps a sub-pixel remainder of
the pointer position: the first packet after a change of direction moves ~1 px
less, and equal legs back and forth show the same whole number (37 x 8 counts
gave 296 px both ways at a true gain of 1.0025 px/count). `calibrate --full`
therefore fits that loss together with the gain (one value for both axes:
0.56 px through the HDMI picture, 0.39 px with the real cursor); without it
the gain came out 0.1-0.3 % low (1.0014 through the picture, 1.0017 with the
real cursor, against 1.0025-1.003 measured from home in one direction; with
it 1.0028 and 1.0026, fit rms 0.25 -> 0.16 %). Profiles measured before
can take it over: `calibrate refit` fits the stored runs again (no input).
The rest is noise: through a picture a gain cannot be measured better than
~0.1 % on an 800 px area, which the self-calibration then takes over. For
single-pixel work still use `rel` and look.

**Pointer model: `calibrate --full`, profiles.**
- This PC: `calibrate --full [--area x,y,w,h]` reads the real cursor (default
  area: the middle of the primary screen). Remote: the normal `calibrate`
  first, then `calibrate --full --area x,y,w,h` - a plain, calm part of the
  picture, at least 300x200 px (an empty canvas or document, the desktop),
  where the cursor keeps one shape; the cursor stays inside it.
- It sends ~36 runs (equal packets of speeds 1..127 along both axes, a fast
  packet right after a slow one, diagonal packets) and legs of 127- and
  64-count packets back and forth across the area's longer side, each leg
  measured (~2500 px of travel per speed: a move across the screen is mostly
  127-count packets, and their gain must be right to ~0.2 % for it to land
  within 3 px). It fits the curve, the speed metric and the memory, stores
  `pointer` and new `gx`/`gy` in the calibration, then makes 8 test moves
  (`check`: each within 3 px + 1 % of its length). `--save NAME` also keeps
  it as a profile. Measured: this PC (real cursor, 840x960 area, without the
  legs) 31 s, fit 0.14 % rms, test moves 0-2.1 px over up to 830 px; through
  the HDMI picture (840x400 area) fit 0.17 %, test moves up to 2.9 px
  (`--fast`) and 4.5 px (`--natural`), the 127-count gain within 0.06 % of
  the real-cursor profile (0.24 % low without the legs). `verify` through
  the picture: max 1.8 px (rms 1.1) with its own profile, max 2.9 px with
  the real-cursor profile loaded `--pointer-only`: a profile measured with
  the real cursor works through a picture. A larger area gives a better
  model; the longer side should be >= 700 px.
- A later plain `calibrate` keeps the pointer model: it belongs to the target
  PC, not to the picture.
- `calibrate refit`: the model and gain fitted again from the runs the last
  `calibrate --full` stored, with the current fit (no input; prints before and
  after). Then `verify`.
- `calibrate verify [--area A] [--moves N]`: test moves only, changes nothing,
  exit 1 when one is off. Measure again when the target's mouse settings
  change (pointer speed, "Enhance pointer precision", another OS).
- Profiles (JSON, format `ps2-remote-calibration/1`, in `<state>/profiles/`):
  `calibrate save NAME|FILE`, `calibrate load NAME|FILE [--pointer-only]`,
  `calibrate list`, `calibrate show`. `--pointer-only` takes just the pointer
  model (another PC with the same mouse settings) and keeps this picture's
  calibration - `verify` it there.

Remote-PC habits (learnt the hard way):
- **Menus**: `goto`/`at` go via the top-left corner when the last cursor
  position is not trusted (the picture changed after the last shot, e.g. a
  tooltip appeared), which closes an open menu; from the last position they
  move horizontally, then vertically, which may leave the menu. Inside a menu
  use `rel`: horizontally first, then down (or `--y-first`), the way a hand
  would.
- A **background window** may only activate on the first click, without
  pressing the button you aimed at: look at the result before clicking again.
- **Slow programs**: when nothing seems to happen, wait and take a new shot
  instead of clicking again - the second click often lands on the next screen.
- The capture card shows **one monitor**: a window on the remote PC's second
  monitor is invisible; ask the user to move it.

**Dragging and drawing**: `drag X1 Y1 X2 Y2 [X3 Y3 ...] [--button left|right|middle]`
moves to the first point (checked like `at`: this PC - the real cursor within
2 px and every point over the `--expect` program; remote - the cursor seen
there), presses the button, draws straight lines through the other points in
small moves (8-count steps, or `--steady` packets planned with the pointer
model; this PC corrects the end of each line from the real cursor) and
releases the button - also when a step fails (if even
that fails, a WARNING says to send `button left up`). Use it for drawing,
sliders, selections, moving windows; not `goto` with the button held (its fast
corrections overshoot and draw spikes).

`click [left|right|middle [COUNT]]`, `button left down|up` (rarely needed:
`drag` does both). Mouse actions answer 409 until the host has enabled the mouse.

## 6. Typing text: layouts

The target PC's keyboard layout decides which character a key gives: on a
Czech PC the US-mapped firmware `type` turns `y`<->`z`, digits into
`+ěščřžýáíé`, `-` into `=`. `ps2.py type` translates the text with the
profile's `layout` table (`layouts/<name>.json`) into the keys and modifiers
that produce each character there, dead keys included (`ó`, `ť`, `Ů`), and
sends them with `/batch`. `layout = us` uses the firmware's own mapping.

- Characters the layout cannot produce are refused before anything is sent,
  with their position (exit 2). `--dry-run` shows the keystrokes.
- An active Caps Lock is switched off for the text and back on afterwards.
- `--file path` / `--file -` (stdin) for exact text; `-e` turns `\n`, `\t`
  into Enter and Tab (refused when the text looks like a Windows path such as
  `C:\x\tftp`: drop `-e` or double the backslash); `--` ends the options (a
  text that starts with `-`); `--char-delay MS` for hosts or programs that lose
  fast input (§11).
- **The result's `esp`** says what the ESP delivered: `events` against
  `expected` (key make + break), `tx_aborts`, `dropped`. Fewer events or
  dropped ones = `ok: false`, exit 1, the text is incomplete. All delivered and
  still characters missing on the screen = lost behind the ESP (converter,
  host). When the converter is plugged into THIS PC (also with a remote-style
  profile), `esp.host` counts what Windows got from it over Raw Input
  (whatever window has the focus): fewer than `events` = lost in the
  converter or on USB, more = a key stuck and repeated (both `ok: false`);
  equal but text wrong = lost in the program. Firmware 2.3.5+ adds `stalls` / `stall_ms`: the host held the ESP
  back >= 100 ms with keys pending - the PS2-04H does that for ~1 s right
  after it dropped key events, so on a PC without `esp.host` a stall makes
  `ok: false` ("text probably incomplete"); look at the picture. `doctor`
  shows the totals ("host stalls"). `"ok": true` never means "the text is on the screen" - only the
  picture says that.
- `--review` (remote): after typing, every key or click is refused until a
  `screen shot` - use it for command lines, paths and addresses, then read the
  text and `tap return`. 2026-12-30, Windows 10 through the PS2-04H at RSSI
  -86: three times 2-5 characters in a row went missing mid-text
  (`169.254.0.0` -> `1690.0`, also with `--char-delay 60`), each with `"ok":
  true` (before the `esp` field existed); one `route add` was sent with
  `&& tap return` before anyone saw it. Seen again on 2026-12-30 on the
  Windows 11 notebook in XP Paint: `esp` 142 of 142 delivered, yet after
  `Příliš ž` only `uč` came out and the rest was gone; that run took 2.6 s
  instead of 1.8 s. Four repeats with Raw Input counting on the same PC were
  exact (ESP 142 = converter 142 = screen). So the loss is behind the ESP and
  rare; its cause is open. With `esp.host` (same evening, RSSI -59, firmware gap 10 ms) the loss was
  pinned down: in 2 of 3 runs the ESP delivered 142 of 142 events but Windows
  got 139 and 130 from the PS2-04H (`kůň` -> `kůˇ`, `route add` -> `rod`), with
  no resend request from the converter and `tx_aborts` 0. So the converter (or
  its USB side) drops events silently. An event-by-event comparison (8 runs,
  1 lossy) showed how: whole keys (make and break) vanished in a row - 12
  events, `čký ků` - and then Windows got nothing for ~1 s; that run's batch
  took 2.6 s instead of 1.7 s, i.e. the converter also held the ESP back for
  the length of its stall (the firmware's note on the PS2-04H's 1 s stalls).
  A `type` clearly slower than usual is therefore a sign of lost text;
  firmware 2.3.5 counts these stalls (`esp.stalls`). First run with it
  (2026-12-31, RSSI -77): stalls in exactly the 4 bad lines of 6 (0.9-1.8 s),
  none in the 2 good ones. Besides lost keys a stall can leave a key down in
  the converter, which Windows then repeats (`RRRRRRRRRRRRRRRR`, a row of
  `_`): Raw Input got 144-154 events for 142 sent, so `esp.host` differing
  either way is an error. The same 6 lines right after with `kb_gap_ms = 20`
  (RSSI -74): 0 stalls, Raw Input 142 = 142 in every run, all 6 lines exact
  on screen, 3.2 s per line instead of 1.8 s; with 15 ms (RSSI -75) likewise
  0 stalls and 6 of 6 exact at 2.5 s per line, and with 12 ms (RSSI -75) at
  2.1 s per line. A second 10 ms series (RSSI -74) had 1 bad line of 6 (2
  stalls of ~0.9 s; during each a digit typed with Shift repeated 16 times and
  the next keys and the Shift release were lost). Together: 10 ms 5 bad lines
  of 12, 12-20 ms 0 of 18 (p ~ 0.006 that this split is chance); firmware
  2.3.6 (default 12 ms, RSSI -75) then 12 of 12 exact, 0 stalls, 2.1 s per line. On this
  PC/converter keep the gap at 12 ms or more: when `esp.stalls` or a
  `esp.host` mismatch shows up, raise `kb_gap_ms` for that profile.
- `--dead-delay MS` (default off): each dead key (an accent that waits for the
  next key: `ť` = `ˇ` + `t` on a Czech keyboard; the layout table lists them)
  and the key after it wait MS; 60 costs about +0.12 s per such character and
  slows nothing else. The result says how many dead keys were typed (`dead_keys`).
- Speed: every key event keeps the firmware's event gap (default 12 ms since 2.3.6, 10 ms before), plus
  ~2.3 ms for the PS/2 bytes. Strokes in a row with the same modifiers (capitals,
  digits on a Czech keyboard, AltGr symbols) share one press of them, and each
  `/batch` list releases what it pressed. Firmware 2.3.3+ sets the gap with
  `POST /kb/config {"event_gap_ms":N}` (1..100, RAM only: a restart brings 12
  back). Measured on Windows 7 through the PS2-04H converter (2026-12-25, 30 x 153
  chars of Czech text with capitals, carons, digits and symbols = 12060 events,
  each run checked character by character from the picture):

  | gap | ms/event | chars/s | errors |
  |---|---|---|---|
  | 10 | 12.33 | 31.1 | 0 |
  | 9 | 11.32 | 33.8 | 0 |
  | 8 | 10.34 | 37.1 | 0 |
  | 7 | 9.34 | 41.0 | 0 |
  | 6 | 8.35 | 45.9 | 0 |
  | 5 | 8.14 | 47.1 | 0 |
  | 1 | 8.08 | 47.4 | 0 |

  Below ~6 ms the converter sets the pace: it holds the PS/2 clock low until it
  has reported the last event over USB (8 ms polling), the firmware waits for the
  clock, and nothing is lost (`tx_aborts` stayed 0). So the ceiling is ~47 chars/s
  and a gap of 6 ms gets almost all of it: `kb_gap_ms = 6` in `devices.ini`
  sets it for that host only (the ESP keeps the gap in RAM; the skill puts the
  default back after each command). One press per stroke at 10 ms: 24.5
  chars/s. The host matters: on a Windows 11 laptop (2026-12-23, firmware 2.1)
  the same converter lost events closer than 8 ms. Measure on each host and
  converter before lowering the gap there. Check long text from the picture: identical lines must
  render identically.
- Tables: `cz` (Czech QWERTZ, 230 characters) and `us`. Another layout:
  `python $S/make_layout.py <KLID> <name>` on Windows (e.g. `00010405` Czech
  QWERTY, `0000041B` Slovak, `00000407` German).
- Which layout a remote PC uses: its taskbar in a shot, or ask.

Key names for `tap`/`down`/`up`/`hotkey` are US key positions: `a`..`z`,
`0`..`9`, `lctrl`, `lshift`, `lalt`, `lsuper`, `ralt` (= AltGr), `return`,
`escape`, `backspace`, `tab`, `space`, `delete`, `f1`..`f12`, arrows `up`
`down` `left` `right`, `home`, `end`, `pageup`, `pagedown`, punctuation by
position (`minus`, `equals`, `leftbracket`, `semicolon`, `quote`, `comma`,
`period`, `slash`, `backslash`, `backquote`). On a Czech PC `hotkey lctrl+z`
is **Ctrl+Y**; `type --dry-run z` shows the right key (`y`).

## 7. Batches

`batch FILE|-` sends a JSON list of `/batch` steps (`{"act": "mouse_move",
"dx": 8, "dy": 0}`, `kb_tap`, `type`, `hotkey`, `mouse_click`, `mouse_home`,
`delay`, ...; docs/API.md) in chunks of 80, with the same target, lock, focus /
picture and exit-5 handling. Unknown acts are refused. On this PC a batch that
clicks is checked like keys (the focus), because its cursor moves inside it.

**Screens that stay a few seconds (boot menus, BIOS prompts): `react FILE|-`.** Each
`tap` command waits for the picture to settle afterwards (1-3 s), too slow for a 5 s
boot menu. `react` runs a JSON list in one process and sends a key ~0.1 s after the
picture matches:

```json
[{"wait": "menu_first.png", "timeout": 300},
 {"tap": "down"},
 {"wait": "menu_second.png", "timeout": 3, "else": [{"tap": "down"}]},
 {"tap": "return"}]
```

A reference is a crop of an earlier picture (`hdmi_capture.py crop SHOT --rect X,Y,W,H`
keeps its position; else `{"ref": F, "at": [X, Y]}`); pick a part that tells this
screen apart (the highlighted entry, not a countdown). `tolerance` = % of pixels that
may differ (default 1). On a timeout `else` runs and the wait is tried once more;
still nothing -> exit 5, unless `"optional": true`. Steps: `wait`, `tap`, `hotkey`,
`sleep`. Start it **before** the action that leads to the screen (the restart), in the
background, and check the result in the picture afterwards; a second wait on the
expected next screen confirms each key landed. Measured on an HP boot menu with a
5 s countdown: Return 0.6 s after the menu appeared (separate `tap` calls: 3.9 s).

## 8. Checking what arrived (this PC)

- `python $S/bench_mouse.py [count] [dx]` - moves right and back, counts the
  converter's reports in Raw Input (expect `2*count`, net 0).
- `python $S/bench_keys.py --expect pspad.exe "text"` - types and compares
  every key press Windows got from the converter by scan code. "OK" or the
  first mismatch.
- `python $S/bench_cursor.py where|step DX DY|to X Y`.
- `python $S/bench_bootlog.py COM3 8` - resets the ESP over USB serial and
  prints its boot log (settings source, Wi-Fi join time, IP).

They refuse (exit 3) when the converter is not in this PC: their moves would
land on the other PC.

## 9. Firmware update and Wi-Fi settings

- `ota` builds the firmware and uploads it over Wi-Fi (PlatformIO env
  `d1_mini_ota`, ~20 s, back ~6 s later; both PS/2 devices restart and the
  host sees a fresh BAT). `ota FILE` uploads a built image. Bump the version
  in `fw/src/main.cpp`.
- `wifi`, `wifi-scan`, `wifi-set k=v ...` (`ssid`, `password` (`-` prompts),
  `dhcp=1|0`, `ip`, `mask`, `gateway`, `dns`, `bssid`), `wifi-reset`. A
  change is tried for 30 s and stored only if it connects, otherwise the old
  settings return (exit 1 with the reason). Stored settings survive power loss
  and OTA. After a switch to DHCP the new address is unknown: find it in the
  router's DHCP list, then update `host`.
- Changing settings or flashing is the user's call; reading status is yours.

## 10. Exit codes

0 ok - 1 error - 2 usage / unknown character / unknown batch act - 3 refused
(wrong PC, focus, picture changed, cursor not seen; nothing sent) - 4 the ESP
is held by another session (nothing sent) - 5 sent, outcome unknown (§4).

## 11. When something does not work

| symptom | cause / what to do |
|---|---|
| `ping: FAILED` | ESP unpowered (powered from the converter: plugged in?), other IP (router's DHCP list), Wi-Fi lost -> `--serial` with the D1 mini's USB |
| exit 3 "says target = ..." | the converter is not where the profile says: use the other profile (`devices`) |
| exit 3 "picture changed" again and again | something animates in the picture: `--ignore` that region; or someone works there - ask |
| exit 3 "REFUSED: the picture changed away from the cursor ... corner" | the move went via another home corner and something opened there on hover (a widgets panel, a hot corner): close it (Escape, or look at the shot), leave that corner out (`home_corners` in `devices.ini`), repeat |
| exit 3 "cursor not seen" | calibration off (remote window moved: `calibrate`), the target under an ignore region, the remote cursor hidden while typing (move once), or the desktop spans two monitors and the home corner is on the one the picture does not show ("did not show up in the home corner either"): `find`, then `at` (§5) |
| exit 3 "nobody has looked at the picture since" | a command was refused before (or `type --review`): `screen shot`, Read it, then repeat |
| exit 3 "the cursor was moved by someone else" | the place the cursor was last seen at changed before a click: someone uses the mouse (ask), or something under the cursor changed; position again with `at` |
| `type` answers `ok: false`, `esp.missing` | the ESP did not deliver every key event (it lost the host's clock, or its queue overflowed: `dropped`): the text on the screen is incomplete - delete it and type again; `doctor` for the counters |
| characters missing on the screen, `esp` shows all events delivered | lost behind the ESP: the converter or the host (2026-12-30: 2-5 in a row, mid-text, Windows 10, RSSI -86, also with `--char-delay 60`; cause open). Retype; for command lines always `--review` |
| note "the picture is WxH, the calibration was made at ..." | the target changed its resolution or monitor layout: `ignore` regions and `picture_crop` may now cover the wrong place; `calibrate` again if positions are off |
| `at` goes "again from home" every time for one spot | the cursor there is new (normal once), or it changes while it stands (an animated or busy cursor, a tooltip, a highlighted row or a taskbar preview under it): the bracket in `moved` says why the correction gave up (18 of 50 `at` on 2026-12-30, cause not yet checked); `PS2_DEBUG=1` shows the matches; click a calm spot nearby, or `rel` + `click --at` |
| `focus`: "no free title-bar point" | another window covers its title bar (e.g. a maximised VS Code), or the program draws its own title bar: look at the screen, then `at X Y --click left --expect EXE` on a harmless spot |
| `calibrate --full`: "cursor not seen standing still inside the area" | the area is not plain or calm, the cursor changes its shape there, or the remote calibration is off: pick another `--area`, `calibrate` first |
| `calibrate verify` fails, `at` says "corrected" every time | the target's mouse settings changed: `calibrate --full` again |
| clicks from home land more than ~4 px off (same direction each time), `verify` passes | the fast packets' gain is off, which only long moves show (`verify` moves stay inside the area, a move from home crosses the screen): `calibrate --full` again with a larger `--area` (longer side >= 700 px), so that the 127/64-count legs cover more travel |
| remote test of this PC through its own picture: steps refused, "picture changed" | something on this PC keeps changing (a chat or terminal streaming output, a clock): `--ignore` that region (or set `ignore` in the profile) |
| `calibrate`: "cannot tell the cursor apart" | something else changed at the cursor's size (a clock, a status bar showing the cursor coordinates, a spinner): `--ignore` it, or `calibrate set` |
| exit 5 | weak Wi-Fi; Read a fresh shot, do not repeat keys/clicks; consider `--serial` |
| `doctor`: no host bytes on a port | host/converter not powered or not plugged in, or CLK/DATA swapped: `probe 20000` while plugging in (docs/wiring.md) |
| API says ok, nothing happens | the converter's USB is not in the PC you look at; `doctor --active` / `bench_mouse.py` show 0 reports here |
| keys missing with a converter | converters with an 8 ms USB interval drop events closer than that; the firmware keeps 12 ms (`event_gap_ms`, 10 ms before 2.3.6) |
| wrong characters | wrong `layout` for that PC, or it switched layout (Alt+Shift); `--dry-run` |
| text garbled in one program only, ESP log clean (`sent` all, 0 dropped) | that program cannot keep up with fast input. Seen once in the Windows 11 Paint text tool (2026-12-24, firmware 2.3.2, default 10 ms gap): from the first dead-key character (`ť` = `ˇ` + `t`) on, a row of `ˇ`, lost letters and 16 `?` instead of `?!@#`; the same text with `--char-delay 60` came out exact. Not reproduced on 2026-12-26 (firmware 2.3.4, 9 runs without any pause, with and without the live picture running, Paint 11.2609): If it happens: try `--dead-delay 60` first (slows only the dead-key characters, §6), else `--char-delay 60`, and check the result in the picture; leave the profile's `kb_gap_ms` alone, it slows every program |
| mouse 409 | host has not enabled the mouse yet |
| `screen start` fails (video) | the card is busy (OBS, a browser, a leftover ffmpeg): `hdmi_capture.py live status` and its `live.log` |
| "no picture: the card shows ..." / "live frame is WxH now" (video) | the source changed its mode (resolution switch, full-screen program, the remote PC rebooting): the live capture restarts and gives no picture for ~5 s, then maybe another size. Wait, `screen shot`; if the size stays different, fix `picture_crop` and `calibrate` again. After an input the same shows as `picture_problem` - the input **was sent**, do not repeat it |
| "no picture: the card shows muted, no signal" that does not go away | the target turned its display off after idling (power saving): no signal reaches the card. Keys and clicks stay refused (they need a picture), a plain move does not: `move 60 40` then `move -60 -40` wakes it (it says "note: no picture before this input"; 2 counts were not enough on Windows 7). The picture is back within ~3 s; then `screen shot` and look before anything else |
| keys do nothing before the OS (a legacy boot loader such as GRUB 0.97, DOS) although Windows takes them | such programs read the keyboard through the BIOS's legacy USB keyboard emulation, and with it switched off (HP: "USB legacy support") or not serving the converter the keys get lost after the converter - the ESP sends them (`sent_bytes`) and the converter takes them. The firmware's own screens (setup, boot menus) have their own USB support and may still work. Seen on an HP notebook (2026-12-25/26, PS2-04H, "USB legacy support" ON): its BIOS setup, startup menu and Express Boot menu take every key, but its GRUB 0.97 graphical menu takes only a few, late and unpredictably (an arrow showed up only after a later key; Ctrl+Alt+Del restarted the PC a minute later, on another key; holding, alternating keys or filler keys did not make it reliable), so never send Return there - the entry it starts may not be the one highlighted. A plain USB keyboard works in the same GRUB menu, so it is this converter under the BIOS's emulation, not the emulation as such: another converter may behave differently. The mouse in that BIOS setup showed why: an X move moved the pointer **vertically** (x1.56), a Y move did nothing, moves arrived late, and stale packets later acted as a click (it opened "Update System BIOS" and switched a tab) - the BIOS reads the converter's reports with the bytes shifted by one. The PS2-04H's HID descriptors (read 2026-12-26) explain it: its mouse interface claims boot protocol (class 3/1/2) but carries three collections (mouse ID 1, system control ID 2, consumer ID 3), so its mouse report is `01 buttons X Y wheel`; a BIOS that parses it as a boot report reads the ID as buttons (left held = the stray clicks), the buttons byte as X and X as Y. Its keyboard interface has no report ID (plain 8-byte boot report), so the GRUB key loss has another cause (not found). **Never use the mouse in such firmware screens; use keys, one at a time, checking the selection in the picture before Return, and leave with "ignore changes".** To reach an HP startup menu: tap Escape every 0.4 s from the moment the picture drops at the restart until the menu shows (`hdmi_capture.py source-mode --wait no-signal`, then `wait-match`); one Escape on a later screen is too late. Know the target's boot path before restarting it through a converter (its setup / boot-menu keys - HP: F10 / Esc / F9, others Del / F2 / F12 - and every prompt that waits for a key); for legacy boot loaders connect the ESP to the PC's own PS/2 port |
| the ESP restarted on its own (short uptime in `doctor`, the keyboard gap back at its default) | `doctor` says why (`last start`, firmware 2.3.4+; `/status` `reset`): `Power On` = its supply dropped (the converter's USB port: a sleeping or rebooting PC), `Hardware/Software Watchdog` or `Exception` = a firmware crash (with `epc1`: look it up with addr2line in the .elf, see docs/API.md), `Software/System restart` = after an OTA update |
| window source: "does not render off-screen" | that program gives black to PrintWindow: bring it to the front, or use `screen` |
| `uptime_s` small although nobody flashed | the ESP lost power (converter replugged) - normal; `wifi.config` should still be `stored` |
| Wi-Fi joins slowly (>10 s) | firmware before 2.3.1 (radio left asleep); update |
| ESP associates but gets no IP | that AP passes no data to it (seen with an ISP router's built-in AP): pin a working AP with `wifi-set bssid=...` |

## 12. Devices and state

`devices.ini` (yours, not versioned; start from `devices.example.ini`, or set
`$PS2_DEVICES_INI`) keys: `host`, `serial`, `project` (default: the repository
around the skill), `token_file` (default: its `fw/src/config.h`; `$PS2_TOKEN`
overrides - never print the token), `target`
(`this-pc` / `remote` / `auto`), `layout`, `converter_vid`, `picture_source`
(§3a), `picture_size` (video capture mode), `home_corners` (remote: the home
corners moves may start from, default `all`; §5), `pixel_exact` (remote: the
picture is the whole screen at 1:1 - `auto`/`yes`/`no`; §5), `picture_fps` (video: live frames
per second, 0.5..10, default 3; 10 answers ~0.25 s sooner per input for about
one CPU core instead of a third), `picture_crop` (x,y,w,h of the
target's picture in the source's frame), `ignore` (regions left out of
picture comparisons) and `kb_gap_ms` (this host's gap between keyboard events,
1..100 ms, firmware 2.3.3+; set before each keyboard command and put back to
the firmware's default afterwards; §type, Speed). Several profiles may point at one ESP (one lock covers
them).

State shared by every copy of the skill: `%LOCALAPPDATA%\ps2-remote`
(`$PS2_STATE_DIR` overrides): `lock-*.json`, `cal-<profile>.json`,
`shot-<profile>.png`, `cursor-<profile>.json` (where the remote cursor was
left and last seen), `look-<profile>.json` (keys and clicks wait for a
`screen shot`), `ignore-<profile>.json` (`ignore add` regions), `tips-<profile>.json` (learnt cursor templates and the
sightings of the self-calibration), `profiles/<name>.json` (saved calibrations), `video-live.json` (which live picture `screen start`
started; the frames themselves belong to hdmi-capture). The lock owner is `$PS2_OWNER`, else the
Claude Code session id.

Offline test after changing the scripts (no ESP, no card, no input to any PC; needs Pillow; ~1-2 min):
`python -I tests/sim_test.py` from the skill folder - it drives `goto` / `at` / the calibration against a
simulated remote PC (pointer ballistics, cursor shapes, picture scaling) and ends with `all passed` (exit 0)
or the failed checks (exit 1). An optional argument is the state folder it uses; that folder is emptied first.

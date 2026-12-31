# SPDX-License-Identifier: GPL-3.0-or-later
"""ps2-remote: drive a PC's keyboard and mouse through an ESP8266 PS/2 emulator.

usage: ps2.py [-d DEVICE] [--serial] [safety options] <command> [args]

Look (no input sent):
  devices | doctor [--active] | fg | status | ping | wifi | wifi-scan | help
  screen start|stop|status        picture of the target (remote checks need it; see --picture)
  screen shot [--crop X,Y,W,H] [--scale F] [--out FILE]   save and look at the picture (also a zoomed part);
                                           clears the "look first" block a refusal or type --review set
  ignore add X,Y,W,H [--ttl MIN] | list | clear   regions left out of the checks for a while (unlock ends them)
Input (holds the ESP for this session for 10 min, see lock):
  type [--layout L] [--file F|-] [-e] [--char-delay MS] [--dead-delay MS] [--review] [--dry-run] [--] TEXT...
                                           result "esp": events delivered vs expected (ok false if short),
                                           "host": what Windows got (converter in this PC, Raw Input);
                                           --review: next key/click refused until `screen shot`
  tap KEY | down KEY | up KEY | hotkey a+b+c
  move DX DY [WHEEL] | home [CORNER]       raw counts (acceleration applies)
  goto X Y                                 cursor to picture pixel X,Y (this PC: a straight line from the
                                           real cursor; remote: planned with the calibration, from the
                                           last position or home)
  rel DX DY [--y-first]                    relative move in picture pixels, small steps (menus); says
                                           where the cursor ended ("cursor")
  find                                     remote: a short move, the cursor found in the picture and kept
                                           (goto/at start there; no home corner needed - another monitor);
                                           a cursor shape not learnt yet: ok false (its tip is unknown)
  at X Y [--click left|right|double|none]  goto, check the cursor is there (remote: a cursor that
                                           stopped near X,Y is moved onto it), then click
  drag X1 Y1 X2 Y2 [X3 Y3 ...] [--button B] button down at the first point, straight lines through
                                           the others, button up (drawing, sliders, windows)
  click [BUTTON [COUNT]] [--at X Y] | button BUTTON down|up   --at: only if the cursor stands there
  batch FILE|-                             /batch steps (JSON list), sent in chunks of 80
  react FILE|-                             remote: wait for reference images, then keys, in one
                                           process without settling waits (boot menus); JSON list of
                                           {"wait": REF|[REF..], "timeout", "tolerance", "else", "optional"},
                                           {"tap": K}, {"hotkey": "a+b"}, {"sleep": S}; exit 5 = not seen
  focus PROGRAM.exe [--dry-run]            click a window's title bar of THIS PC (checked first)
  calibrate | calibrate set OX OY X Y [CX CY]  remote: picture pixels per count, home position
  calibrate --full [--area x,y,w,h] [--save NAME]   also measure the target's pointer acceleration
                                           (remote: --area = an empty, still region of the picture)
  calibrate verify [--area A] [--moves N]  test moves against the calibration, no change
  calibrate refit                          fit the runs of the last --full again (no input)
  calibrate show | list | save NAME|FILE | load NAME|FILE [--pointer-only]   calibration profiles
Maintenance: ota [FILE] | wifi-set k=v... | wifi-reset | probe [MS] | lock [--ttl MIN] [--note T] | unlock [--force]

Move modes (goto, at, drag; remote needs `calibrate --full`, else 8-count steps x then y):
  --fast (goto/at default) | --natural (human-like: ~0.3-0.8 s, bell-shaped speed, slight arc) |
  --steady (8-count packets on the line; drag default) | --axis (old: x first, then y)
  --precise         remote at: the tip exactly on the pixel (default: within 1 px; drag starts exactly)
  --tolerance N     remote at / click --at: the tip within N px (big targets)

Safety options:
  --expect EXE      this PC: program that must have the focus (keys) or be under the cursor (clicks)
  --wait-focus S    wait up to S s for the user to bring --expect to the front
  --force           remote: act although the picture changed since the last shot
  --ignore x,y,w,h  extra picture region to leave out of comparisons (repeatable)
  --no-guard        skip focus/picture checks - only when the user says so
  --ignore-target   act although devices.ini `target` contradicts where the converter is
  --picture SPEC    picture source instead of the profile's picture_source: video[:CARD], screen,
                    window:PROGRAM.exe|TITLE, file:PATH, cmd:COMMAND, url:URL (scripts/screen.py)

Exit: 0 ok, 1 error, 2 usage, 3 refused (focus, wrong PC, picture), 4 ESP held by another
session, 5 sent but the outcome is unknown (connection lost: do NOT repeat clicks or keys).
"""
import json
import math
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import layout  # noqa: E402
import ps2common as pc  # noqa: E402
from ps2common import GuardError, LockError, SkillError  # noqa: E402

UNKNOWN_EXIT = 5
STEP = 8          # counts per mouse_move step: small steps keep Windows acceleration out (~1 px/count)
FAST_STEP = 64    # used instead when calibration finds no acceleration (8x faster goto)
CHUNK = 80        # /batch steps per request (150-step batches lost their answer once on weak Wi-Fi)
HOME = [{"act": "mouse_home", "corner": "top_left"}, {"act": "delay", "ms": 200}]
CAL_P1, CAL_P2 = (160, 120), (560, 420)  # calibration points, counts from home (fit 640x480)
CAL_P3 = (360, 270)  # extra point when the cursor looked different at P1 and P2
KEY_ACTS = {"kb_down", "kb_up", "kb_tap", "type", "hotkey", "raw"}
CLICK_ACTS = {"mouse_click"}
MOVE_ACTS = {"mouse_move", "mouse_home", "delay"}
PASSTHROUGH = {"status", "ping", "help", "keys", "probe", "wifi", "wifi-scan"}


class Unknown(SkillError):
    pass


def pc_rects(text):
    import screen
    return screen.parse_rects(text)


class Ctx:
    def __init__(self, dev, args, opts):
        self.dev, self.args = dev, args
        self.serial = opts["serial"]
        self.expect = opts["expect"]
        self.wait_s = opts["wait_s"]
        self.no_guard = opts["no_guard"]
        self.force = opts["force"]
        self.ignore_target = opts["ignore_target"]
        self.ignore = pc_rects(dev.ignore) + [r for t in opts["ignore"] for r in pc_rects(t)] \
            + [r for t, _ in pc.load_ignore(dev) for r in pc_rects(t)]
        self.tolerance = opts.get("tolerance")  # remote at / click --at: px instead of TIP_TOL
        self.picture_spec = opts["picture"]
        self.mode = opts.get("mode")  # pointer move: None (fast with a pointer model), natural, steady, axis
        self.precise = opts.get("precise", False)  # remote at/drag: the tip exactly on the pixel
        self._p = None
        self._pic = None
        self.gap_restore = None  # kb_gap(): the firmware's default gap, put back by close()

    @property
    def pic(self):
        if self._pic is None:
            import screen
            self._pic = screen.picture(self.dev, self.picture_spec)
        return self._pic

    @property
    def p(self):
        if self._p is None:
            self._p = pc.connect(self.dev, self.serial, timeout=60)
        return self._p

    def close(self):
        if self._p is not None:
            if self.gap_restore is not None:
                try:
                    self._p.kb_config(self.gap_restore)
                except Exception as e:  # noqa: BLE001 - the input itself is done
                    print(f"note: keyboard gap not put back to {self.gap_restore} ms ({e})", file=sys.stderr)
            self._p.close()

    @property
    def remote(self):
        return not self.dev.this_pc

    @property
    def bounds(self):
        """The target's screen as (x0, y0, x1, y1) in the pixels moves are planned in: this PC's
        virtual screen, or the remote picture (home corner .. its size); None if not known."""
        if not hasattr(self, "_bounds"):
            self._bounds = None
            if not self.remote:
                self._bounds = pc.virtual_screen()
            else:
                import screen
                shot, cal = screen.last_shot(self.dev), pc.load_cal(self.dev)
                if shot is not None:
                    o = (cal or {}).get("origin") or (0, 0)
                    self._bounds = (o[0], o[1], shot.size[0], shot.size[1])
        return self._bounds


def pop_opt(args, name, has_value=True):
    if name not in args:
        return None
    i = args.index(name)
    if has_value:
        if i + 1 >= len(args):
            raise SkillError(f"{name} needs a value")
        val = args[i + 1]
        del args[i:i + 2]
        return val
    del args[i]
    return True


def out(obj):
    print(json.dumps(obj, ensure_ascii=False))


# ---- the checks every input goes through ---------------------------------------------

def begin_input(ctx, keys=False, click=False, cursor_check=None):
    """Wrong PC -> refuse; another session -> refuse; then focus (this PC) or
    picture (remote) for keys and clicks. Returns the frame seen before, if any.
    cursor_check (default: click): a click where the cursor stands - refuse when it was moved."""
    ctx.dev.check_target(ctx.ignore_target)
    pc.take_lock(ctx.dev)
    if not (keys or click) or ctx.no_guard:
        before = live_frame_or_none(ctx)
    elif not ctx.remote:
        if keys:
            pc.guard(ctx.dev, ctx.expect, what="keyboard input", wait_s=ctx.wait_s)
        if click:
            check_under_cursor(ctx)
        before = None
    else:
        look = pc.pending_look(ctx.dev)
        if look and not ctx.force:
            raise GuardError(f"REFUSED: {look['why']} - nobody has looked at the picture since. Run `screen "
                             "shot`, look at it, then repeat (--force only after checking the screen another way)")
        before = picture_guard(ctx, click=click if cursor_check is None else cursor_check)
    if keys:
        kb_gap(ctx)
    return before


def kb_gap(ctx):
    """devices.ini kb_gap_ms: this host's gap between keyboard events, set once the checks
    passed and put back to the firmware's default when the command ends (Ctx.close) - the
    ESP keeps it in RAM, and another profile on the same ESP must not inherit it."""
    gap = ctx.dev.kb_gap_ms
    if gap is None or ctx.gap_restore is not None:
        return
    set_gap = getattr(ctx.p, "kb_config", None)
    if set_gap is None:
        print(f"note: kb_gap_ms {gap} not set: the project's client is older than kb_config", file=sys.stderr)
        return
    try:
        r = set_gap(gap)
    except Exception as e:  # noqa: BLE001 - firmware before 2.3.3: HTTP 404
        print(f"note: kb_gap_ms {gap} not set ({e}); needs firmware 2.3.3+ - the firmware's own gap is used",
              file=sys.stderr)
        return
    ctx.gap_restore = r.get("default_ms")


def live_frame_or_none(ctx):
    """Frame before an input that needs no picture (a move, a home). No picture now (the
    target's display asleep, a mode change) -> None: the input still goes out - a move is
    what wakes a display that power saving turned off."""
    if not ctx.remote or not ctx.pic.available():
        return None
    try:
        return ctx.pic.fresh()
    except SkillError as e:
        print(f"note: no picture before this input ({e}); sending it without the picture check",
              file=sys.stderr)
        return None


CURSOR_MOVED_R = 14  # px around the cursor's last known hotspot: a change there before a click = moved


def picture_guard(ctx, click=False):
    """Remote: the picture must still be the one last shown (shot-<profile>.png). A click also
    refuses when the place the cursor was last known at changed (someone moved the mouse)."""
    import screen
    why = ctx.pic.check()
    if why:
        raise GuardError(f"remote input needs a picture of the target ({ctx.pic.spec}): {why}. Then "
                         "`screen shot` and look at it (or --no-guard after checking the screen another way)")
    ref = screen.last_shot(ctx.dev)
    cur = ctx.pic.fresh()
    if ref is None:
        screen.save_shot(ctx.dev, cur)
        raise GuardError(f"no picture seen yet: look at {screen.shot_path(ctx.dev)} first, then repeat")
    size_note(ctx, cur)
    bx = screen.boxes(ref, cur, ctx.ignore)
    area = sum((b[2] - b[0]) * (b[3] - b[1]) for b in bx)
    if (len(bx) > 4 or area > 2500) and not ctx.force:
        screen.save_shot(ctx.dev, cur)
        raise GuardError(f"REFUSED: the picture changed since the last look ({len(bx)} regions {bx[:6]}). "
                         f"Look at {screen.shot_path(ctx.dev)} again; --force or --ignore x,y,w,h if the change "
                         "does not matter (a clock, a title bar; `ignore add` keeps one for the task).")
    if click and bx and not ctx.force:
        hot = last_hot(ctx)
        r = CURSOR_MOVED_R
        hit = [b for b in screen.cursor_like(bx) if hot and b[0] - r <= hot[0] <= b[2] + r and b[1] - r <= hot[1] <= b[3] + r]
        if hit:
            pc.forget_cursor(ctx.dev)
            screen.save_shot(ctx.dev, cur)
            raise GuardError(f"REFUSED: the picture changed where the cursor was ({round(hot[0])},{round(hot[1])}: "
                             f"{hit[:2]}) - the cursor was moved by someone else, or something under it changed. "
                             f"Nothing was clicked; look at {screen.shot_path(ctx.dev)} and position it again (`at`).")
    return cur


def last_hot(ctx):
    """Remote: where the cursor's hotspot was last seen (picture px), or None."""
    cal = pc.load_cal(ctx.dev)
    st = pc.load_cursor_state(ctx.dev, cal) if cal else None
    return tuple(st["hot"]) if st and st.get("hot") else None


_size_noted = set()


def size_note(ctx, frame):
    """Once per command: the picture's size differs from the calibration's (the target changed its
    resolution or a monitor was added): ignore regions and the calibration may be off."""
    cal = pc.load_cal(ctx.dev)
    size = tuple(cal.get("size") or ()) if cal else ()
    if size and tuple(frame.size) != size and ctx.dev.name not in _size_noted:
        _size_noted.add(ctx.dev.name)
        print(f"note: the picture is {frame.size[0]}x{frame.size[1]}, the calibration was made at {size[0]}x{size[1]}"
              " - the target's resolution or layout changed? Check `ignore` regions and picture_crop; "
              "`calibrate` again if positions are off", file=sys.stderr)


def check_under_cursor(ctx):
    """This PC: a click lands on the window under the cursor - it must be --expect's."""
    if not ctx.expect:
        raise GuardError(f"{ctx.dev.name} drives THIS PC: a click needs --expect <program.exe> "
                         "(the program whose window must be under the cursor)")
    import focus
    x, y = focus.cursor_pos()
    owner = focus.owner_at(x, y)
    if owner != pc.norm_exe(ctx.expect):
        raise GuardError(f"ABORT: under the cursor ({x},{y}) is {owner or 'nothing'}, not {ctx.expect}. "
                         "Nothing was sent.")


def events(p, st=None):
    st = p.status() if st is None else st
    return {k: st.get(k, {}).get("port", {}).get("stats", {}).get("events", 0) for k in ("keyboard", "mouse")}


def send(ctx, fn, retry_safe=False, before=None):
    """Run fn(p). Not sent -> one retry (nothing ran). Answer lost -> retry only
    `retry_safe` sequences (they start with mouse_home); else report what the
    event counters say and stop with exit 5."""
    mod = pc.client_module(ctx.dev)
    if before is None and not retry_safe:
        before = events(ctx.p)
    tries = 3 if retry_safe else 1
    for attempt in range(tries + 1):
        try:
            return fn(ctx.p)
        except mod.Ps2NotSent as e:
            if attempt >= tries:
                raise SkillError(f"not sent: {e}")
            time.sleep(1.0)
        except mod.Ps2Unknown as e:
            if retry_safe and attempt < tries - 1:
                print(f"answer lost, repeating the sequence from mouse_home ({e})", file=sys.stderr)
                time.sleep(1.5)
                continue
            time.sleep(1.5)
            try:
                after = events(ctx.p)
                delta = {k: after[k] - before[k] for k in after} if before else after
                msg = f"delivered since the command: {delta} events"
            except Exception as e2:  # noqa: BLE001
                msg = f"status not readable either ({e2})"
            raise Unknown(f"OUTCOME UNKNOWN: {e}. {msg}. Look at the screen; do not repeat clicks or keys "
                          "blindly.")


def after_input(ctx, before, result, limit_s=3.0, need=1, hook=None):
    """Remote with live picture: wait until it settles, save shot.png, say what changed.
    hook(cur, result): look at the settled picture before it is saved (may set result["ok"])."""
    if ctx.remote and before is not None:
        import screen
        try:
            cur = screen.wait_stable(ctx.pic, before, ctx.ignore, limit_s, need)
        except SkillError as e:  # the input was sent; only the picture afterwards is missing
            result["picture_problem"] = f"{e}; grab a new reference (`screen shot`) before the next input"
            out(result)
            return 0
        result["changed"] = screen.boxes(before, cur, ctx.ignore)[:10]
        if hook:
            hook(cur, result)
        result["picture"] = screen.save_shot(ctx.dev, cur)
        result = dict(sorted(result.items(), key=lambda kv: kv[0] == "changed"))  # changed last
    out(result)
    return 0 if result.get("ok", True) else 1


def _no_change_hook(ctx):
    """goto without a check: nothing changed in the picture -> the cursor is not where planned."""
    def hook(_cur, result):
        if not result["changed"]:
            pc.forget_cursor(ctx.dev)
            result["ok"] = False
            result["note"] = ("the cursor did not show up in the picture (it is on a monitor the picture does not "
                              "show, or the display is asleep?); its place is unknown - `find`, or `at` to check")
    return hook


# ---- mouse positioning ------------------------------------------------------------------

def steps(n, axis, step=STEP):
    """n counts along one axis in equal moves of at most `step` counts (equal moves keep the
    pointer speed - and so an accelerating target's gain - the same for all of them)."""
    k = -(-abs(n) // step)
    s, done = [], 0
    for i in range(1, k + 1):
        to = round(n * i / k)
        v, done = to - done, to
        s.append({"act": "mouse_move", "dx": v if axis == "x" else 0, "dy": v if axis == "y" else 0})
    return s


def line_steps(dx, dy, step=STEP):
    """A straight line of dx,dy counts in equal moves about `step` counts long (drag, drawing).
    About, not at most: with pointer acceleration the gain depends on the length of each move
    (6.5-count moves went 0.93 px/count, 8-count ones ~1.0), and the calibration used `step`."""
    k = max(1, round(math.hypot(dx, dy) / step)) if dx or dy else 0
    s, px, py = [], 0, 0
    for i in range(1, k + 1):
        x, y = round(dx * i / k), round(dy * i / k)
        s.append({"act": "mouse_move", "dx": x - px, "dy": y - py})
        px, py = x, y
    return s


def run_batch(p, st):
    done = 0
    for i in range(0, len(st), CHUNK):
        r = p.batch(st[i:i + CHUNK])
        done += r.get("executed", 0)
        if not r.get("ok", True):
            raise SkillError(f"batch stopped at step {i + r.get('failed_step', 0)}: {r.get('error')}")
    return {"ok": True, "executed": done}


def run_chunks(p, chunks):
    """Send /batch lists as they are (layout.batches made each one release its modifiers); when
    one stops half-way, release the modifiers it may have left down."""
    done = 0
    for i, ch in enumerate(chunks):
        r = p.batch(ch)
        done += r.get("executed", 0)
        if not r.get("ok", True):
            held = {s["key"] for s in ch if s.get("act") == "kb_down"}
            if held:
                try:
                    p.batch([{"act": "kb_up", "key": k} for k in sorted(held)])
                except Exception:  # best effort: the error below is what matters
                    pass
            raise SkillError(f"batch {i + 1} of {len(chunks)} stopped at step {r.get('failed_step', 0)}: "
                             f"{r.get('error')}")
    return {"ok": True, "executed": done}


def need_cal(ctx):
    cal = pc.load_cal(ctx.dev)
    if not cal:
        raise SkillError(f"{ctx.dev.name}: no mouse calibration yet: `ps2.py -d {ctx.dev.name} calibrate` "
                         "(needs a picture of the target)")
    if cal.get("source") and cal["source"] != ctx.pic.spec:
        print(f"note: calibration was made with picture source {cal['source']}, now {ctx.pic.spec}: "
              "fine if both show the target at the same place and scale, else `calibrate`", file=sys.stderr)
    if ctx.remote:
        try:
            refit(ctx, cal)  # what the sightings taught, for the moves of this run
        except (ValueError, KeyError, TypeError, IndexError) as e:
            print(f"note: self-calibration not used ({e}); `tips-{ctx.dev.name}.json` in the state folder "
                  "can be deleted (the cursors are then learnt again)", file=sys.stderr)
    return cal


def target_counts(cal, x, y):
    """Picture pixel x,y as counts from home (the top-left corner) with the calibration."""
    nx = round((x - cal["origin"][0]) / cal["gx"])
    ny = round((y - cal["origin"][1]) / cal["gy"])
    if nx < 0 or ny < 0:
        raise SkillError(f"{x},{y} lies left of / above the home position {cal['origin']}")
    return nx, ny


_MODELS = {}


def pointer_model(cal):
    """The target's pointer model from `calibrate --full`, or None."""
    ptr = (cal or {}).get("pointer")
    if not ptr:
        return None
    key = json.dumps(ptr, sort_keys=True)
    if key not in _MODELS:
        import ballistics
        _MODELS[key] = ballistics.Model(ptr)
    return _MODELS[key]


def _plan_counts(cal, model, rx, ry, mode, side, line):
    if model is not None and mode != "axis":
        import ballistics
        return ballistics.plan(model, rx, ry, mode or ("steady" if line else "fast"), side=side)[0]
    step = int(cal.get("step") or STEP)
    if line:
        return line_steps(round(rx), round(ry), step)
    return steps(round(rx), "x", step) + steps(round(ry), "y", step)


def plan_px(cal, start, end, mode=None, bounds=None, turn=None, line=False, short=0.0, rev_aim=None):
    """Packets that take the hotspot from picture px `start` to `end`. With a pointer model:
    planned for the target (mode fast - the default -, natural or steady; a straight line; a
    natural arc bulges to the side that stays inside `bounds`); without one, or with mode axis:
    8-count steps (64 without acceleration), x first, then y (line: a straight line in such
    steps). What the self-calibration learnt is applied: the gain corrections for slow and fast
    packets, and a move that turns back against the motion `turn` (+-1 per axis) is aimed `hys`
    px further (it loses that much; rev_aim: px to use instead). short: px to stop short on each
    axis that moves more than 2 px. Returns (moves, predicted output [[slow], [fast]])."""
    import selfcal
    fit = cal.get("_fit") or {}
    k = fit.get("k") or [[1.0, 1.0], [1.0, 1.0]]
    hys = fit.get("hys") or [0.0, 0.0]
    want = [end[0] - start[0], end[1] - start[1]]
    for a in (0, 1):
        sign = 1 if want[a] > 0 else -1
        if short and abs(want[a]) > 2:
            want[a] -= sign * short
        if turn and turn[a] and abs(want[a]) >= 0.5 and sign != (1 if turn[a] > 0 else -1):
            want[a] += sign * (hys[a] if rev_aim is None else rev_aim)
    g = (cal["gx"], cal["gy"])
    model = pointer_model(cal)
    side = 1
    if model is not None and mode != "axis":
        import ballistics
        side = ballistics.arc_side(start, end, bounds)
    keff = [k[0][0], k[1][0]]
    for _ in range(2):  # the share of fast packets decides which correction applies
        moves = _plan_counts(cal, model, want[0] / (g[0] * keff[0]), want[1] / (g[1] * keff[1]), mode, side, line)
        sp = selfcal.split_output(model, moves)
        for a in (0, 1):
            tot = sp[0][a] + sp[1][a]
            keff[a] = (k[a][0] * sp[0][a] + k[a][1] * sp[1][a]) / tot if abs(tot) > 1e-9 else k[a][0]
    return moves, sp


def path_from(cal, start, end, mode=None, bounds=None):
    """Moves from reference counts `start` to `end` (plan_px())."""
    return plan_px(cal, counts_px(cal, start), counts_px(cal, end), mode, bounds)[0]


def counts_px(cal, c):
    return cal["origin"][0] + c[0] * cal["gx"], cal["origin"][1] + c[1] * cal["gy"]


def known_state(ctx, cal, cur):
    """Remote: where the cursor was left (pc.load_cursor_state()) - only if the picture shows
    nothing changed since the shot taken after it (else someone may have moved the mouse)."""
    import screen
    st = pc.load_cursor_state(ctx.dev, cal)
    if st is None or cur is None:
        return None
    ref = screen.last_shot(ctx.dev)
    if ref is None or screen.boxes(ref, cur, ctx.ignore):
        return None
    return st


def known_cursor(ctx, cal, cur):
    """Remote: the cursor's counts from the last positioning, if still valid (known_state())."""
    st = known_state(ctx, cal, cur)
    return tuple(st["counts"]) if st else None


def wait_cursor(ctx, before, x, y, timeout=2.5, near_r=60, exclude=None, since=None):
    """Remote: frames until a change against `before` lies within 8 px of x,y (the cursor
    arrived there). Returns (frame, box, near): box None when it did not show up in time; near =
    a cursor-sized change within near_r px that stayed put (it stopped close by), else None.
    `exclude`: where the cursor came from (its old place shows as a change too). since: when the
    move was sent - no frame older than that plus the source's lag counts (a capture card's frame
    shows the screen of ~0.5 s ago: after a 1 px correction it still shows the cursor where it was,
    and that frame passes every other test)."""
    import screen
    start, last_near, last_hit = time.time(), None, None
    after = since + getattr(ctx.pic, "lag_s", 0.0) if since is not None else None
    while True:
        cur = ctx.pic.fresh(after=after) if after is not None else ctx.pic.fresh()
        after = None
        bx = screen.boxes(before, cur, ctx.ignore)
        hit = [b for b in bx if b[0] - 8 <= x <= b[2] + 8 and b[1] - 8 <= y <= b[3] + 8]
        if hit:
            # a frame may show the screen of a moment ago (a capture card lags ~0.5 s), the cursor
            # still on its way in: it has arrived when two frames in a row show it in one place
            if (last_hit and all(abs(p - q) <= 1 for p, q in zip(hit[0], last_hit))) \
                    or time.time() - start > timeout:
                return cur, hit[0], None
            last_hit = hit[0]
            continue
        last_hit = None
        near = None
        if near_r:
            cand = [b for b in screen.cursor_like(bx) if math.hypot(b[0] - x, b[1] - y) <= near_r
                    and not (exclude and b[0] - 8 <= exclude[0] <= b[2] + 8 and b[1] - 8 <= exclude[1] <= b[3] + 8)]
            near = min(cand, key=lambda b: math.hypot(b[0] - x, b[1] - y)) if cand else None
            if near and near == last_near and time.time() - start > 0.8:
                return cur, None, near
        last_near = near
        if time.time() - start > timeout:
            return cur, None, near
        if not ctx.pic.live:
            time.sleep(0.1)


# ---- the cursor's tip and the self-calibration ----------------------------------------------
# A picture shows the cursor, not where in it the pointer is (its hotspot: the tip of an arrow or
# a pencil, the middle of a cross or an I-beam, anywhere in a custom cursor). Each cursor is learnt
# as a template - its pixels around the hotspot - where the hotspot is known without the picture:
# in the home corner (exact) or after a move from home at reference speed. A template is found
# again on any background (screen.match_cursor()); two templates found on one cursor are one
# cursor first seen on two backgrounds, and are merged. Every sighting after a move with a known
# start is kept, and selfcal.solve() fits them all at once: the templates' hotspots, corrections
# of the calibration's gain for slow and fast packets, what a move loses when it turns back, and
# where moves from each home corner start. So every `at` calibrates the target a little further.

TIP_TOL = 1       # px: how close an `at` puts the tip's pixel (when the cursor is known); 0 = --precise
AIM_SHORT = 0.5   # px: with --precise a move aims this much short on each axis, so that a miss is
                  # mostly short and its correction goes on in the same direction (a correction that
                  # turns back is the unsure one); without it the aim is exact (no bias in what passes).
                  # Not on a pointer measured without a turn-back loss: there an exact aim lands.
REV_AIM = 0.8     # px: a small correction that turns back aims this much further: it loses the
                  # remainder of the motion before it (0..1 px), the fit's hys is only its mean
TIP_FIX_MAX = 12  # px: a bigger correction means a mistaken cursor or a far-off model: home instead
TIPS_MAX = 40     # templates kept per device (the least recently used go)
TPL_MAX_PX = 2500  # a template stops growing here
HOME_ERR = 0.5    # px: the hotspot after HOME is the home corner
CORNER_SD_MAX = 3.5    # px: another home corner is used once the fit knows its place this well
CORNER_GAIN = 0.8      # ... and when it is nearer than this share of the top-left corner's distance
ELSEWHERE_PX2 = 20000  # a change this big away from the cursor's way: something opened (hot corner?)
ELSEWHERE_NEAR_PX2 = 120000  # ... or this big even where the cursor went (a panel over the target)


def tip_tol(ctx):
    if getattr(ctx, "tolerance", None) is not None:
        return ctx.tolerance
    return 0 if getattr(ctx, "precise", False) else TIP_TOL


def aim_short(ctx, verify=True, cal=None):
    """How far short a positioning move aims (AIM_SHORT with --precise, when the picture checks;
    0 on a pointer whose calibration measured no turn-back loss: it keeps no sub-pixel remainder)."""
    if not (verify and getattr(ctx, "precise", False)):
        return 0.0
    import selfcal
    h = (cal or {}).get("hysteresis")
    return 0.0 if h and max(h) < selfcal.HYS_NONE else AIM_SHORT


def tip_off(hot, x, y):
    """How far the tip's pixel (the cursor is drawn on whole pixels) is from x,y, per axis."""
    return x - round(hot[0]), y - round(hot[1])


def _tips_path(dev):
    return pc.state_dir() / f"tips-{dev.name}.json"


def _tips_key(cal):
    """Templates are picture pixels: they hold while the picture's place and scale stay."""
    return [list(cal.get("origin") or (0, 0)), round(cal["gx"], 2), round(cal["gy"], 2)]


def load_tips(dev, cal):
    """(templates, sightings) learnt with this calibration."""
    try:
        d = json.loads(_tips_path(dev).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return [], []
    if d.get("key") != _tips_key(cal):
        return [], []
    entries = [e for e in d.get("cursors", []) if e.get("px")]
    for e in entries:  # learnt before sightings were kept: its hotspot is its own prior
        if "id" not in e:
            e["id"] = 1 + max([x.get("id", 0) for x in entries])
            e["hot0"], e["sd0"] = list(e["hot"]), max(HOME_ERR, e.get("err", 3.0))
    return entries, d.get("obs", [])


def _save_tips(dev, cal, entries, obs):
    import selfcal
    entries = sorted(entries, key=lambda e: e.get("used", ""), reverse=True)[:TIPS_MAX]
    ids = {e["id"] for e in entries}
    obs = [o for o in obs if o["t"] in ids and (not isinstance(o["from"], list) or o["from"][0] in ids)]
    _tips_path(dev).write_text(json.dumps({"key": _tips_key(cal), "cursors": entries,
                                           "obs": obs[-selfcal.OBS_MAX:]}), encoding="utf-8")


def _tpl(e):
    return {(a, b): lum for a, b, lum in e["px"]}


def debug(msg):
    if os.environ.get("PS2_DEBUG"):
        print(f"debug: {msg}", file=sys.stderr)


def _picture_size(ctx, cal):
    if cal.get("size"):
        return tuple(cal["size"])
    import screen
    im = screen.last_shot(ctx.dev)
    return im.size if im is not None else None


def refit(ctx, cal, entries=None, obs=None):
    """Fit all sightings (selfcal.solve()): the templates take their hotspots from it, `cal`
    keeps the rest in "_fit" for the moves of this run. Returns the fit."""
    import selfcal
    if entries is None:
        entries, obs = load_tips(ctx.dev, cal)
    fit = selfcal.solve(entries, obs, cal, _picture_size(ctx, cal), pixel_exact(ctx))
    for e in entries:
        h = fit["hot"].get(e["id"])
        if h:
            e["hot"], e["err"] = fit["snap"].get(e["id"]) or h[:2], round(max(0.3, h[2]), 2)
    cal["_fit"] = fit
    return fit


def pixel_exact(ctx):
    """devices.ini pixel_exact: yes / no, or None (auto: selfcal.one_to_one())."""
    v = (getattr(ctx.dev, "pixel_exact", "") or "auto").strip().lower()
    if v in ("auto", ""):
        return None
    if v in ("yes", "true", "1", "on"):
        return True
    if v in ("no", "false", "0", "off"):
        return False
    print(f"note: devices.ini pixel_exact = {v!r} is not auto, yes or no - taken as auto", file=sys.stderr)
    return None


def fit_hot(fit, tid):
    """A template's hotspot from the fit: rounded to whole pixels when the fit allows it."""
    return fit["snap"].get(tid) or fit["hot"][tid][:2]


def _found(entries, obs, frame, seen, near=None):
    """(entry, match) of the learnt cursor that `seen` shows, the most exact hotspot first; the
    others found are merged into it (one cursor, first learnt on other backgrounds) with their
    sightings. near: where the hotspot is expected (picture px)."""
    import screen

    def origin(e):
        return (near[0] - e["hot"][0], near[1] - e["hot"][1]) if near else None
    ms = [(e, m) for e in entries for m in [screen.match_cursor(_tpl(e), frame, seen, near=origin(e))] if m]
    ms.sort(key=lambda em: em[0]["err"])
    debug(f"{len(seen)} cursor px, {len(entries)} templates, found {[(e['id'], len(e['px']), m) for e, m in ms]}")
    if not ms:
        return None
    e, m = ms[0]
    for e2, m2 in ms[1:]:
        dx, dy = m2[0] - m[0], m2[1] - m[1]  # e2's origin in e's coordinates
        t = _tpl(e)
        for a, b, lum in e2["px"]:
            t.setdefault((a + dx, b + dy), lum)
        e["px"] = [[a, b, lum] for (a, b), lum in sorted(t.items())]
        e["n"] = e.get("n", 1) + e2.get("n", 1)
        if e2.get("sd0", 99) < e.get("sd0", 99):
            e["hot0"], e["sd0"] = [e2["hot0"][0] + dx, e2["hot0"][1] + dy], e2["sd0"]
        for o in obs:  # e2's sightings are e's now
            if o["t"] == e2["id"]:
                o["t"], o["o"] = e["id"], [o["o"][0] - dx, o["o"][1] - dy]
            f = o["from"]
            if isinstance(f, list) and f[0] == e2["id"]:
                o["from"] = [e["id"], f[1] - dx, f[2] - dy]
        entries.remove(e2)
    return e, m


def _grow(e, m, seen):
    """Add the pixels a clean, well fitting sighting shows beyond the template (a part it did
    not show on the background it was learnt on)."""
    t = _tpl(e)
    if m[2] < 0.95 or m[4] < 0.5 or len(t) >= TPL_MAX_PX:
        return  # only a close fit that explains most of what is seen (not a tooltip next to it)
    for (x, y), lum in seen.items():
        t.setdefault((x - m[0], y - m[1]), lum)
    e["px"] = [[a, b, lum] for (a, b), lum in sorted(t.items())]


def sighting(ctx, cal, frame, seen, near=None, clean=True, learn=None):
    """The learnt cursor that `seen` (screen.cursor_pixels()) shows: {"id", "o" (its template's
    origin), "hot" (the hotspot, picture px), "err", "new"}, or None. clean: `seen` holds
    nothing but the cursor (the template may then grow). near: where the hotspot is expected.
    learn: (hot px, err, how) - where the hotspot is known without the picture: an unknown
    cursor is learnt there."""
    import selfcal
    entries, obs = load_tips(ctx.dev, cal)
    hit = _found(entries, obs, frame, seen, near)
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    if hit is None:
        if not learn or not seen:
            return None
        hot, err, how = learn
        o = (round(hot[0]), round(hot[1]))
        e = {"id": 1 + max([x["id"] for x in entries] or [0]),
             "px": [[x - o[0], y - o[1], lum] for (x, y), lum in sorted(seen.items())],
             "hot": [round(hot[0] - o[0], 2), round(hot[1] - o[1], 2)], "err": round(max(0.3, err), 2),
             "n": 0, "how": how, "date": now}
        e["hot0"], e["sd0"] = list(e["hot"]), selfcal.HOT_SD
        entries.append(e)
        m, new = o, True
    else:
        (e, m), new = hit, False
        if clean:
            _grow(e, m, seen)
    e["used"] = now
    e["n"] = e.get("n", 0) + 1
    _save_tips(ctx.dev, cal, entries, obs)
    return {"id": e["id"], "o": [m[0], m[1]], "hot": (m[0] + e["hot"][0], m[1] + e["hot"][1]), "err": e["err"],
            "new": new}


def observe(ctx, cal, s, came):
    """Keep sighting s, made after a move described by `came` ({"from": "home" | a corner |
    [template id, ox, oy] of the sighting it started from, "ms", "mf": the moves' predicted
    output, "rev": selfcal.reversal()}), and fit again. Returns s with its hotspot from the fit."""
    if not s or not came or came.get("from") is None:
        return s
    entries, obs = load_tips(ctx.dev, cal)
    if not any(e["id"] == s["id"] for e in entries):
        return s
    o = {"t": s["id"], "o": list(s["o"]), "from": came["from"]}
    for k in ("ms", "mf"):
        if k in came:
            o[k] = [round(v, 3) for v in came[k]]
    if any(came.get("rev") or ()):
        o["rev"] = list(came["rev"])
    if came.get("fix"):
        o["fix"] = 1
    obs.append(o)
    fit = refit(ctx, cal, entries, obs)
    _save_tips(ctx.dev, cal, entries, obs)
    h = fit_hot(fit, s["id"])
    debug(f"sighting {o}: fit k {fit['k']} +-{fit.get('k_sd')} hys {fit['hys']} n {fit['n']} dropped "
          f"{fit['dropped']} corners {fit['start']} hot {fit['hot'][s['id']]} snap {fit['snap'].get(s['id'])}")
    return dict(s, hot=(s["o"][0] + h[0], s["o"][1] + h[1]), err=fit["hot"][s["id"]][2])


def reference_err(cal, px):
    """How exactly a reference-speed move from home puts the hotspot at px (picture pixels)."""
    o = cal.get("origin") or (0, 0)
    return 0.5 + 0.0012 * math.hypot(px[0] - o[0], px[1] - o[1])


def corner_start(cal, corner):
    """[x, y, sd]: where moves from a home corner effectively start (picture px), per the fit."""
    st = (cal.get("_fit") or {}).get("start", {}).get(corner)
    if st:
        return st
    o = cal.get("origin") or (0, 0)
    return [o[0], o[1], 1.0] if corner == "top_left" else [0.0, 0.0, 1e4]


def allowed_corners(ctx):
    import selfcal
    v = (getattr(ctx.dev, "home_corners", "") or "all").strip()
    if v == "all":
        return list(selfcal.CORNERS)
    names = [c.strip().replace("-", "_") for c in v.split(",") if c.strip()]
    bad = [c for c in names if c not in selfcal.CORNERS]
    if bad:
        raise ValueError(f"home_corners: unknown {bad}; use all, or some of {', '.join(selfcal.CORNERS)}")
    return names


def pick_corner(ctx, cal, x, y):
    """The home corner a move to x,y starts from: the top-left one (cursors are learnt there),
    or another allowed one that is clearly nearer and whose place the fit knows."""
    tl = corner_start(cal, "top_left")
    d_tl = math.hypot(x - tl[0], y - tl[1])
    best, d_best = "top_left", d_tl
    for c in allowed_corners(ctx):
        st = corner_start(cal, c)
        d = math.hypot(x - st[0], y - st[1])
        if c != "top_left" and st[2] <= CORNER_SD_MAX and d < CORNER_GAIN * d_tl and d < d_best:
            best, d_best = c, d
    return best


def corner_home(cal, corner, size=None):
    """mouse_home into a corner. The pointer only passes through another corner than the
    top-left one (no wait there, a push just long enough): a corner may open something when the
    pointer rests in it."""
    if corner == "top_left":
        return HOME
    dist = 4000
    if size:
        dist = min(4000, int(1.2 * max(size[0] / cal["gx"], size[1] / cal["gy"])) + 254)
    return [{"act": "mouse_home", "corner": corner, "distance": dist}, {"act": "delay", "ms": 30}]


def elsewhere(ctx, before, frame, keep, corner):
    """Refuse (exit 3) when the picture changed a lot away from the cursor: it passed `corner`,
    which may have opened something (a hot corner, a panel that opens on hover)."""
    import screen
    big = [b for b in screen.boxes(before, frame, ctx.ignore)
           if (b[2] - b[0]) * (b[3] - b[1]) >= ELSEWHERE_NEAR_PX2 or ((b[2] - b[0]) * (b[3] - b[1]) >= ELSEWHERE_PX2
           and not any(b[0] - 80 <= px <= b[2] + 80 and b[1] - 80 <= py <= b[3] + 80 for px, py in keep))]
    if big and not ctx.force:
        pc.forget_cursor(ctx.dev)
        screen.save_shot(ctx.dev, frame)
        raise GuardError(f"REFUSED: the picture changed away from the cursor ({big[:3]}) after it passed the "
                         f"{corner.replace('_', ' ')} corner - something may have opened there, or the screen changed by itself "
                         "(a window redrew). Nothing was "
                         f"clicked; look at {screen.shot_path(ctx.dev)}. If that corner opens something on this "
                         "target, leave it out of `home_corners` in devices.ini.")


def learn_home_tip(ctx, cal, before, at_home):
    """The cursor just went home: its hotspot is exactly the home corner. Learn that cursor (or
    keep the sighting)."""
    import screen
    o = cal.get("origin") or (0, 0)
    near = [b for b in screen.cursor_like(screen.boxes(before, at_home, ctx.ignore))
            if b[0] - 8 <= o[0] <= b[2] + 8 and b[1] - 8 <= o[1] <= b[3] + 8]
    if len(near) == 1:
        seen = screen.cursor_pixels(before, at_home, near[0])
        if seen:
            s = sighting(ctx, cal, at_home, seen, tuple(o), learn=(tuple(o), HOME_ERR, "home corner"))
            observe(ctx, cal, s, {"from": "home"})


def reference_plan(cal, start, end):
    """Moves from a home corner's effective start to `end` (picture px) at reference speed
    (pure-axis 8-count packets: the calibration's own unit). Returns (moves, where they put the
    hotspot (px), their output split)."""
    import selfcal
    k = (cal.get("_fit") or {}).get("k") or [[1.0, 1.0], [1.0, 1.0]]
    ks = (k[0][0], k[1][0])
    g = (cal["gx"], cal["gy"])
    rx, ry = (end[0] - start[0]) / (g[0] * ks[0]), (end[1] - start[1]) / (g[1] * ks[1])
    model = pointer_model(cal)
    if model is None:
        step = int(cal.get("step") or STEP)
        moves, got = steps(round(rx), "x", step) + steps(round(ry), "y", step), (round(rx), round(ry))
    else:
        import ballistics
        moves, got = ballistics.reference_moves(model, rx, ry)
    return moves, (start[0] + g[0] * ks[0] * got[0], start[1] + g[1] * ks[1] * got[1]), \
        selfcal.split_output(model, moves)


def _keep_seen(ctx, cal, tgt, s, turn):
    pc.save_cursor(ctx.dev, cal, tgt, hot=[round(s["hot"][0], 2), round(s["hot"][1], 2)],
                   seen=[s["id"], s["o"][0], s["o"][1]], dir=turn)


def from_home_learning(ctx, cal, last, x, y, tgt, how):
    """Remote: home, then to x,y at reference speed - the hotspot then lies where the model puts
    it (reference_err()), so the cursor seen there is learnt, or the sighting kept. Returns
    (frame, box, how); box None when the cursor was not seen there, or was seen but its tip could
    not be put within tip_tol() px of x,y (then nothing may be clicked)."""
    import screen
    import selfcal
    send(ctx, lambda p: run_batch(p, HOME), retry_safe=True)
    at_home = screen.wait_stable(ctx.pic, last, ctx.ignore, limit_s=2.5)
    learn_home_tip(ctx, cal, last, at_home)
    moves, tip_px, sp = reference_plan(cal, corner_start(cal, "top_left")[:2], (x, y))
    send(ctx, lambda p: run_batch(p, moves), retry_safe=True)
    frame, box, _ = wait_cursor(ctx, at_home, x, y, near_r=0, exclude=tuple(cal.get("origin") or (0, 0)),
                                since=time.time())
    if box:
        seen = screen.cursor_pixels(at_home, frame, box)
        s = sighting(ctx, cal, frame, seen, (x, y), True,
                     (tip_px, reference_err(cal, tip_px), "from home at reference speed")) if seen else None
        new = bool(s and s["new"])
        s = observe(ctx, cal, s, {"from": "top_left", "ms": sp[0], "mf": sp[1]})
        how = f"{how}; again from home at reference speed" + (" (learnt this cursor's tip)" if new else "")
        if s:  # a known cursor: its tip onto x,y as after any move
            ok, frame, box, how = correct(ctx, cal, at_home, x, y, tgt, how, frame, box, s,
                                          selfcal.last_dir(HOME + moves), True)
            if not ok:
                how += f", tip at {round(s['hot'][0])},{round(s['hot'][1])} (not within {tip_tol(ctx)} px)"
                box = None
    elif not _home_seen(ctx, at_home, last, cal):
        how += "; the cursor did not show up in the home corner either (the corner on a monitor the picture " \
               "does not show? then `find` first)"
    return frame, box, how


def _home_seen(ctx, at_home, before, cal):
    """Did a change show up at the home corner (the cursor arriving there)?"""
    import screen
    o = cal.get("origin") or (0, 0)
    return any(b[0] - 12 <= o[0] <= b[2] + 12 and b[1] - 12 <= o[1] <= b[3] + 12
               for b in screen.boxes(before, at_home, ctx.ignore))


def settle(ctx, cal, ref, x, y, tgt, how, start_px, came=None, turn=None, learn_err=None, since=None):
    """Remote, after a move to picture pixel x,y (counts tgt): the cursor must show up there.
    A known cursor: its tip's pixel must be within tip_tol() px of x,y, else it is moved there
    (correct()). An unknown cursor,
    a near miss or a cursor not found again: from home at reference speed, learning it.
    came: how the cursor got here (observe()); came["px"]: where the move put the hotspot when
    that is known without the picture (a reference-speed move from home, +-learn_err px).
    turn: the motion's direction after the move. Returns (frame, box, how)."""
    import screen
    import selfcal
    frame, box, near = wait_cursor(ctx, ref, x, y, exclude=start_px, since=since)
    seen_box = box or near
    if seen_box is None:
        return frame, None, how
    seen = screen.cursor_pixels(ref, frame, seen_box)
    clean = start_px is None or math.hypot(start_px[0] - x, start_px[1] - y) > 64
    exact = (came or {}).get("px")
    learn = (exact, learn_err, "from home at reference speed") if exact and learn_err and box and clean else None
    s = sighting(ctx, cal, frame, seen, (x, y), clean, learn) if seen else None
    learnt = " (learnt this cursor's tip)" if s and s["new"] else ""
    s = observe(ctx, cal, s, came)
    debug(f"settle at {x},{y}: box {box} near {near} clean {clean} sighting {s}")
    ok, frame, seen_box, how = correct(ctx, cal, ref, x, y, tgt, how + learnt, frame, seen_box, s, turn, clean)
    if ok:
        return frame, seen_box, how
    return from_home_learning(ctx, cal, frame, x, y, tgt, how)


def correct(ctx, cal, ref, x, y, tgt, how, frame, box, s, turn, clean):
    """The cursor seen as s: its tip's pixel within tip_tol() px of x,y, else moved there (up to
    3 corrections, each aimed at the pixel; one that turns back aims REV_AIM further; one that did
    not move it is repeated 1 px further). Returns (ok, frame, box, how); ok keeps the cursor's
    place for the next move."""
    import screen
    import selfcal
    boost = 0
    tol = tip_tol(ctx)
    for i in range(4 if s else 0):  # up to 3 corrections
        hot = s["hot"]
        ex, ey = tip_off(hot, x, y)
        if abs(ex) <= tol and abs(ey) <= tol:
            _keep_seen(ctx, cal, tgt, s, turn)
            return True, frame, box, f"{how}, tip at {round(hot[0])},{round(hot[1])}"
        if i == 3 or math.hypot(ex, ey) > TIP_FIX_MAX:
            how += f" (tip {ex:+.0f},{ey:+.0f} px off" + (": too far to correct)" if i < 3 else " after 3 corrections)")
            break
        aim = (x + (boost if ex > 0 else -boost if ex < 0 else 0),
               y + (boost if ey > 0 else -boost if ey < 0 else 0))
        moves, sp = plan_px(cal, hot, aim, "steady", turn=turn, rev_aim=REV_AIM)
        send(ctx, lambda p: run_batch(p, moves))
        sent = time.time()
        rev, turn = selfcal.reversal(turn, moves), selfcal.last_dir(moves, turn)
        f2, b2, _ = wait_cursor(ctx, ref, x, y, near_r=0, since=sent)
        s2_seen = screen.cursor_pixels(ref, f2, b2) if b2 else {}
        s2 = sighting(ctx, cal, f2, s2_seen, (x, y), clean) if s2_seen else None
        debug(f"correction to {aim} for {ex:+.1f},{ey:+.1f} px: box {b2}, sighting {s2}")
        jump = math.hypot(s2["hot"][0] - hot[0], s2["hot"][1] - hot[1]) if s2 else None
        if jump is None or jump > math.hypot(ex, ey) + 4:
            # not found again near x,y, or farther than the correction: not the cursor (a tooltip?)
            how += (" (cursor not found after a correction)" if jump is None else
                    f" (a correction 'moved' it {jump:.0f} px: what was seen is not the cursor alone - a "
                    "tooltip, a highlight under it?)")
            break
        s2 = observe(ctx, cal, s2, {"from": [s["id"], s["o"][0], s["o"][1]], "ms": sp[0], "mf": sp[1], "rev": rev,
                                    "fix": 1})
        if jump < 0.5:
            boost += 1  # it did not move: the low-speed gain is a little lower than modelled
        else:
            how = f"{how}, tip moved by {round(s2['hot'][0] - hot[0])},{round(s2['hot'][1] - hot[1])} px"
        frame, box, s = f2, b2, s2
    return False, frame, box, how


def remote_position(ctx, cal, before, x, y, verify):
    """Remote: cursor to picture pixel x,y - from where it was last seen when the picture shows
    nothing changed since, else via a home corner (the top-left one, or another one the fit
    knows that is nearer). verify: it must then show up at x,y (settle()). Returns (frame, box,
    how); box None = not seen (only with verify)."""
    import screen
    import selfcal
    tgt = target_counts(cal, x, y)
    st = known_state(ctx, cal, before)
    ref = before
    if st is not None:
        start = tuple(st["hot"]) if st.get("hot") else counts_px(cal, st["counts"])
        ex, ey = tip_off(start, x, y)
        if tuple(st["counts"]) == tgt and abs(ex) <= tip_tol(ctx) and abs(ey) <= tip_tol(ctx):
            return before, (x, y, x, y), "there already"
        turn = st.get("dir")
        moves, sp = plan_px(cal, start, (x, y), ctx.mode, ctx.bounds, turn=turn,
                            short=aim_short(ctx, verify, cal))
        came = {"from": st.get("seen"), "ms": sp[0], "mf": sp[1], "rev": selfcal.reversal(turn, moves)}
        after = selfcal.last_dir(moves, turn)
        try:
            send(ctx, lambda p: run_batch(p, moves))
        except Unknown:
            print("note: answer lost during the move - going via home", file=sys.stderr)
        else:
            if not verify:
                pc.save_cursor(ctx.dev, cal, tgt, dir=after)
                return None, None, "from last position"
            ref, box, how = settle(ctx, cal, before, x, y, tgt, "from last position", start, came, after,
                                   since=time.time())
            if box:
                return ref, box, how
        # not where expected (drift, or someone moved it): via home
    pc.forget_cursor(ctx.dev)
    corner = pick_corner(ctx, cal, x, y)
    if corner != "top_left":
        s0 = corner_start(cal, corner)
        moves, sp = plan_px(cal, s0[:2], (x, y), ctx.mode, ctx.bounds, short=aim_short(ctx, verify, cal))
        home = corner_home(cal, corner, _picture_size(ctx, cal))
        after = selfcal.last_dir(home + moves)
        send(ctx, lambda p: run_batch(p, home + moves), retry_safe=True)
        sent = time.time()
        label = f"from the {corner.replace('_', '-')} corner"
        if not verify:
            pc.save_cursor(ctx.dev, cal, tgt, dir=after)
            return None, None, label
        frame, box, how = settle(ctx, cal, ref, x, y, tgt, label, s0[:2],
                                 {"from": corner, "ms": sp[0], "mf": sp[1]}, after, since=sent)
        elsewhere(ctx, ref, frame, [(x, y)], corner)
        if box:
            return frame, box, how
        ref = frame  # not seen there: the top-left way, which learns
    s0 = corner_start(cal, "top_left")
    if not verify:
        moves, _ = plan_px(cal, s0[:2], (x, y), ctx.mode, ctx.bounds)
        send(ctx, lambda p: run_batch(p, HOME + moves), retry_safe=True)
        pc.save_cursor(ctx.dev, cal, tgt, dir=selfcal.last_dir(HOME + moves))
        return None, None, "from home"
    send(ctx, lambda p: run_batch(p, HOME), retry_safe=True)
    at_home = screen.wait_stable(ctx.pic, ref, ctx.ignore, limit_s=2.5)  # cursor in the corner
    learn_home_tip(ctx, cal, ref, at_home)
    s0 = corner_start(cal, "top_left")
    learn_err, exact = None, None
    if ctx.mode == "steady" or pointer_model(cal) is None:
        moves, exact, sp = reference_plan(cal, s0[:2], (x, y))
        learn_err = reference_err(cal, exact)
    else:
        moves, sp = plan_px(cal, s0[:2], (x, y), ctx.mode, ctx.bounds, short=aim_short(ctx, cal=cal))
    send(ctx, lambda p: run_batch(p, moves), retry_safe=True)
    sent = time.time()
    came = {"from": "top_left", "ms": sp[0], "mf": sp[1], "px": exact}
    return settle(ctx, cal, at_home, x, y, tgt, "from home", tuple(cal.get("origin") or (0, 0)), came,
                  selfcal.last_dir(HOME + moves), learn_err, since=sent)


def local_move(ctx, x, y, tol=2):
    """This PC: the real cursor to x,y on a straight line - one planned move (with this PC's
    pointer model from `calibrate --full`, aimed 3 % short; else 8-count steps aimed 5 % short),
    then small corrections from the real position. Returns (position, moves)."""
    pc.dpi_aware()
    cal = pc.load_cal(ctx.dev)
    model = pointer_model(cal) if ctx.mode != "axis" else None
    gain = [1.0]
    return send(ctx, lambda p: local_line(p, (x, y), gain, tol, model, cal, ctx.mode, ctx.bounds),
                retry_safe=True)


def do_click(p, how):
    if how == "double":
        return p.mouse_click("left", count=2)
    return p.mouse_click(how)


def cmd_goto(ctx, click=None):
    a = ctx.args
    if len(a) < 2:
        raise ValueError("goto/at: X Y")
    x, y = int(a[0]), int(a[1])
    clicking = bool(click and click != "none")
    if not ctx.remote:
        begin_input(ctx)
        pos, n = local_move(ctx, x, y)
        res = {"ok": abs(pos[0] - x) <= 2 and abs(pos[1] - y) <= 2, "cursor": pos, "moves": n}
        if clicking:
            if not res["ok"]:
                raise GuardError(f"cursor ended at {pos}, not {x},{y}: no click")
            if not ctx.no_guard:
                check_under_cursor(ctx)
            send(ctx, lambda p: do_click(p, click))
            res["clicked"] = click
        out(res)
        return 0 if res["ok"] else 1
    before = begin_input(ctx, click=clicking, cursor_check=False)  # at puts the cursor there itself
    cal = need_cal(ctx)
    if not clicking:
        _, _, how = remote_position(ctx, cal, before, x, y, verify=False)
        res = {"ok": True, "goto": [x, y], "moved": how}
        if before is not None and how != "there already":
            return after_input(ctx, before, res, limit_s=1.5, hook=_no_change_hook(ctx))
        return after_input(ctx, before, res, limit_s=1.5)
    if before is None:  # --no-guard: the picture is still needed to see the cursor
        before = ctx.pic.fresh()
    moved, box, how = remote_position(ctx, cal, before, x, y, verify=True)
    cursor_not_seen(ctx, moved, box, x, y, "nothing was clicked", how)
    send(ctx, lambda p: do_click(p, click))
    return after_input(ctx, moved, {"ok": True, "at": [x, y], "clicked": click, "moved": how,
                                    "cursor_seen": box})


def cursor_not_seen(ctx, frame, box, x, y, what, how=""):
    """Remote: refuse (exit 3) when the cursor did not show up at x,y (or its tip could not be put
    within the tolerance), unless --force."""
    import screen
    if box or ctx.force:
        return
    pc.forget_cursor(ctx.dev)
    screen.save_shot(ctx.dev, frame)
    raise GuardError(f"REFUSED: cursor not seen at {x},{y}, or not within {tip_tol(ctx)} px of it ({how or 'no detail'}). "
                     "Calibration off? Something covers it? The cursor on a monitor this picture does not show "
                     f"(then `find`)? Look at {screen.shot_path(ctx.dev)}; {what}. A big target: --tolerance N.")


def cmd_rel(ctx):
    y_first = "--y-first" in ctx.args
    a = [v for v in ctx.args if v != "--y-first"]
    if len(a) < 2:
        raise ValueError("rel DX DY [--y-first]")
    dx, dy = int(a[0]), int(a[1])
    cal = need_cal(ctx) if ctx.remote else None
    gx, gy = (cal["gx"], cal["gy"]) if cal else (1.0, 1.0)
    cx, cy = round(dx / gx), round(dy / gy)
    sx, sy = steps(cx, "x"), steps(cy, "y")
    before = begin_input(ctx)
    st = known_state(ctx, cal, before) if cal else None
    moves = sy + sx if y_first else sx + sy
    send(ctx, lambda p: run_batch(p, moves))
    if cal:
        if st is not None:
            pc.save_cursor(ctx.dev, cal, (st["counts"][0] + cx, st["counts"][1] + cy))
        else:
            pc.forget_cursor(ctx.dev)
    hook = None
    if cal and before is not None:
        import selfcal
        near = (st["hot"][0] + dx, st["hot"][1] + dy) if st and st.get("hot") else None

        def hook(cur, result):
            s = locate(ctx, cal, before, cur, near=near, prefer=(1 if dx > 0 else -1 if dx < 0 else 0,
                                                                1 if dy > 0 else -1 if dy < 0 else 0))
            if s:
                keep_located(ctx, cal, s, selfcal.last_dir(moves, st.get("dir") if st else None))
                result["cursor"] = [round(s["hot"][0]), round(s["hot"][1])]
            else:
                result["cursor"] = None
                result["note"] = "the cursor was not recognised in the picture: its place is not known for click --at"
    return after_input(ctx, before, {"ok": True, "rel": [dx, dy]}, limit_s=1.5, hook=hook)


def locate(ctx, cal, before, cur, near=None, prefer=(0, 0), cands=None):
    """Remote: the learnt cursor among the cursor-sized changes between two pictures (sighting()),
    the one nearest `near` first, else the one furthest in the direction `prefer` (sx, sy) of the
    move (the other change is the place it left). An unknown cursor is not taken: its tip (the
    pixel a click lands on) cannot be told from the picture - an arrow's is its top-left pixel, a
    pencil's its bottom-left one."""
    import screen
    if cands is None:
        cands = screen.cursor_like(screen.boxes(before, cur, ctx.ignore))
    if near:
        cands.sort(key=lambda b: math.hypot((b[0] + b[2]) / 2 - near[0], (b[1] + b[3]) / 2 - near[1]))
    else:
        cands.sort(key=lambda b: -(prefer[0] * b[0] + prefer[1] * b[1]))
    seens = [(b, screen.cursor_pixels(before, cur, b)) for b in cands]
    for b, seen in seens:
        if seen:
            sg = sighting(ctx, cal, cur, seen, near, clean=False)
            if sg:
                return sg
    return None


def moved_pair(cands, dx_px, tol=0.35):
    """(old, new) of the cursor-sized changes a horizontal move of dx_px left: two boxes of about
    one size, on one height, dx_px apart (a status bar that shows the pointer's coordinates, a
    clock, a blinking caret do not pair up that way). None when no such pair."""
    best = None
    for a in cands:
        for b in cands:
            if a is b:
                continue
            d = b[0] - a[0]
            if (abs((a[2] - a[0]) - (b[2] - b[0])) <= 3 and abs((a[3] - a[1]) - (b[3] - b[1])) <= 3
                    and abs(b[1] - a[1]) <= 3 and d * dx_px > 0 and abs(d - dx_px) <= tol * abs(dx_px) + 4):
                err = abs(d - dx_px)
                if best is None or err < best[0]:
                    best = (err, a, b)
    return best[1:] if best else None


def keep_located(ctx, cal, s, turn):
    """Keep sighting s as the cursor's place (the next goto/at starts there, click --at checks it)."""
    hot = s["hot"]
    pc.save_cursor(ctx.dev, cal, target_counts(cal, hot[0], hot[1]), hot=[round(hot[0], 2), round(hot[1], 2)],
                   seen=[s["id"], s["o"][0], s["o"][1]], dir=turn)


FIND_COUNTS = 64  # find: a move this long (8-count steps, no acceleration) parts the cursor from its old place


def cmd_find(ctx):
    """Remote: a short move right (left if that shows nothing), then the cursor is looked for
    between the pictures before and after; its place is kept, so goto/at start there without a
    home corner (one on a monitor the picture does not show)."""
    import screen
    import selfcal
    if not ctx.remote:
        raise SkillError("find is for a remote target; this PC's cursor position is known")
    cal = need_cal(ctx)
    before = begin_input(ctx)
    if before is None:
        before = ctx.pic.fresh()
    for sign in (1, -2):  # -2: back past where it started
        moves = steps(sign * FIND_COUNTS, "x")
        send(ctx, lambda p: run_batch(p, moves))
        cur = screen.wait_stable(ctx.pic, before, ctx.ignore, limit_s=1.5)
        cands = screen.cursor_like(screen.boxes(before, cur, ctx.ignore))
        pair = moved_pair(cands, sign * FIND_COUNTS * cal["gx"])
        s = locate(ctx, cal, before, cur, cands=[pair[1]] if pair else cands, prefer=(1 if sign > 0 else -1, 0))
        if s:
            keep_located(ctx, cal, s, selfcal.last_dir(moves))
            return after_input(ctx, before, {"ok": True, "cursor": [round(s["hot"][0]), round(s["hot"][1])]},
                               limit_s=0.5)
        if pair:
            pc.forget_cursor(ctx.dev)
            return after_input(ctx, before, {
                "ok": False, "cursor": None, "cursor_box": list(pair[1]),
                "note": "the cursor is there, but in a shape not learnt yet, so its tip is not known: `at` "
                        "learns it where the calibration's home corner is in the picture (or `calibrate`)"},
                limit_s=0.5)
        before = cur
    pc.forget_cursor(ctx.dev)
    return after_input(ctx, before, {"ok": False, "cursor": None,
                                     "note": "no cursor-sized change in the picture: the cursor is on a monitor the "
                                             "picture does not show, hidden (typing hides it in some programs), or "
                                             "the display is asleep"}, limit_s=0.5)


def cmd_calibrate(ctx):
    a = ctx.args
    sub = a[0] if a and not a[0].startswith("-") else None
    if sub in ("list", "show", "save", "load"):
        return cmd_calibrate_profiles(ctx, sub, a[1:])
    if sub == "verify":
        return cmd_calibrate_verify(ctx, a[1:])
    if sub == "refit":
        return cmd_calibrate_refit(ctx)
    if pop_opt(a, "--full", has_value=False):
        return cmd_calibrate_full(ctx, a)
    if not ctx.remote:
        out({"ok": True, "note": "goto/at on this PC read the real cursor and need no calibration; "
                                 "`calibrate --full` measures this PC's pointer acceleration (faster moves)"})
        return 0
    if a[:1] == ["set"]:
        if len(a) not in (5, 7):
            raise ValueError(f"calibrate set OX OY X Y [CX CY]  (CX CY = counts from home, default "
                             f"{CAL_P2[0]} {CAL_P2[1]})")
        ox, oy, x, y = (int(v) for v in a[1:5])
        cx, cy = (int(a[5]), int(a[6])) if len(a) == 7 else CAL_P2
        cal = {"origin": [ox, oy], "gx": round((x - ox) / cx, 4), "gy": round((y - oy) / cy, 4),
               "step": STEP, "how": "manual", "source": ctx.pic.spec,
               "date": time.strftime("%Y-%m-%d %H:%M:%S")}
        keep_pointer(ctx, cal)
        pc.save_cal(ctx.dev, cal)
        pc.forget_cursor(ctx.dev)
        out({"ok": True, "calibration": cal})
        return 0
    import screen
    before = begin_input(ctx)
    pc.forget_cursor(ctx.dev)
    if before is None:
        before = ctx.pic.fresh()
    send(ctx, lambda p: run_batch(p, HOME), retry_safe=True)
    at_home = screen.wait_stable(ctx.pic, before, ctx.ignore, limit_s=2.5)
    hb, b1, img1 = calibration_move(ctx, at_home, at_home, CAL_P1, STEP)
    _, b2, last = calibration_move(ctx, at_home, img1, CAL_P2, STEP)
    # At home the parts of the cursor above and left of its hot spot are off the screen, so the
    # home box starts at the hot spot whatever the cursor's shape; within 3 px of the picture's
    # corner it is that corner (a dark cursor outline on a dark background is not seen).
    origin = (0, 0) if hb[0] <= 3 and hb[1] <= 3 else (hb[0], hb[1])
    seen = [(CAL_P1, b1), (CAL_P2, b2)]
    pair = same_shape_pair(seen)
    if pair is None:  # e.g. an arrow at one point, a text cursor at the other: one more point
        r = calibration_move(ctx, at_home, last, CAL_P3, STEP, required=False)
        if r:
            seen.append((CAL_P3, r[1]))
            last = r[2]
            pair = same_shape_pair(seen)
    notes = []
    if pair:  # the same cursor at two points: their distance does not depend on its shape
        (ca, ba), (cb, bb) = pair
        gx, gy = (bb[0] - ba[0]) / (cb[0] - ca[0]), (bb[1] - ba[1]) / (cb[1] - ca[1])
    else:
        gx, gy = (b2[0] - origin[0]) / CAL_P2[0], (b2[1] - origin[1]) / CAL_P2[1]
        notes.append("the cursor looked different at every point (" +
                     ", ".join(f"{b[2] - b[0]}x{b[3] - b[1]}" for _, b in seen) + "): gain measured from "
                     "the home corner, off by up to the cursor's hot-spot offset - check it with `at` on a "
                     "known spot, or calibrate where the screen behind the points is plain")
    if not (0.3 < gx < 4 and 0.3 < gy < 4):
        raise SkillError(f"implausible result gx {gx:.3f} gy {gy:.3f} from {hb}, {b1}, {b2}; use `calibrate set`")
    # The same move in big steps lands on the same point only without pointer acceleration
    # ("Enhance pointer precision" off); then goto/at/drag may use them. Not found (it went
    # far off, e.g. into an ignore region) counts as acceleration too.
    probe = calibration_move(ctx, at_home, last, CAL_P2, FAST_STEP, required=False)
    off = (probe[1][0] - b2[0], probe[1][1] - b2[1]) if probe else None
    step = FAST_STEP if off and abs(off[0]) <= 3 and abs(off[1]) <= 3 else STEP
    if step == STEP:
        where = f"{off} px away from" if off else "out of sight, far from"
        notes.append(f"{FAST_STEP}-count steps ended {where} {STEP}-count steps: the target accelerates "
                     f"the pointer, goto/at/drag keep {STEP}-count steps (slower)")
    cal = {"origin": list(origin), "gx": round(gx, 4), "gy": round(gy, 4), "step": step, "how": "auto",
           "gain_from": f"{pair[0][0]} and {pair[1][0]} counts" if pair else "home corner",
           "boxes": [list(hb)] + [list(b) for _, b in seen],
           "fast_step_offset": list(off) if off else None, "source": ctx.pic.spec, "size": list(last.size),
           "date": time.strftime("%Y-%m-%d %H:%M:%S")}
    keep_pointer(ctx, cal)
    pc.save_cal(ctx.dev, cal)
    if step == FAST_STEP:  # the probe's frame is the shot, the cursor is at CAL_P2
        pc.save_cursor(ctx.dev, cal, CAL_P2)
    res = {"ok": True, "calibration": cal, "picture": str(screen.shot_path(ctx.dev))}
    if notes:
        res["notes"] = notes
    out(res)
    return 0


def same_shape_pair(seen):
    """Of (counts, box) pairs, the two farthest apart whose boxes have the same size (the same
    cursor shape, so the same hot-spot offset), or None."""
    best = None
    for i, (ca, ba) in enumerate(seen):
        for cb, bb in seen[i + 1:]:
            same = (abs((ba[2] - ba[0]) - (bb[2] - bb[0])) <= 1 and abs((ba[3] - ba[1]) - (bb[3] - bb[1])) <= 1)
            dist = min(abs(cb[0] - ca[0]), abs(cb[1] - ca[1]))
            if same and dist >= 100 and (best is None or dist > best[0]):
                best = (dist, ((ca, ba), (cb, bb)) if ca < cb else ((cb, bb), (ca, ba)))
    return best[1] if best else None


def calibration_move(ctx, at_home, prev, counts, step, required=True):
    """Home, then `counts` in `step`-count steps. Returns (home box, cursor box, frame): the
    cursor's changes against `at_home`; None when not found and not `required`."""
    import screen
    send(ctx, lambda p: run_batch(p, HOME + steps(counts[0], "x", step) + steps(counts[1], "y", step)),
         retry_safe=True)
    img = screen.wait_stable(ctx.pic, prev, ctx.ignore, limit_s=3.0)  # changed against the last frame
    screen.save_shot(ctx.dev, img)
    bx = screen.cursor_like(screen.boxes(at_home, img, ctx.ignore))
    if len(bx) != 2:
        if not required:
            return None
        raise SkillError(f"cannot tell the cursor apart (cursor-sized changes: {bx}). Look at "
                         f"{screen.shot_path(ctx.dev)}: the cursor is at {counts[0]}x{counts[1]} counts from "
                         "home. Calm the screen (or --ignore what changes), or read the cursor's tip (hot spot) "
                         "yourself: at home (top-left corner, usually 0,0) and in that shot, then "
                         f"`calibrate set OX OY X Y {counts[0]} {counts[1]}`.")
    hb, b = sorted(bx, key=lambda r: r[0] + r[1])
    return hb, b, img


# ---- pointer model: measure (calibrate --full), keep as profiles, check ------------------

CAL_FORMAT = "ps2-remote-calibration/1"
STEADY_SPEEDS = (16, 32, 64, 127, 12, 6, 4, 3, 2, 1)  # runs of equal packets after the 8-count reference
JUMPS = (1, 2, 3, 4, 6, 8, 12)  # one fast packet right after one of these: the target's memory
DIAG_PACKETS = ((6, 6), (11, 11), (22, 22), (45, 45), (20, 10), (40, 20))  # how the target measures speed
RUN_MAX_PACKETS = 150
SHUTTLE_SPEEDS = (127, 64)  # measured over a long way too: legs back and forth across the area
SHUTTLE_PX, SHUTTLE_LEGS = 2500, 8  # steady travel per speed (each leg end is ~1 px uncertain)
CHECK_PX, CHECK_REL = 3.0, 0.01  # a checked move is fine within 3 px + 1 % of its length (picture: +-0.7 px per end)


def keep_pointer(ctx, cal):
    """A new picture calibration keeps the target's pointer model (it belongs to the target PC)."""
    old = pc.load_cal(ctx.dev)
    if old and old.get("pointer"):
        cal["pointer"] = old["pointer"]
        cal["pointer_from"] = old.get("pointer_from") or old.get("date")


class CursorObserver:
    """This PC: the real cursor position (exact)."""
    kind = "cursor"

    def __init__(self):
        pc.dpi_aware()

    def ready(self, _frame):
        pass

    def where(self, prev=None, timeout=1.0):
        from bench_cursor import cursor
        last, t0 = cursor(), time.time()
        while time.time() - t0 < timeout:
            time.sleep(0.03)
            c = cursor()
            if c == last:
                return c
            last = c
        return last


class PictureObserver:
    """Remote: the cursor in the picture - the top-left corner of the one cursor-sized change
    inside `area` against a frame with the cursor at home. In a plain area the cursor keeps its
    shape, so differences of these corners are exact moves."""
    kind = "picture"

    def __init__(self, ctx, area):
        self.ctx, self.area, self.home = ctx, area, None

    def ready(self, frame):
        self.home = frame

    def inside(self, b):
        x, y, w, h = self.area
        return b[0] >= x and b[1] >= y and b[2] <= x + w and b[3] <= y + h

    def where(self, prev=None, timeout=4.0):
        import screen
        t0, last, found, fr = time.time(), None, [], None
        while time.time() - t0 < timeout:
            fr = self.ctx.pic.fresh()
            found = [b for b in screen.cursor_like(screen.boxes(self.home, fr, self.ctx.ignore)) if self.inside(b)]
            pos = (found[0][0], found[0][1]) if len(found) == 1 else None
            if pos and pos == last and (prev is None or math.hypot(pos[0] - prev[0], pos[1] - prev[1]) >= 3):
                return pos
            last = pos
            if not self.ctx.pic.live:
                time.sleep(0.1)
        if fr is not None:
            screen.save_shot(self.ctx.dev, fr)
        raise SkillError(f"cursor not seen standing still inside the area {list(self.area)} (changes there: "
                         f"{found[:4]}). The area must be plain and calm and show the cursor; look at "
                         f"{screen.shot_path(self.ctx.dev)}")


def parse_area(text):
    v = [int(x) for x in text.split(",")]
    if len(v) != 4 or v[2] < 300 or v[3] < 200:
        raise ValueError("--area X,Y,W,H, at least 300x200 px")
    return tuple(v)


def default_area():
    """This PC: the middle of the primary screen."""
    import ctypes
    pc.dpi_aware()
    w, h = ctypes.windll.user32.GetSystemMetrics(0), ctypes.windll.user32.GetSystemMetrics(1)
    return w // 4, h // 4, w // 2, h // 2


def observer_for(ctx, area):
    if ctx.remote:
        return PictureObserver(ctx, area)
    return CursorObserver()


def full_start(ctx, cal, obs, area):
    """The cursor into the middle of the area (remote: home first - the frame there is what the
    picture observer compares with). Returns its position."""
    mx, my = area[0] + area[2] // 2, area[1] + area[3] // 2
    if not ctx.remote:
        local_move(ctx, mx, my)
        return obs.where()
    import screen
    ref = ctx.pic.fresh()
    send(ctx, lambda p: run_batch(p, HOME), retry_safe=True)
    obs.ready(screen.wait_stable(ctx.pic, ref, ctx.ignore, limit_s=2.5))
    mid = target_counts(cal, mx, my)
    send(ctx, lambda p: run_batch(p, steps(mid[0], "x") + steps(mid[1], "y")))
    return obs.where()


def measure_pointer(ctx, cal, obs, area):
    """Runs of packets inside the area, each measured from where the last one ended and each
    starting with a 1-count packet (whatever moved the pointer before, it then behaves the
    same): 8-count steps (the scale), equal packets of other speeds along both axes, one fast
    packet right after a slow one (Windows remembers the packet before), diagonal packets (how
    the target measures a packet's speed). Each run is as long as the area allows, at most 150
    packets. The fastest packets also go back and forth in legs, each measured, so that their
    output is known from thousands of pixels of travel, not from one or two packets (a long move across the
    screen is mostly such packets). Returns (pointer, report, (gx, gy), position)."""
    import ballistics
    ax, ay, aw, ah = area
    dims = (aw, ah)
    pos = full_start(ctx, cal, obs, area)
    runs = []

    def room(axis, sign):
        lo, size = (ax, aw) if axis == 0 else (ay, ah)
        return (lo + size - 30 - pos[axis]) if sign > 0 else (pos[axis] - lo - 4)

    def toward(axis):
        return 1 if room(axis, 1) >= room(axis, -1) else -1

    def along(axis, sign, k, n=1):
        return [sign * k, 0, n] if axis == 0 else [0, sign * k, n]

    def run(seq):
        nonlocal pos
        moves = [{"act": "mouse_move", "dx": dx, "dy": dy} for dx, dy, n in seq for _ in range(n)]
        send(ctx, lambda p: run_batch(p, moves))
        new = obs.where(prev=pos)
        d = (new[0] - pos[0], new[1] - pos[1])
        pos = new
        runs.append({"seq": seq, "px": list(d)})
        desc = " ".join((f"(after {dx:+d},{dy:+d})" if n == 0 else f"{dx:+d},{dy:+d}" + (f"x{n}" if n > 1 else ""))
                        for dx, dy, n in seq)
        print(f"  {desc:36} -> {d[0]:+5d},{d[1]:+5d} px", file=sys.stderr)
        return d

    scale = ([], [])
    for axis in (0, 1, 0, 1):
        sign = toward(axis)
        span = min(0.6 * dims[axis], room(axis, sign))
        n = max(1, min(RUN_MAX_PACKETS, int(span / (STEP * (cal["gx"], cal["gy"])[axis]))))
        d = run([along(axis, sign, 1), along(axis, sign, STEP, n)])
        scale[axis].append(abs(d[axis]) / (STEP * n + 0.6))
    sc = (sum(scale[0]) / 2, sum(scale[1]) / 2)
    gains = {STEP: 1.0}  # output per count, roughly: only to size the runs
    for s in STEADY_SPEEDS:
        below = [k for k in gains if k < s]
        g_max = min(4.0, 2 * gains[max(below)]) if s > STEP and below else 1.2  # at most that far
        got = []
        for axis in (0, 1):
            sign = toward(axis)
            n = min(RUN_MAX_PACKETS, int(min(0.6 * dims[axis], room(axis, sign)) / (s * g_max * sc[axis])))
            if n < 1:
                continue
            d = run([along(axis, sign, 1), along(axis, sign, s, n)])
            got.append(abs(d[axis]) / sc[axis] / n / s)
        if got:
            gains[s] = sum(got) / len(got)
    # a first model from these runs sizes the rest (diagonal packets: the largest speed metric)
    prov_ptr, _ = ballistics.fit([{"seq": r["seq"], "out": [r["px"][0] / sc[0], r["px"][1] / sc[1]]} for r in runs])
    prov = ballistics.Model(dict(prov_ptr, speed_metric="max_plus_half_min"))

    def longest(first, packet, limit, most=RUN_MAX_PACKETS):
        """How many `packet`s after `first` stay within limit (px per axis), with 15 % to spare."""
        o1 = prov.predict([first, packet + [1]])
        o2 = prov.predict([first, packet + [2]])
        n = most
        for i in (0, 1):
            per = abs(o2[i] - o1[i]) * 1.15 * sc[i]
            if per > 0:
                n = min(n, 1 + int((limit[i] - abs(o1[i]) * 1.15 * sc[i]) // per))
            elif abs(o1[i]) * 1.15 * sc[i] > limit[i]:
                n = 0
        return n

    for a in JUMPS:
        axis = 0 if max(room(0, 1), room(0, -1)) / sc[0] >= max(room(1, 1), room(1, -1)) / sc[1] else 1
        sign = toward(axis)
        lim = [1e9, 1e9]
        lim[axis] = min(0.85 * dims[axis], room(axis, sign))
        for b in (127, 64, 32):
            seq = [along(axis, sign, 1)] + ([along(axis, sign, a)] if a != 1 else [])
            if longest(seq[-1], along(axis, sign, b)[:2], lim, 1) >= 1:
                run(seq + [along(axis, sign, b)])
                break
    for s in SHUTTLE_SPEEDS:
        per = [prov.o_of(s) * sc[i] * 1.1 for i in (0, 1)]  # px per steady packet, 10 % to spare
        axis = max((0, 1), key=lambda i: dims[i] / per[i])
        # First to the far side (8-count packets), so that the legs span the area, ending with a
        # packet in the segment of s: then the target's memory makes every leg packet move Y(s).
        sign = toward(axis)
        k = min(s, int(prov.breaks[prov.seg(s)]) + 2)
        n8 = max(1, int((room(axis, sign) - 10 - prov.o_of(k) * sc[axis] * 1.1) / (STEP * sc[axis] * 1.05)))
        run([along(axis, sign, 1), along(axis, sign, STEP, n8), along(axis, sign, k)])
        before, travel = along(axis, sign, k, 0), 0  # the packet before a leg
        for _ in range(SHUTTLE_LEGS):
            n = int(room(axis, -sign) / per[axis])
            if travel >= SHUTTLE_PX or n < 1:
                break
            sign = -sign
            travel += abs(run([before, along(axis, sign, s, n)])[axis])
            before = along(axis, sign, s, 0)
    for a, b in DIAG_PACKETS:
        sgn = (toward(0), toward(1))
        lim = [min(0.6 * dims[i], room(i, sgn[i])) for i in (0, 1)]
        n = longest([sgn[0], 0, 1], [sgn[0] * a, sgn[1] * b], lim)
        if n >= 1:
            run([[sgn[0], 0, 1], [sgn[0] * a, sgn[1] * b, n]])

    pointer, rep2, g = fit_runs(runs, sc)
    return pointer, rep2, g, pos


def fit_runs(runs, sc):
    """The pointer model and scale from measured runs [{"seq", "px"}] in the order they were
    made (sc: a first scale, px per reference count). Returns (pointer, report, (gx, gy))."""
    import ballistics

    def in_ref(g, key="px"):
        return [{"seq": r["seq"], "out": [r[key][0] / g[0], r[key][1] / g[1]]} for r in runs]

    last = [1, 1]  # full_start moved right and down
    for r in runs:  # which runs turned back against the motion before them (per axis)
        r["rev"] = [0, 0]
        for a in (0, 1):
            moved = [(dx, dy)[a] for dx, dy, n in r["seq"] if n > 0 and (dx, dy)[a]]
            if moved:
                first, end = (1 if moved[0] > 0 else -1), (1 if moved[-1] > 0 else -1)
                r["rev"][a] = first if first != last[a] else 0
                last[a] = end

    pointer, rep = ballistics.fit(in_ref(sc))
    model = ballistics.Model(pointer)
    # the scale again, from every run with the model (first packets included)
    g, h = scale_and_hysteresis(runs, model)
    g = [g[a] if g[a] else sc[a] * rep["scale"] for a in (0, 1)]
    hys = [h, h]
    for r in runs:  # what turning back lost goes back into the runs the curve is fitted to
        r["px_fit"] = [r["px"][a] + h * r["rev"][a] for a in (0, 1)]
    pointer, rep2 = ballistics.fit(in_ref(g, "px_fit"), fixed=(rep["metric"], rep["history"], rep["breaks"]))
    g = (g[0] * rep2["scale"], g[1] * rep2["scale"])
    rep2["fits"] = rep["fits"]
    rep2["hysteresis"] = [round(h, 2) for h in hys]
    rep2["runs"] = [[r["seq"], r["px"]] for r in runs]
    rep2["first_scale"] = [round(v, 6) for v in sc]  # `calibrate refit` starts from it again
    return pointer, rep2, g


def scale_and_hysteresis(runs, model):
    """Picture px per reference count (x, y) and what a run loses when it turns back (px, the
    same on both axes): least squares  px = g * predicted - h * rev  over all runs. Targets that
    keep a sub-pixel remainder of the pointer position and truncate it (Windows) lose up to 1 px
    there; runs back and forth would otherwise make the gain look ~0.1-0.5 % low. One h for both
    axes: the long legs measure it on one axis, the short runs on the other could not.
    Returns ([gx or None, gy or None], h)."""
    import selfcal
    rows = []
    for r in runs:
        pr = model.predict(r["seq"])
        for a in (0, 1):
            if abs(pr[a]) > 0.5:
                c = {a: pr[a]}
                if r["rev"][a]:
                    c[2] = -float(r["rev"][a])
                rows.append((c, float(r["px"][a]), 1.0))
    have = [any(a in c for c, _, _ in rows) for a in (0, 1)]
    pri = [(a, 1.0, 1e3) for a in (0, 1) if not have[a]]
    x, _, _ = selfcal._lsq(3, rows, pri + [(2, 0.5, 5.0)])
    if not -0.5 <= x[2] <= 2.0:  # not what a remainder does: the plain scale
        x, _, _ = selfcal._lsq(3, rows, pri + [(2, 0.0, 1e-6)])
    return [x[0] if have[0] else None, x[1] if have[1] else None], x[2]


def check_moves(ctx, cal, obs, area, pos, n_fast=6, n_natural=2, seed=1):
    """Planned moves between points of the area: where the cursor ended against where the
    model said (px). Returns (summary, position)."""
    import random
    import ballistics
    rnd = random.Random(seed)
    model = pointer_model(cal)
    moves = []
    for i in range(n_fast + n_natural):
        mode = "fast" if i < n_fast else "natural"
        for _ in range(100):
            tx = rnd.randint(area[0] + 10, area[0] + area[2] - 35)
            ty = rnd.randint(area[1] + 10, area[1] + area[3] - 35)
            if math.hypot(tx - pos[0], ty - pos[1]) >= 80:
                break
        st, end = ballistics.plan(model, (tx - pos[0]) / cal["gx"], (ty - pos[1]) / cal["gy"], mode)
        t0 = time.time()
        send(ctx, lambda p: run_batch(p, st))
        ms = round(1000 * (time.time() - t0))
        new = obs.where(prev=pos)
        ex = new[0] - (pos[0] + end[0] * cal["gx"])
        ey = new[1] - (pos[1] + end[1] * cal["gy"])
        dist = math.hypot(new[0] - pos[0], new[1] - pos[1])
        moves.append({"mode": mode, "px": round(dist), "packets": len(st), "send_ms": ms,
                      "err_px": [round(ex, 1), round(ey, 1)], "ok": math.hypot(ex, ey) <= CHECK_PX + CHECK_REL * dist})
        print(f"  check {mode:7} {moves[-1]['px']:4d} px in {len(st):3d} packets: off {ex:+.1f},{ey:+.1f} px",
              file=sys.stderr)
        pos = new
    mags = [math.hypot(*m["err_px"]) for m in moves]
    return {"moves": moves, "max_err_px": round(max(mags), 1), "ok": all(m["ok"] for m in moves),
            "rms_px": round(math.sqrt(sum(e * e for e in mags) / len(mags)), 2)}, pos


def cmd_calibrate_full(ctx, a):
    area = pop_opt(a, "--area")
    name = pop_opt(a, "--save")
    t0 = time.time()
    begin_input(ctx)
    pc.forget_cursor(ctx.dev)
    if ctx.remote:
        if not area:
            raise ValueError("calibrate --full needs --area X,Y,W,H on a remote target: a plain, calm part of "
                             "the picture (an empty document or canvas, the desktop), at least 300x200 px, "
                             "where the cursor keeps one shape")
        cal = need_cal(ctx)
        area = parse_area(area)
    else:
        area = parse_area(area) if area else default_area()
        cal = {"origin": [0, 0], "gx": 1.0, "gy": 1.0, "step": STEP}
    obs = observer_for(ctx, area)
    print(f"measuring the pointer in {list(area)} ({obs.kind}):", file=sys.stderr)
    pointer, report, sc, pos = measure_pointer(ctx, cal, obs, area)
    new = dict(cal, format=CAL_FORMAT, gx=round(sc[0], 5), gy=round(sc[1], 5), pointer=pointer, how="full",

               measured_with=obs.kind, area=list(area), source=ctx.pic.spec if ctx.remote else "cursor",
               date=time.strftime("%Y-%m-%d %H:%M:%S"), fit=report, hysteresis=report.get("hysteresis"))
    new.pop("pointer_from", None)
    check, _ = check_moves(ctx, new, obs, area, pos)
    new["check"] = check
    pc.save_cal(ctx.dev, new)
    pc.forget_cursor(ctx.dev)
    res = {"ok": True, "gx": new["gx"], "gy": new["gy"], "pointer": pointer,
           "fit": {k: report[k] for k in ("rms", "fits", "worst_runs")}, "hysteresis": report.get("hysteresis"),
           "check": {k: check[k] for k in ("ok", "max_err_px", "rms_px")}, "seconds": round(time.time() - t0, 1)}
    if name:
        res["saved"] = str(save_profile(new, name))
    out(res)
    return 0


def cmd_calibrate_refit(ctx):
    """The pointer model and scale fitted again from the runs `calibrate --full` stored (no
    input): a calibration made by an older version gets what the fit learnt since."""
    cal = pc.load_cal(ctx.dev)
    runs = [{"seq": q, "px": px} for q, px in ((cal or {}).get("fit") or {}).get("runs", [])]
    if not runs:
        raise SkillError(f"{ctx.dev.name}: no stored runs to fit again - `calibrate --full` first")
    pointer, report, g = fit_runs(runs, tuple(cal["fit"].get("first_scale") or (cal["gx"], cal["gy"])))
    old = {"gx": cal["gx"], "gy": cal["gy"], "rms": (cal.get("fit") or {}).get("rms")}
    new = dict(pc.stored(cal), gx=round(g[0], 5), gy=round(g[1], 5), pointer=pointer, fit=report,
               hysteresis=report.get("hysteresis"), refit=time.strftime("%Y-%m-%d %H:%M:%S"))
    pc.save_cal(ctx.dev, new)
    pc.forget_cursor(ctx.dev)
    out({"ok": True, "before": old, "gx": new["gx"], "gy": new["gy"], "rms": report["rms"],
         "hysteresis": new["hysteresis"], "note": "`calibrate verify` checks it on the target"})
    return 0


def cmd_calibrate_verify(ctx, a):
    cal = need_cal(ctx) if ctx.remote else pc.load_cal(ctx.dev)
    if not pointer_model(cal):
        raise SkillError("no pointer model in the calibration: `calibrate --full` (or `calibrate load`) first")
    area = pop_opt(a, "--area")
    area = parse_area(area) if area else tuple(cal.get("area") or ())
    if len(area) != 4:
        raise ValueError("calibrate verify --area X,Y,W,H")
    n = int(pop_opt(a, "--moves") or 4)
    begin_input(ctx)
    pc.forget_cursor(ctx.dev)
    obs = observer_for(ctx, area)
    pos = full_start(ctx, cal, obs, area)
    check, _ = check_moves(ctx, cal, obs, area, pos, n_fast=n, n_natural=1, seed=int(time.time()))
    pc.forget_cursor(ctx.dev)
    ok = check["ok"]
    out({"ok": ok, "check": check, **({} if ok else {"hint": "the target's pointer settings, the converter or "
                                                    "the picture changed: `calibrate --full` again"})})
    return 0 if ok else 1


def profile_path(name):
    if name.lower().endswith(".json") or "/" in name or "\\" in name:
        return Path(name)
    return pc.state_dir() / "profiles" / f"{name}.json"


def save_profile(cal, name):
    path = profile_path(name)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = dict(pc.stored(cal), format=CAL_FORMAT, name=path.stem, saved=time.strftime("%Y-%m-%d %H:%M:%S"))
    path.write_text(json.dumps(data, indent=1), encoding="utf-8")
    return path


def cmd_calibrate_profiles(ctx, sub, a):
    if sub == "show":
        out(pc.load_cal(ctx.dev) or {"calibration": None})  # as stored
        return 0
    if sub == "list":
        rows = []
        for f in sorted((pc.state_dir() / "profiles").glob("*.json")):
            try:
                d = json.loads(f.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            rows.append({"name": f.stem, "date": d.get("date"), "with": d.get("measured_with") or d.get("how"),
                         "source": d.get("source"), "metric": (d.get("pointer") or {}).get("speed_metric"),
                         "memory": (d.get("pointer") or {}).get("history"),
                         "check_max_err_px": (d.get("check") or {}).get("max_err_px")})
        out({"profiles": rows, "folder": str(pc.state_dir() / "profiles")})
        return 0
    if not a:
        raise ValueError(f"calibrate {sub} NAME|FILE.json" + (" [--pointer-only]" if sub == "load" else ""))
    if sub == "save":
        cal = pc.load_cal(ctx.dev)
        if not cal:
            raise SkillError(f"{ctx.dev.name}: no calibration to save")
        out({"ok": True, "saved": str(save_profile(cal, a[0]))})
        return 0
    only = bool(pop_opt(a, "--pointer-only", has_value=False))
    path = profile_path(a[0])
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise SkillError(f"cannot read the profile {path}: {e}")
    if data.get("format") != CAL_FORMAT:
        raise SkillError(f"{path}: not a {CAL_FORMAT} profile")
    if only:
        cal = pc.load_cal(ctx.dev)
        if not cal or not data.get("pointer"):
            raise SkillError("--pointer-only needs a calibration of the picture here (`calibrate`) and a "
                             "pointer model in the profile")
        cal["pointer"] = data["pointer"]
        cal["pointer_from"] = f"{data.get('name')} ({data.get('date')})"
    else:
        cal = {k: v for k, v in data.items() if k not in ("name", "saved")}
        cal["loaded_from"] = str(path)
    cal["date"] = time.strftime("%Y-%m-%d %H:%M:%S")  # a new calibration: the old cursor position is void
    pc.save_cal(ctx.dev, cal)
    pc.forget_cursor(ctx.dev)
    out({"ok": True, "loaded": str(path), "pointer_only": only,
         "note": "check it on this target with `calibrate verify` before relying on it"})
    return 0


# ---- drag: button down at the first point, straight lines through the others -------------

def cmd_drag(ctx):
    a = list(ctx.args)
    button = pop_opt(a, "--button") or "left"
    if button not in ("left", "right", "middle") or len(a) < 4 or len(a) % 2:
        raise ValueError("drag X1 Y1 X2 Y2 [X3 Y3 ...] [--button left|right|middle]")
    pts = [(int(a[i]), int(a[i + 1])) for i in range(0, len(a), 2)]
    return drag_remote(ctx, pts, button) if ctx.remote else drag_local(ctx, pts, button)


def held(ctx, button, fn):
    """Button down, fn(), button up - the up also when fn fails."""
    send(ctx, lambda p: p.mouse_button(button, True))
    try:
        res = fn()
    except BaseException:
        try:
            send(ctx, lambda p: p.mouse_button(button, False))
        except Exception as e:  # noqa: BLE001 - the first error matters more
            print(f"WARNING: button up not confirmed ({e}): `button {button} up`", file=sys.stderr)
        raise
    send(ctx, lambda p: p.mouse_button(button, False))
    return res


def drag_local(ctx, pts, button):
    begin_input(ctx)
    if not ctx.no_guard:  # the whole path over the expected program, not only where it starts
        check_points(ctx, pts)
    pos, _ = local_move(ctx, *pts[0])
    if abs(pos[0] - pts[0][0]) > 2 or abs(pos[1] - pts[0][1]) > 2:
        raise GuardError(f"cursor ended at {pos}, not {pts[0]}: the button was not pressed")
    if not ctx.no_guard:
        check_under_cursor(ctx)
    gain = [1.0]
    cal = pc.load_cal(ctx.dev)
    model = pointer_model(cal) if ctx.mode != "axis" else None
    ends = held(ctx, button, lambda: [send(ctx, lambda p, pt=pt: local_line(p, pt, gain, 2, model, cal, ctx.mode or "steady",
                                                                        ctx.bounds)[0])
                                      for pt in pts[1:]])
    ok = all(abs(e[0] - pt[0]) <= 2 and abs(e[1] - pt[1]) <= 2 for e, pt in zip(ends, pts[1:]))
    out({"ok": ok, "drag": pts, "ends": ends, "button": button})
    return 0 if ok else 1


def check_points(ctx, pts):
    if not ctx.expect:
        raise GuardError(f"{ctx.dev.name} drives THIS PC: drag needs --expect <program.exe>")
    import focus
    for x, y in pts:
        owner = focus.owner_at(x, y)
        if owner != pc.norm_exe(ctx.expect):
            raise GuardError(f"ABORT: at {x},{y} is {owner or 'nothing'}, not {ctx.expect}. Nothing was sent.")


def local_line(p, pt, gain, tol=2, model=None, cal=None, mode=None, bounds=None):
    """This PC: straight line from the real cursor to pt, then corrections from the real cursor
    position. The main move aims short (3 % with a pointer model, else 5 %): a correction that
    goes on in the same direction draws nothing visible, an overshoot draws a spur back.
    gain[0] (px per count) is learnt from main moves only - short corrections move less per
    count and would spoil it. Returns (position, moves)."""
    from bench_cursor import cursor
    for i in range(8):
        x, y = cursor()
        ex, ey = pt[0] - x, pt[1] - y
        if abs(ex) <= tol and abs(ey) <= tol:
            break
        if i == 0 and model is not None and math.hypot(ex, ey) > 20:
            import ballistics
            side = ballistics.arc_side((x, y), pt, bounds)
            run_batch(p, ballistics.plan(model, 0.97 * ex / cal["gx"], 0.97 * ey / cal["gy"], mode or "fast",
                                         side=side)[0])
            time.sleep(0.05)
            continue
        f = 0.95 / gain[0] if i == 0 else 1 / gain[0]
        dx, dy = round(ex * f), round(ey * f)
        dx = dx or (1 if ex > tol else -1 if ex < -tol else 0)
        dy = dy or (1 if ey > tol else -1 if ey < -tol else 0)
        run_batch(p, line_steps(dx, dy, STEP))
        time.sleep(0.05)
        nx, ny = cursor()
        moved, sent = math.hypot(nx - x, ny - y), math.hypot(dx, dy)
        if i == 0 and sent >= 40 and moved:
            gain[0] = max(0.3, min(4.0, moved / sent))
    return cursor(), i


def drag_remote(ctx, pts, button):
    import selfcal
    before = begin_input(ctx, click=True, cursor_check=False)  # it positions the cursor itself
    if before is None:
        before = ctx.pic.fresh()
    cal = need_cal(ctx)
    last = target_counts(cal, *pts[-1])
    ctx.precise = True  # a drawn line starts on its pixel
    frame, box, how = remote_position(ctx, cal, before, *pts[0], verify=True)
    cursor_not_seen(ctx, frame, box, *pts[0], "the button was not pressed", how)
    st = pc.load_cursor_state(ctx.dev, cal) or {}
    at, turn = (tuple(st["hot"]) if st.get("hot") else pts[0]), st.get("dir")
    pc.forget_cursor(ctx.dev)
    plans = []
    for e in pts[1:]:  # each line starts where the previous one is planned to end
        moves, _ = plan_px(cal, at, e, ctx.mode or "steady", ctx.bounds, turn=turn, line=True)
        plans.append(moves)
        turn = selfcal.last_dir(moves, turn)
        at = e
    held(ctx, button, lambda: [send(ctx, lambda p, m=m: run_batch(p, m)) for m in plans])
    pc.save_cursor(ctx.dev, cal, last, dir=turn)
    return after_input(ctx, frame, {"ok": True, "drag": pts, "button": button, "moved": how}, limit_s=2.0)


# ---- keyboard, clicks, batch -----------------------------------------------------------

WIN_PATH_ESC = r"(?:[A-Za-z]:|\\\\[\w$.-]+)(?:\\(?!\\)[^\\\s]*)*?\\(?!\\)[nt]"  # C:\x\temp, \\srv\new


def read_text(args, force=False):
    """TEXT after the options; `--` ends the options (a text that starts with - or holds -e)."""
    text_args = []
    if "--" in args:
        i = args.index("--")
        text_args, args[:] = args[i + 1:], args[:i]
    src = pop_opt(args, "--file")
    escapes = pop_opt(args, "-e", has_value=False)
    args += text_args
    if src is not None:
        if args:
            raise SkillError("type: give TEXT or --file, not both")
        return sys.stdin.read() if src == "-" else Path(src).read_text(encoding="utf-8")
    if not args:
        raise SkillError("type: no text")
    text = " ".join(args)
    if escapes:
        import re
        m = re.search(WIN_PATH_ESC, text)
        if m and not force:
            raise ValueError(f"type -e: {m.group(0)!r} looks like a Windows path, and -e would turn its \\n or \\t "
                             "into a line break or a tab. Drop -e, write the backslash twice, or --force. Nothing was typed.")
        text = text.replace("\\\\", "\0").replace("\\n", "\n").replace("\\t", "\t").replace("\0", "\\")
    return text


DEAD_DELAY_MS = 0  # --dead-delay default: pause after a dead key and after the key that completes it (off)


def cmd_type(ctx):
    args = list(ctx.args)
    lay = pop_opt(args, "--layout") or ctx.dev.layout
    delay = int(pop_opt(args, "--char-delay") or 0)
    dead_delay = int(pop_opt(args, "--dead-delay") or DEAD_DELAY_MS)
    dry = pop_opt(args, "--dry-run", has_value=False)
    review = pop_opt(args, "--review", has_value=False)
    text = read_text(args, force=ctx.force)
    table = layout.load(lay) if lay != "us" else None
    st = layout.strokes(text, table) if table else None  # unknown characters: refused here
    dead = layout.dead_strokes(table) if table else set()
    if dry:
        out({"layout": lay, "chars": len(text), "strokes": st or "firmware US mapping"})
        return 0
    before = begin_input(ctx, keys=True)
    lis = host_listener(ctx) if st is not None else None
    t0 = time.monotonic()
    if st is None:
        send(ctx, lambda p: [p.type(text[i:i + 2000], char_delay_ms=delay) for i in range(0, len(text), 2000)])
    else:
        st0 = ctx.p.status()  # Caps Lock and the event counters send() needs: one request
        caps = bool(st0.get("keyboard", {}).get("leds", {}).get("caps"))
        chunks = layout.batches(st, delay, caps, max_steps=CHUNK, dead=dead,
                                dead_delay_ms=dead_delay)  # each one releases what it pressed
        send(ctx, lambda p: run_chunks(p, chunks), before=events(ctx.p, st0))
    res = {"ok": True, "layout": lay, "chars": len(text), "ms": round(1000 * (time.monotonic() - t0))}
    if st is not None:
        res["esp"] = kb_delivery(ctx, st0, chunks)
        if lis is not None:
            res["esp"]["host"] = host_count(lis, res["esp"].get("events", 0))
        if res["esp"].get("missing") or res["esp"].get("dropped"):
            res["ok"] = False
            res["warning"] = ("the ESP did not deliver every key event: the text is INCOMPLETE. Look at the picture, "
                              "delete what was typed and type it again")
        elif lis is not None and res["esp"]["host"] != res["esp"].get("events", 0):
            res["ok"] = False
            more = res["esp"]["host"] > res["esp"].get("events", 0)
            res["warning"] = (f"the ESP delivered {res['esp']['events']} key events but Windows got "
                              f"{res['esp']['host']} from the converter: "
                              + ("a key stuck down in the converter and repeated (e.g. RRRR, ____)" if more else
                                 "lost in the converter or on USB")
                              + " - the text is WRONG. Look, delete it and type it again")
        elif res["esp"].get("stalls") and lis is None:
            res["ok"] = False
            res["warning"] = (f"the host held the ESP back {res['esp']['stalls']}x ({res['esp']['stall_ms']} ms) while "
                              "typing - a PS2-04H converter drops key events or leaves a key repeating around such a "
                              "stall: the text is probably WRONG. Look at the picture; delete and type it again if so")
        elif res["esp"].get("stalls"):
            res["note"] = "the host held the ESP back while typing, but Windows got every event from the converter"
    if review and ctx.remote:
        pc.need_look(ctx.dev, "typed text waits for a check (type --review)")
        res["review"] = "the next key or click is refused until `screen shot`: read the text in it first"
    if st is not None:
        res["strokes"] = len(st)
        n_dead = sum(1 for x in st if x in dead)
        if n_dead and dead_delay:
            res["dead_keys"] = f"{n_dead} (each and the key after it wait {max(dead_delay, delay)} ms)"
    if not ctx.remote and ctx.expect and not ctx.no_guard:
        exe, title = pc.foreground()
        if (exe or "").lower() != pc.norm_exe(ctx.expect):
            res["warning"] = f"focus moved to {exe} - {title!r} while typing"
    return after_input(ctx, before, res)


def host_listener(ctx):
    """The converter is plugged into THIS PC: a Raw Input listener that counts its keyboard events
    (what Windows got, whatever window has the focus). None elsewhere or if it cannot start."""
    try:
        if not ctx.dev.converter_here():
            return None
        from rawinput import Listener
        return Listener("keyboard", ctx.dev.converter_vid)
    except Exception as e:  # noqa: BLE001 - only the check is missing
        print(f"note: Raw Input count not available ({e})", file=sys.stderr)
        return None


def host_count(lis, expect, wait_s=1.5):
    """Raw Input events from the converter once they stop coming (or `expect` of them arrived)."""
    end = time.monotonic() + wait_s
    n = -1
    while time.monotonic() < end:
        if len(lis.events) >= expect:
            time.sleep(0.15)  # anything after the expected ones
            break
        if len(lis.events) == n:
            time.sleep(0.3)
            if len(lis.events) == n:
                break
        n = len(lis.events)
        time.sleep(0.1)
    return len(lis.events)


def kb_delivery(ctx, st0, chunks, wait_s=5.0):
    """The ESP's keyboard counters across a `type`: events it delivered against the events the
    batches hold (kb_tap = make + break), and its aborted transfers and dropped events. All
    delivered and a character still missing on the screen = lost behind the ESP (converter, host)."""
    expected = sum(2 if a.get("act") == "kb_tap" else 1 for ch in chunks for a in ch
                   if a.get("act") in ("kb_tap", "kb_down", "kb_up"))

    def stats(st):
        port = st.get("keyboard", {}).get("port", {})
        return port.get("queued", 0), port.get("stats", {})
    _, s0 = stats(st0)
    end = time.monotonic() + wait_s
    try:
        while True:
            q, s1 = stats(ctx.p.status())
            if not q or time.monotonic() > end:
                break
            time.sleep(0.2)
    except Exception as e:  # noqa: BLE001 - the text went out; only the check is missing
        return {"check": f"counters not readable ({e})"}
    d = {k: s1.get(k, 0) - s0.get(k, 0) for k in ("events", "tx_aborts", "dropped", "stalls", "stall_ms")}
    res = {"events": d["events"], "expected": expected}
    if d["stalls"]:  # firmware 2.3.5+: the host held the ESP back >= 100 ms with keys pending
        res["stalls"], res["stall_ms"] = d["stalls"], d["stall_ms"]
    if d["tx_aborts"]:
        res["tx_aborts"] = d["tx_aborts"]  # the host interrupted a byte; the firmware sends it again
    if d["dropped"]:
        res["dropped"] = d["dropped"]
    if q:
        res["queued"] = q
    if d["events"] < expected:
        res["missing"] = expected - d["events"]
    return res


def cmd_keys(ctx, cmd):
    if not ctx.args:
        raise ValueError(f"{cmd}: which key?")
    before = begin_input(ctx, keys=True)
    k = ctx.args[0]
    fn = {"tap": lambda p: p.kb_tap(k), "down": lambda p: p.kb_down(k), "up": lambda p: p.kb_up(k),
          "hotkey": lambda p: p.hotkey(k.split("+"))}[cmd]
    r = send(ctx, fn)
    return after_input(ctx, before, dict(r or {}, ok=True, **{cmd: k}))


def cmd_mouse(ctx, cmd):
    a = ctx.args
    if cmd == "move":
        if not a:
            raise ValueError("move DX DY [WHEEL]")
        dx, dy = int(a[0]), int(a[1]) if len(a) > 1 else 0
        wheel = int(a[2]) if len(a) > 2 else 0
        before = begin_input(ctx)
        pc.forget_cursor(ctx.dev)  # raw counts: acceleration makes the end point unknown
        r = send(ctx, lambda p: p.mouse_move(dx, dy, wheel))
        return after_input(ctx, before, dict(r or {}, ok=True), limit_s=1.5)
    if cmd == "home":
        corner = a[0] if a else "top_left"
        before = begin_input(ctx)
        pc.forget_cursor(ctx.dev)
        r = send(ctx, lambda p: p.mouse_home(corner), retry_safe=True)
        cal = pc.load_cal(ctx.dev) if ctx.remote and corner == "top_left" else None
        if cal:
            pc.save_cursor(ctx.dev, cal, (0, 0))

        def hook(cur, result):
            if cal and not _home_seen(ctx, cur, before, cal):
                result["note"] = ("nothing changed at the home corner: the cursor was there already, or that corner "
                                  "lies on a monitor the picture does not show (`find` locates the cursor)")
        return after_input(ctx, before, dict(r or {}, ok=True), limit_s=1.5, hook=hook)
    if cmd == "click":
        at = None
        if "--at" in a:
            i = a.index("--at")
            if len(a) < i + 3:
                raise ValueError("click [BUTTON [COUNT]] --at X Y")
            at = (int(a[i + 1]), int(a[i + 2]))
            del a[i:i + 3]
        button = a[0] if a else "left"
        count = int(a[1]) if len(a) > 1 else 1
        if at:
            check_click_at(ctx, at)
        before = begin_input(ctx, click=True)
        r = send(ctx, lambda p: p.mouse_click(button, count=count))
        return after_input(ctx, before, dict(r or {}, ok=True))
    if len(a) < 2 or a[1] not in ("down", "up"):
        raise ValueError("button BUTTON down|up")
    before = begin_input(ctx, click=a[1] == "down")
    r = send(ctx, lambda p: p.mouse_button(a[0], a[1] == "down"))
    return after_input(ctx, before, dict(r or {}, ok=True))


CLICK_AT_TOL = 3  # px: click --at - how far the cursor's last known tip may be from X,Y


def check_click_at(ctx, at):
    """click --at X Y: the cursor must stand there - remote: where it was last seen (rel, at, find),
    and begin_input() then refuses when that place changed since; this PC: the real cursor."""
    tol = ctx.tolerance if ctx.tolerance is not None else CLICK_AT_TOL
    if ctx.remote:
        hot = last_hot(ctx)
        if hot is None:
            raise GuardError(f"click --at {at[0]} {at[1]}: where the cursor is, is not known (no rel/at/find since, "
                             "or it was moved). Nothing was clicked; use `at X Y` or `find` first.")
    else:
        import focus
        pc.dpi_aware()
        hot = focus.cursor_pos()
    if abs(hot[0] - at[0]) > tol or abs(hot[1] - at[1]) > tol:
        raise GuardError(f"click --at {at[0]} {at[1]}: the cursor is at {round(hot[0])},{round(hot[1])}, not within "
                         f"{tol} px. Nothing was clicked.")


REACT_THR = 24      # gray difference above which a reference pixel counts as different (as hdmi-capture)
REACT_RECT_KEY = "hdmi-capture rect"  # PNG text a `hdmi_capture.py crop` writes: X,Y,W,H in the card's frame


def react_ref(ctx, base, spec):
    """One reference of a react wait step -> (name, x, y, gray image) in picture coordinates.
    Position: the step's "at" [x, y], else the crop note hdmi-capture wrote (card-frame
    coordinates, picture_crop taken off), else a reference as big as the picture."""
    from PIL import Image
    name, at = (spec, None) if isinstance(spec, str) else (spec.get("ref"), spec.get("at"))
    path = Path(name) if Path(name).is_absolute() else base / name
    try:
        im = Image.open(path)
        im.load()
    except OSError as e:
        raise SkillError(f"react: reference {path} cannot be read ({e})")
    if at is None:
        note = (getattr(im, "text", None) or {}).get(REACT_RECT_KEY)
        if note:
            x, y = (int(v) for v in note.split(",")[:2])
            crop = getattr(ctx.pic, "crop", None)
            if crop:
                x, y = x - crop[0], y - crop[1]
            at = (x, y)
        else:
            at = (0, 0)
    return path.name, int(at[0]), int(at[1]), im.convert("L")


def react_diff(frame, ref):
    """% of the reference's pixels that differ in the frame (None: the region is outside the frame)."""
    from PIL import ImageChops
    _, x, y, img = ref
    w, h = img.size
    if x < 0 or y < 0 or x + w > frame.size[0] or y + h > frame.size[1]:
        return None
    region = frame.crop((x, y, x + w, y + h)).convert("L")
    hist = ImageChops.difference(region, img).histogram()
    return 100.0 * sum(hist[REACT_THR + 1:]) / (w * h)


def cmd_react(ctx):
    """react FILE|-: steps in one process, no settling wait between them - for screens that
    stay only a few seconds (boot menus, BIOS prompts). Steps (JSON list):
      {"wait": REF | [REF, ...], "timeout": S, "tolerance": PCT, "else": [steps], "optional": true}
          REF = "file.png" (an `hdmi_capture.py crop` keeps its position) or {"ref": F, "at": [X, Y]}
          timeout: run "else" (if any) and wait once more; still nothing -> exit 5 unless optional
      {"tap": KEY}  {"hotkey": "a+b"}  {"sleep": S}"""
    if not ctx.args:
        raise ValueError("react FILE|-  (JSON list of steps, see ps2.py --help)")
    src = ctx.args[0]
    text = sys.stdin.read() if src == "-" else Path(src).read_text(encoding="utf-8-sig")
    base = Path.cwd() if src == "-" else Path(src).resolve().parent
    steps = json.loads(text)
    if not isinstance(steps, list) or not steps:
        raise ValueError("react: the file must hold a JSON list of steps")
    ctx.dev.check_target(ctx.ignore_target)
    if not ctx.remote or not ctx.pic.available():
        raise SkillError("react needs a remote profile with a picture source (it waits for the picture)")
    why = ctx.pic.check()
    if why:
        raise SkillError(f"react: {why}")
    pc.take_lock(ctx.dev)
    kb_gap(ctx)
    t0 = time.time()
    log = []

    def note(**kw):
        kw["t"] = round(time.time() - t0, 2)
        log.append(kw)
        print(json.dumps(kw, ensure_ascii=False), file=sys.stderr, flush=True)

    def wait(step):
        specs = step["wait"] if isinstance(step["wait"], list) else [step["wait"]]
        refs = [react_ref(ctx, base, s) for s in specs]
        tol, limit = float(step.get("tolerance", 1.0)), float(step.get("timeout", 30))
        end, best, frames = time.time() + limit, [None] * len(refs), 0
        while time.time() < end:
            try:
                frame = ctx.pic.fresh()
            except SkillError:  # the card's no-picture output during a mode change: keep waiting
                time.sleep(0.2)
                continue
            frames += 1
            for i, r in enumerate(refs):
                d = react_diff(frame, r)
                if d is not None and (best[i] is None or d < best[i]):
                    best[i] = d
                if d is not None and d <= tol:
                    note(matched=r[0], differ_pct=round(d, 2), frames=frames)
                    return True
        note(timeout=[r[0] for r in refs], best_pct=[None if b is None else round(b, 2) for b in best],
             frames=frames)
        return False

    def run(seq, depth=0):
        for step in seq:
            if "wait" in step:
                if wait(step):
                    continue
                if step.get("else") and depth < 3:
                    note(run="else")
                    if run(step["else"], depth + 1) and wait(step):
                        continue
                if step.get("optional"):
                    continue
                return False
            elif "tap" in step:
                k = step["tap"]
                send(ctx, lambda p: p.kb_tap(k))
                note(tap=k)
            elif "hotkey" in step:
                k = step["hotkey"]
                send(ctx, lambda p: p.hotkey(k.split("+")))
                note(hotkey=k)
            elif "sleep" in step:
                time.sleep(float(step["sleep"]))
            else:
                raise ValueError(f"react: unknown step {step}")
        return True

    ok = run(steps)
    res = {"ok": ok, "steps": log, "s": round(time.time() - t0, 2)}
    try:
        import screen
        res["picture"] = screen.save_shot(ctx.dev, ctx.pic.fresh())
    except Exception as e:  # noqa: BLE001 - the keys went out; only the closing picture is missing
        res["picture_problem"] = str(e)
    out(res)
    return 0 if ok else 5


def cmd_batch(ctx):
    if not ctx.args:
        raise ValueError("batch FILE|-")
    src = ctx.args[0]
    data = json.loads(sys.stdin.read() if src == "-" else Path(src).read_text(encoding="utf-8"))
    st = data["steps"] if isinstance(data, dict) else data
    acts = {s.get("act") for s in st}
    unknown = acts - KEY_ACTS - CLICK_ACTS - MOVE_ACTS - {"mouse_button"}
    if unknown:
        raise ValueError(f"batch: unknown acts {sorted(unknown)}")
    keys = bool(acts & KEY_ACTS)
    clicks = bool(acts & CLICK_ACTS) or any(s.get("act") == "mouse_button" and s.get("down") for s in st)
    if clicks and not ctx.remote:
        keys = True  # the cursor moves inside the batch: only the focus can be checked here
    before = begin_input(ctx, keys=keys, click=clicks and ctx.remote)
    if acts & {"mouse_move", "mouse_home"}:
        pc.forget_cursor(ctx.dev)
    safe = bool(st) and st[0].get("act") == "mouse_home" and acts <= MOVE_ACTS
    r = send(ctx, lambda p: run_batch(p, st), retry_safe=safe)
    return after_input(ctx, before, dict(r, steps=len(st)))


# ---- look -----------------------------------------------------------------------------------

def cmd_devices():
    for d in pc.load_devices():
        try:
            tok = "found" if d.token() else "missing"
        except SkillError as e:
            tok = f"error ({e})"
        here = d.converter_here()
        print(f"{d.name}: host {d.host or '-'}, serial {d.serial or '-'}, target {d.target}"
              f"{' (now ' + d.effective_target() + ')' if d.target == 'auto' else ''}, layout {d.layout}, "
              f"token {tok}, converter on this PC: {'?' if here is None else 'yes' if here else 'no'}")
        if d.target_problem():
            print("    WARNING: " + d.target_problem())
        if d.notes:
            print(f"    {d.notes}")
    return 0


def cmd_fg():
    exe, title = pc.foreground()
    if exe is None:
        print("foreground: only on Windows")
        return 1
    out({"exe": exe, "title": title})
    return 0


def cal_brief(cal):
    """One line about a calibration for doctor (the whole record is in `calibrate show`)."""
    if not cal:
        return "none"
    parts = [cal.get("how", "basic"), "gain %.4f/%.4f px/count" % (cal.get("gx", 0), cal.get("gy", 0))]
    if cal.get("pointer"):
        parts.append("pointer model " + cal["pointer"].get("speed_metric", "?"))
    chk = cal.get("check") or {}
    if chk.get("moves"):
        parts.append("check %s, max %.1f px" % ("ok" if chk.get("ok") else "FAILED", chk.get("max_err_px", 0)))
    if cal.get("date"):
        parts.append(cal["date"])
    return ", ".join(parts) + " (details: calibrate show)"


def cmd_doctor(ctx, active):
    dev = ctx.dev
    addr = dev.address(ctx.serial)
    here = dev.converter_here()
    print(f"device {dev.name}: {addr}, target {dev.target}"
          f"{' -> ' + dev.effective_target() if dev.target == 'auto' else ''}, layout {dev.layout}, "
          f"token {'found' if dev.token() else 'MISSING'}")
    print(f"converter VID_{dev.converter_vid or '?'} on this PC: {'?' if here is None else 'yes' if here else 'no'}")
    warn = []
    if dev.target_problem():
        warn.append(dev.target_problem())
    lk = pc.read_lock(dev)
    if lk:
        mine = lk.get("owner") == pc.session_owner()
        print(f"lock: held by {'this session' if mine else 'ANOTHER session ' + lk.get('owner', '?')[:8]}"
              f"{' (' + lk['note'] + ')' if lk.get('note') else ''}, {int(lk['until'] - time.time())} s left")
    else:
        print("lock: free")
    try:
        why = ctx.pic.check()
        print(f"picture source {ctx.pic.spec}: {'ready' if why is None else why}"
              f"; calibration: {cal_brief(pc.load_cal(dev))}")
        if why is None and ctx.remote:
            size_note(ctx, ctx.pic.fresh())
        tmp = pc.load_ignore(dev)
        if tmp:
            print(f"ignore add regions: {', '.join(r for r, _ in tmp)}")
        if pc.pending_look(dev):
            print(f"look first: {pc.pending_look(dev)['why']} - keys and clicks wait for `screen shot`")
    except SkillError as e:
        print(f"picture source: {e}")
    p = ctx.p
    t0 = time.monotonic()
    try:
        p.ping()
    except Exception as e:  # noqa: BLE001 - report any transport error
        print(f"ping: FAILED ({e})")
        print("  hints: ESP unpowered (converter unplugged), other IP (router's DHCP list), "
              "Wi-Fi settings lost -> try --serial")
        return 1
    print(f"ping: ok {1000 * (time.monotonic() - t0):.0f} ms")
    s = p.status()
    rs = s.get("reset") or {}
    why = f", last start: {rs.get('reason')}" if rs else ""
    if rs.get("epc1"):
        why += f" (exccause {rs.get('exccause')}, epc1 {rs.get('epc1')})"
    print(f"firmware {s.get('version')}, up {s.get('uptime_s')} s{why}, ota {'on' if s.get('ota') else 'off'}")
    w = s.get("wifi", {})
    line = f"wifi: {w.get('mode')} {w.get('status', '')} {w.get('ssid', '')} ip {w.get('ip')}"
    if "rssi" in w:
        line += f", ch {w.get('channel')} rssi {w.get('rssi')} ({w.get('bssid')}), joined in {w.get('connect_ms')} ms"
    line += f", settings {w.get('config')}"
    if w.get("change"):
        line += f", last change {w['change']}" + (f" ({w['change_error']})" if w.get("change_error") else "")
    print(line)
    if isinstance(w.get("rssi"), int) and w["rssi"] < -75:
        warn.append(f"weak Wi-Fi (rssi {w['rssi']}): answers may get lost (exit 5); keep batches small")
    kb, ms = s.get("keyboard", {}), s.get("mouse", {})
    for name, dev_st in (("keyboard", kb), ("mouse", ms)):
        port = dev_st.get("port", {})
        stats = port.get("stats", {})
        print(f"{name}: host bytes [{port.get('host_bytes', '')}], events {stats.get('events')}, "
              f"aborts tx/rx {stats.get('tx_aborts')}/{stats.get('rx_aborts')}, "
              f"rx errors {stats.get('rx_parity_errors', 0) + stats.get('rx_framing_errors', 0)}, "
              f"dropped {stats.get('dropped')}, "
              + (f"host stalls {stats['stalls']} (max {stats.get('stall_max_ms')} ms), " if "stalls" in stats else "")
              + f"lines clk {port.get('clk')} data {port.get('data')}")
        if not port.get("host_bytes"):
            warn.append(f"no host has talked to the {name} port yet: host or converter unpowered / not "
                        "plugged in, or CLK and DATA swapped (`probe`, docs/wiring.md)")
        if dev_st.get("bat_pending"):
            warn.append(f"{name}: BAT still pending (host just powered up?)")
    leds = kb.get("leds", {})
    print(f"keyboard LEDs: caps {leds.get('caps')} num {leds.get('num')} scroll {leds.get('scroll')}, "
          f"scanning {kb.get('scanning')}, event gap {kb.get('event_gap_ms')} ms")
    print(f"mouse: reporting {ms.get('reporting')}, ID {ms.get('device_id')} "
          f"(0 plain, 3 wheel, 4 wheel + buttons 4/5), rate {ms.get('sample_rate')}")
    if not ms.get("reporting"):
        warn.append("mouse not enabled by the host (no F4): mouse actions answer 409")
    if leds.get("caps"):
        warn.append("Caps Lock is on at the host (type handles it)")
    if active:
        if not here:
            warn.append("--active needs the converter on this PC")
        else:
            pc.take_lock(dev)
            from rawinput import Listener
            lis = Listener("mouse", dev.converter_vid)
            time.sleep(0.2)
            p.mouse_move(1, 0)
            p.mouse_move(-1, 0)
            time.sleep(0.6)
            n = len(lis.events)
            print(f"active check: 2 one-count moves -> {n} reports from the converter on this PC")
            if n == 0:
                warn.append("the converter on this PC got nothing: this ESP drives another PC (another "
                            "converter with the same VID is here), or the host has not enabled the mouse")
    for x in warn:
        print("WARNING: " + x)
    return 0


def cmd_screen(ctx):
    import screen
    sub = ctx.args[0] if ctx.args else "status"
    if sub == "start":
        out(ctx.pic.start())
    elif sub == "stop":
        out(ctx.pic.stop())
    elif sub == "status":
        out(ctx.pic.status())
    elif sub == "shot":
        a = ctx.args[1:]
        crop, scale, dest = pop_opt(a, "--crop"), pop_opt(a, "--scale"), pop_opt(a, "--out")
        if a:
            raise ValueError(f"screen shot: unknown {a} (screen shot [--crop X,Y,W,H] [--scale F] [--out FILE])")
        im = ctx.pic.fresh()
        res = {"picture": screen.save_shot(ctx.dev, im), "size": im.size, "source": ctx.pic.spec}
        pc.looked(ctx.dev)
        if crop or scale or dest:
            rects = screen.parse_rects(crop) if crop else [(0, 0, im.size[0], im.size[1])]
            if not rects:
                raise ValueError(f"--crop {crop}: X,Y,W,H")
            x, y, w, h = rects[0]
            part = im.crop((x, y, x + w, y + h))
            f = float(scale or 1)
            if f != 1:
                part = part.resize((max(1, round(w * f)), max(1, round(h * f))))
            path = Path(dest) if dest else Path(res["picture"]).with_name(Path(res["picture"]).stem + "-crop.png")
            part.save(path)
            res["crop"] = {"picture": str(path), "rect": [x, y, w, h], "scale": f}
        out(res)
    else:
        raise ValueError("screen start|stop|status|shot [--crop X,Y,W,H] [--scale F] [--out FILE]")
    return 0


def cmd_ignore(ctx):
    """ignore add X,Y,W,H [--ttl MIN] | list | clear: picture regions left out of every check of
    this profile for a while (a clock, a growing log, a panel preview) - gone with `unlock`."""
    a = ctx.args
    sub = a[0] if a else "list"
    if sub == "add":
        ttl = float(pop_opt(a, "--ttl") or pc.IGNORE_TTL_S / 60) * 60
        if len(a) < 2:
            raise ValueError("ignore add X,Y,W,H [--ttl MIN]")
        pc_rects(a[1])  # checks the format
        pc.add_ignore(ctx.dev, a[1], ttl)
    elif sub == "clear":
        pc.clear_ignore(ctx.dev)
    elif sub != "list":
        raise ValueError("ignore add X,Y,W,H [--ttl MIN] | list | clear")
    out({"ok": True, "ignore": [{"rect": r, "until": time.strftime("%H:%M:%S", time.localtime(u))}
                                for r, u in pc.load_ignore(ctx.dev)],
         "devices_ini": ctx.dev.ignore or None})
    return 0


def cmd_lock(ctx, cmd):
    if cmd == "unlock":
        pc.release_lock(ctx.dev, force=bool(pop_opt(ctx.args, "--force", has_value=False)))
        pc.clear_ignore(ctx.dev)  # `ignore add` regions belong to the task that ends here
        out({"ok": True, "lock": "released"})
        return 0
    ttl = float(pop_opt(ctx.args, "--ttl") or 30) * 60
    note = pop_opt(ctx.args, "--note")
    lk = pc.take_lock(ctx.dev, ttl, note)
    out({"ok": True, "lock": {"owner": lk["owner"][:8],
                              "until": time.strftime("%H:%M:%S", time.localtime(lk["until"])),
                              "note": lk["note"]}})
    return 0


def find_pio():
    for c in (shutil.which("pio"), Path.home() / ".platformio/penv/Scripts/pio.exe",
              Path.home() / ".platformio/penv/bin/pio"):
        if c and Path(c).is_file():
            return str(c)
    raise SkillError("PlatformIO (pio) not found: pip install platformio")


def cmd_ota(ctx):
    dev = ctx.dev
    tok = dev.token()
    if not tok:
        raise SkillError(f"{dev.name}: no API token, OTA needs it")
    if not dev.host:
        raise SkillError(f"{dev.name}: OTA needs Wi-Fi (host in devices.ini)")
    pc.take_lock(dev)
    if ctx.args:
        print(json.dumps(ctx.p.ota(ctx.args[0]), indent=2))
        return 0
    if not dev.project:
        raise SkillError(f"{dev.name}: building needs the firmware project (project in devices.ini)")
    env = dict(os.environ, PS2_TOKEN=tok)
    fw = dev.project / "fw"
    print(f"building and uploading {fw} -> {dev.host} (the host sees the devices restart)", flush=True)
    r = subprocess.run([find_pio(), "run", "-e", "d1_mini_ota", "-t", "upload", "--upload-port", dev.host],
                       cwd=fw, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace")
    lines = (r.stdout + r.stderr).splitlines()
    keep = [ln for ln in lines if "error" in ln.lower() or "warning:" in ln]
    up = [i for i, ln in enumerate(lines) if ln.startswith("Uploading")]
    keep += lines[up[-1]:] if up else lines[-15:]
    print("\n".join(keep[-60:]))
    return r.returncode


def passthrough(ctx, cmd):
    if cmd in ("wifi-set", "wifi-reset"):
        pc.take_lock(ctx.dev)
    mod = pc.client_module(ctx.dev)
    tok = ctx.dev.token()
    if tok:
        os.environ["PS2_TOKEN"] = tok  # this process only; the client reads it
    return mod._main(["ps2client.py", ctx.dev.address(ctx.serial), cmd] + ctx.args)


def dispatch(ctx, cmd):
    if cmd == "doctor":
        return cmd_doctor(ctx, active="--active" in ctx.args)
    if cmd == "screen":
        return cmd_screen(ctx)
    if cmd == "ignore":
        return cmd_ignore(ctx)
    if cmd in ("lock", "unlock"):
        return cmd_lock(ctx, cmd)
    if cmd == "type":
        return cmd_type(ctx)
    if cmd in ("tap", "down", "up", "hotkey"):
        return cmd_keys(ctx, cmd)
    if cmd in ("move", "home", "click", "button"):
        return cmd_mouse(ctx, cmd)
    if cmd == "goto":
        return cmd_goto(ctx)
    if cmd == "at":
        how = pop_opt(ctx.args, "--click") or "left"
        return cmd_goto(ctx, click=how)
    if cmd == "rel":
        return cmd_rel(ctx)
    if cmd == "find":
        return cmd_find(ctx)
    if cmd == "drag":
        return cmd_drag(ctx)
    if cmd == "batch":
        return cmd_batch(ctx)
    if cmd == "react":
        return cmd_react(ctx)
    if cmd == "calibrate":
        return cmd_calibrate(ctx)
    if cmd == "focus":
        dry = bool(pop_opt(ctx.args, "--dry-run", has_value=False))
        if not ctx.args:
            raise SkillError("focus: which program? e.g. focus pspad.exe")
        ctx.dev.check_target(ctx.ignore_target)
        if not dry:
            pc.take_lock(ctx.dev)
        import focus
        res = focus.focus(ctx.dev, ctx.args[0], dry_run=dry)
        out(res)
        return 0 if res["ok"] else 1
    if cmd == "ota":
        return cmd_ota(ctx)
    if cmd in PASSTHROUGH or cmd in ("wifi-set", "wifi-reset"):
        return passthrough(ctx, cmd)
    raise ValueError(f"unknown command {cmd!r} (ps2.py --help)")


def command_help(cmd):
    """The usage lines of one command from the docstring (no input is sent)."""
    lines = __doc__.splitlines()
    hit = []
    for i, ln in enumerate(lines):
        words = ln.replace("|", " ").split()
        if cmd in words[:6] and not ln.startswith(" " * 20):  # not a continuation line
            hit.append(ln)
            j = i + 1
            while j < len(lines) and lines[j].startswith(" " * 20):
                hit.append(lines[j])
                j += 1
    print("\n".join(hit) if hit else f"no usage line for {cmd!r}; ps2.py --help lists all")
    return 0 if hit else 2


def main(argv):
    args = list(argv[1:])
    try:
        opts = {"dev": pop_opt(args, "-d") or pop_opt(args, "--device"),
                "serial": bool(pop_opt(args, "--serial", has_value=False)),
                "expect": pop_opt(args, "--expect"),
                "no_guard": bool(pop_opt(args, "--no-guard", has_value=False)),
                "ignore_target": bool(pop_opt(args, "--ignore-target", has_value=False)),
                "picture": pop_opt(args, "--picture"),
                "wait_s": float(pop_opt(args, "--wait-focus") or 0),
                "ignore": []}
        opts["force"] = bool("unlock" not in args and pop_opt(args, "--force", has_value=False))
        opts["precise"] = bool(pop_opt(args, "--precise", has_value=False))
        tol = pop_opt(args, "--tolerance")
        opts["tolerance"] = int(tol) if tol is not None else None
        for m in ("natural", "steady", "axis", "fast"):
            if pop_opt(args, "--" + m, has_value=False):
                opts["mode"] = m
        while "--ignore" in args:
            opts["ignore"].append(pop_opt(args, "--ignore"))
        if not args or args[0] in ("-h", "--help"):
            print(__doc__)
            return 0 if args else 2
        cmd, rest = args[0], args[1:]
        if rest in (["-h"], ["--help"]) or (cmd != "type" and ("-h" in rest or "--help" in rest)):
            # type: only on its own - a text may hold -h
            return command_help(cmd)
        if cmd not in ("type", "batch", "react", "wifi-set"):
            rest = [v for v in rest if v != "--"]  # rel -- -5 3: negative numbers after --
        if cmd == "devices":
            return cmd_devices()
        if cmd == "fg":
            return cmd_fg()
        ctx = Ctx(pc.get_device(opts["dev"]), rest, opts)
        try:
            return dispatch(ctx, cmd)
        except GuardError:
            if ctx.remote and not ctx.no_guard and cmd not in ("screen", "doctor"):
                pc.need_look(ctx.dev, f"the last `{cmd}` was refused")
            raise
        finally:
            ctx.close()
    except GuardError as e:
        print(f"error: {e}", file=sys.stderr)
        return pc.GUARD_EXIT
    except LockError as e:
        print(f"error: {e}", file=sys.stderr)
        return pc.LOCK_EXIT
    except Unknown as e:
        print(f"error: {e}", file=sys.stderr)
        return UNKNOWN_EXIT
    except SkillError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    except Exception as e:  # noqa: BLE001 - API errors (Ps2Error) and the like
        print(f"error: {type(e).__name__}: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))

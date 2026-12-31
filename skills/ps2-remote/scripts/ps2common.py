# SPDX-License-Identifier: GPL-3.0-or-later
"""Shared helpers of the ps2-remote skill: device profiles (devices.ini), the
API token, the project's Python client, where the converter really is, the
foreground-window guard, the per-ESP lock and the state folder.

The token is read from the file a profile names (the firmware's config.h)
or from $PS2_TOKEN, and is only ever handed to the client: never print it.
"""
import configparser
import ctypes
import json
import os
import re
import sys
import time
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parent.parent
# The skill normally sits in the firmware repository (<repo>/skills/ps2-remote): that repository is
# the default `project`, so its client and firmware are found without configuration.
_REPO = SKILL_DIR.parent.parent
DEFAULT_PROJECT = _REPO if (_REPO / "client" / "ps2client.py").is_file() else None
DEVICES_INI = Path(os.environ.get("PS2_DEVICES_INI") or SKILL_DIR / "devices.ini")
# Outside the skill, so every copy of the skill shares calibration, pictures and locks.
STATE_DIR = Path(os.environ.get("PS2_STATE_DIR") or
                 Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".cache") / "ps2-remote")
GUARD_EXIT = 3
LOCK_EXIT = 4
AUTO_LOCK_S = 600  # every input command holds the ESP this long for its session


class SkillError(Exception):
    pass


class GuardError(SkillError):
    """Refused before anything was sent: wrong focus, wrong PC, no picture check."""


class LockError(SkillError):
    """Refused before anything was sent: another session holds the ESP."""


def state_dir():
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    return STATE_DIR


# ---- devices ---------------------------------------------------------------------

class Device:
    def __init__(self, name, sec):
        self.name = name
        self.host = sec.get("host", "").strip()
        self.serial = sec.get("serial", "").strip()
        self.target = sec.get("target", "remote").strip()
        self.layout = sec.get("layout", "us").strip()
        proj = sec.get("project", "").strip()
        self.project = Path(proj) if proj else DEFAULT_PROJECT
        tok = sec.get("token_file", "").strip()
        if not tok and self.project and (self.project / "fw" / "src" / "config.h").is_file():
            tok = str(self.project / "fw" / "src" / "config.h")
        self.token_file = tok
        self.converter_vid = sec.get("converter_vid", "").strip().upper()
        self.picture_source = sec.get("picture_source", "").strip()  # screen.py: video, screen, window:...
        self.picture_size = sec.get("picture_size", "").strip()     # e.g. 2560x1440 (capture mode)
        self.picture_fps = sec.get("picture_fps", "").strip()       # video: frames/s of the live picture
        self.picture_crop = sec.get("picture_crop", "").strip()     # e.g. 0,0,1920,1200
        self.ignore = sec.get("ignore", "").strip()                 # x,y,w,h; x,y,w,h picture regions
        self.home_corners = sec.get("home_corners", "").strip()     # corners remote moves may start from
        self.pixel_exact = sec.get("pixel_exact", "").strip()       # picture = the screen at 1:1: auto/yes/no
        self.notes = sec.get("notes", "").strip()
        gap = sec.get("kb_gap_ms", "").strip()                      # this host's keyboard event gap
        try:
            self.kb_gap_ms = int(gap) if gap else None
        except ValueError:
            raise SkillError(f"{name}: kb_gap_ms must be a number of ms (1..100), not {gap!r}") from None
        if self.kb_gap_ms is not None and not 1 <= self.kb_gap_ms <= 100:
            raise SkillError(f"{name}: kb_gap_ms must be 1..100, not {gap}")

    @property
    def lock_key(self):
        """One lock per ESP, whichever profile reaches it."""
        return re.sub(r"[^A-Za-z0-9.]+", "_", self.host or self.serial or self.name).strip("_")

    def token(self):
        tok = os.environ.get("PS2_TOKEN")
        if tok:
            return tok
        if not self.token_file:
            return None
        try:
            text = Path(self.token_file).read_text(encoding="utf-8", errors="replace")
        except OSError as e:
            raise SkillError(f"{self.name}: cannot read token_file {self.token_file}: {e.strerror}")
        m = re.search(r'^\s*#define\s+PS2_API_TOKEN\s+"([^"]*)"', text, re.M)
        return m.group(1) if m and m.group(1) else None

    def address(self, use_serial=False):
        if use_serial:
            if not self.serial:
                raise SkillError(f"{self.name}: no serial port in devices.ini")
            return self.serial
        if not self.host:
            raise SkillError(f"{self.name}: no host in devices.ini (use --serial)")
        return self.host

    # -- which PC does it drive? --
    def converter_here(self):
        """True/False: is a USB device with converter_vid plugged into this PC;
        None when unknown (no converter_vid, not Windows)."""
        if not self.converter_vid or sys.platform != "win32":
            return None
        return any(f"VID_{self.converter_vid}" in n for n in raw_input_device_names())

    def effective_target(self):
        if self.target == "auto":
            here = self.converter_here()
            if here is None:
                raise SkillError(f"{self.name}: target = auto needs converter_vid (and Windows)")
            return "this-pc" if here else "remote"
        return self.target

    @property
    def this_pc(self):
        return self.effective_target() == "this-pc"

    def target_problem(self):
        """Text when the configured target contradicts where the converter is, else None."""
        here = self.converter_here()
        if here is None or self.target == "auto":
            return None
        if self.target == "this-pc" and not here:
            return (f"{self.name} says target = this-pc, but no converter VID_{self.converter_vid} is plugged "
                    "into this PC: the ESP drives ANOTHER PC. Focus checks and cursor read-back would look at "
                    "the wrong machine. Use a remote profile (-d ...) or plug the converter in here.")
        if self.target == "remote" and here:
            return (f"{self.name} says target = remote, but converter VID_{self.converter_vid} is plugged into "
                    "THIS PC: input would land here without the focus check. Use the this-pc profile.")
        return None

    def check_target(self, ignore=False):
        msg = self.target_problem()
        if msg and not ignore:
            raise GuardError(msg)


def load_devices():
    cp = configparser.ConfigParser()
    if not cp.read(DEVICES_INI, encoding="utf-8"):
        raise SkillError(f"missing {DEVICES_INI}: copy {SKILL_DIR / 'devices.example.ini'} there and fill in "
                         "your emulator (or set $PS2_DEVICES_INI)")
    return [Device(n, cp[n]) for n in cp.sections()]


def get_device(name=None):
    devs = load_devices()
    if not devs:
        raise SkillError(f"no devices in {DEVICES_INI}")
    name = name or os.environ.get("PS2_DEVICE")
    if not name:
        return devs[0]
    for d in devs:
        if d.name == name:
            return d
    raise SkillError(f"unknown device {name!r}; devices.ini has: " + ", ".join(d.name for d in devs))


def client_module(dev):
    """The project's client/ps2client.py, imported from the project folder."""
    if not dev.project:
        raise SkillError(f"{dev.name}: no firmware project - the skill is not inside the firmware repository; "
                         "set project = <folder with client/ and fw/> in devices.ini")
    path = dev.project / "client"
    if not (path / "ps2client.py").is_file():
        raise SkillError(f"{dev.name}: {path / 'ps2client.py'} not found (project in devices.ini)")
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))
    import ps2client  # noqa: E402
    return ps2client


def connect(dev, use_serial=False, timeout=60.0):
    mod = client_module(dev)
    return mod.Ps2(dev.address(use_serial), timeout=timeout, token=dev.token())


# ---- this PC: devices, DPI, foreground ----------------------------------------------

def raw_input_device_names():
    """Names (upper case) of the keyboards, mice and HID devices Windows has now."""
    import ctypes.wintypes as wt

    class RAWINPUTDEVICELIST(ctypes.Structure):
        _fields_ = [("hDevice", wt.HANDLE), ("dwType", wt.DWORD)]

    user32 = ctypes.WinDLL("user32")
    user32.GetRawInputDeviceInfoW.argtypes = [wt.HANDLE, wt.UINT, ctypes.c_void_p, ctypes.POINTER(wt.UINT)]
    n = wt.UINT(0)
    size = ctypes.sizeof(RAWINPUTDEVICELIST)
    user32.GetRawInputDeviceList(None, ctypes.byref(n), size)
    arr = (RAWINPUTDEVICELIST * max(n.value, 1))()
    count = user32.GetRawInputDeviceList(arr, ctypes.byref(n), size)
    names = []
    for i in range(max(count, 0)):
        ln = wt.UINT(0)
        user32.GetRawInputDeviceInfoW(arr[i].hDevice, 0x20000007, None, ctypes.byref(ln))  # RIDI_DEVICENAME
        buf = ctypes.create_unicode_buffer(ln.value + 1)
        user32.GetRawInputDeviceInfoW(arr[i].hDevice, 0x20000007, buf, ctypes.byref(ln))
        names.append(buf.value.upper())
    return names


def dpi_aware():
    """Physical pixels for cursor and window coordinates (= the HDMI picture of this PC)."""
    if sys.platform == "win32":
        try:
            ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))  # per monitor v2
        except (AttributeError, OSError):
            pass


def virtual_screen():
    """This PC's desktop over all monitors as (x0, y0, x1, y1), physical pixels; None elsewhere."""
    if sys.platform != "win32":
        return None
    dpi_aware()
    m = ctypes.windll.user32.GetSystemMetrics
    x, y = m(76), m(77)  # SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN, SM_CXVIRTUALSCREEN, SM_CYVIRTUALSCREEN
    return x, y, x + m(78), y + m(79)


def foreground():
    """(exe, title) of the window that has the keyboard focus on this PC."""
    if sys.platform != "win32":
        return None, None
    import ctypes.wintypes as wt
    user32 = ctypes.WinDLL("user32")
    kernel32 = ctypes.WinDLL("kernel32")
    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return "", ""
    title = ctypes.create_unicode_buffer(512)
    user32.GetWindowTextW(hwnd, title, 512)
    pid = wt.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    exe = ""
    h = kernel32.OpenProcess(0x1000, False, pid.value)  # PROCESS_QUERY_LIMITED_INFORMATION
    if h:
        buf = ctypes.create_unicode_buffer(512)
        n = wt.DWORD(512)
        if kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n)):
            exe = buf.value.rsplit("\\", 1)[-1]
        kernel32.CloseHandle(h)
    return exe, title.value


def norm_exe(name):
    name = (name or "").lower()
    return name if name.endswith(".exe") else name + ".exe"


def guard(dev, expect, no_guard=False, what="keyboard input", wait_s=0.0):
    """On a device that drives this PC, refuse unless `expect` has the focus.

    Keys and clicks land in whatever window is in front, and the user may be
    working in it; a check right before sending is the only safe way. wait_s:
    wait up to that long for the user to bring `expect` to the front (they
    answer Claude in another window, which takes the focus). Remote targets
    are checked against the picture instead (ps2.py at)."""
    if no_guard or not dev.this_pc:
        return
    if not expect:
        exe, title = foreground()
        raise GuardError(f"{dev.name} drives THIS PC: {what} needs --expect <program.exe> (the program "
                         f"that must have the focus). Now in front: {exe} - {title!r}")
    want = norm_exe(expect)
    exe, title = foreground()
    deadline = time.monotonic() + wait_s
    while (exe or "").lower() != want and time.monotonic() < deadline:
        time.sleep(0.2)
        exe, title = foreground()
    if (exe or "").lower() == want and wait_s:
        time.sleep(0.5)  # let the click that focused it finish
        exe, title = foreground()
    if (exe or "").lower() != want:
        raise GuardError(f"ABORT: {expect} does not have the focus; in front is {exe} - {title!r}. "
                         "Nothing was sent.")


# ---- lock: one session at a time per ESP -----------------------------------------------

def session_owner():
    return os.environ.get("PS2_OWNER") or os.environ.get("CLAUDE_CODE_SESSION_ID") or f"pid-{os.getppid()}"


def _lock_path(dev):
    return state_dir() / f"lock-{dev.lock_key}.json"


def read_lock(dev):
    p = _lock_path(dev)
    try:
        lk = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return lk if lk.get("until", 0) > time.time() else None


def take_lock(dev, ttl_s=AUTO_LOCK_S, note=None, force=False):
    """Hold the ESP for this session; LockError if another session holds it."""
    me = session_owner()
    lk = read_lock(dev)
    if lk and lk.get("owner") != me and not force:
        left = int(lk["until"] - time.time())
        raise LockError(f"the ESP ({dev.lock_key}) is in use by another session ({lk.get('owner', '?')[:8]}"
                        f"{', ' + lk['note'] if lk.get('note') else ''}) for {left // 60} min {left % 60} s more. "
                        "Nothing was sent. Ask the user; `ps2.py unlock --force` only with their OK.")
    mine = lk if lk and lk.get("owner") == me else {}
    new = {"owner": me, "until": max(time.time() + ttl_s, mine.get("until", 0)),
           "since": mine.get("since", time.time()), "device": dev.name,
           "note": note if note is not None else mine.get("note", "")}
    _lock_path(dev).write_text(json.dumps(new), encoding="utf-8")
    return new


def release_lock(dev, force=False):
    lk = read_lock(dev)
    if lk and lk.get("owner") != session_owner() and not force:
        raise LockError(f"held by another session ({lk.get('owner', '?')[:8]}); --force only with the user's OK")
    try:
        _lock_path(dev).unlink()
    except FileNotFoundError:
        pass


# ---- mouse calibration (picture pixels per count) ---------------------------------------

def load_cal(dev):
    try:
        return json.loads((state_dir() / f"cal-{dev.name}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def stored(cal):
    """The calibration without what was added for this run (keys starting with _)."""
    return {k: v for k, v in cal.items() if not k.startswith("_")}


def save_cal(dev, cal):
    (state_dir() / f"cal-{dev.name}.json").write_text(json.dumps(stored(cal), indent=1), encoding="utf-8")


# ---- remote cursor position (counts from home) ------------------------------------------
# Kept after goto/at/drag/rel so the next one can start from there instead of the corner.
# Only valid with the same calibration, for CURSOR_TTL_S, and while the picture shows
# nothing changed since the last shot (checked by the caller).
CURSOR_TTL_S = 900


def load_cursor_state(dev, cal):
    """{"counts", and if known: "hot" (where the hotspot was seen, picture px), "seen" ([template
    id, ox, oy] of that sighting), "dir" (last motion per axis)} or None."""
    try:
        d = json.loads((state_dir() / f"cursor-{dev.name}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if d.get("cal") != cal.get("date") or time.time() - d.get("t", 0) > CURSOR_TTL_S:
        return None
    return d


def load_cursor(dev, cal):
    d = load_cursor_state(dev, cal)
    return tuple(d["counts"]) if d else None


def save_cursor(dev, cal, counts, **extra):
    d = {"counts": list(counts), "cal": cal.get("date"), "t": time.time()}
    d.update({k: v for k, v in extra.items() if v is not None})
    (state_dir() / f"cursor-{dev.name}.json").write_text(json.dumps(d), encoding="utf-8")


def forget_cursor(dev):
    try:
        (state_dir() / f"cursor-{dev.name}.json").unlink()
    except FileNotFoundError:
        pass


# ---- "look first": after a refusal (or `type --review`) the next key or click waits for a shot --
# A refusal saves the new picture as the last one seen; without this marker the next command would
# compare against it and pass although nobody looked at it (a `;` after a refused command).

def need_look(dev, why):
    (state_dir() / f"look-{dev.name}.json").write_text(json.dumps({"why": why, "t": time.time()}),
                                                       encoding="utf-8")


def pending_look(dev):
    try:
        return json.loads((state_dir() / f"look-{dev.name}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def looked(dev):
    try:
        (state_dir() / f"look-{dev.name}.json").unlink()
    except FileNotFoundError:
        pass


# ---- temporary ignore regions (`ignore add`): for the time of a task, gone with `unlock` ------
IGNORE_TTL_S = 1800


def _ignore_path(dev):
    return state_dir() / f"ignore-{dev.name}.json"


def load_ignore(dev):
    """[(rect text, until)] still valid."""
    try:
        d = json.loads(_ignore_path(dev).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [(r, u) for r, u in d if u > time.time()]


def add_ignore(dev, rect, ttl_s=IGNORE_TTL_S):
    keep = [(r, u) for r, u in load_ignore(dev) if r != rect] + [(rect, time.time() + ttl_s)]
    _ignore_path(dev).write_text(json.dumps(keep), encoding="utf-8")
    return keep


def clear_ignore(dev):
    try:
        _ignore_path(dev).unlink()
    except FileNotFoundError:
        pass

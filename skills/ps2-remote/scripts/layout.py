# SPDX-License-Identifier: GPL-3.0-or-later
"""Turn text into keystrokes for the keyboard layout of the target PC.

The firmware's own /kb/type maps characters for the US layout. For any other
layout the text is translated with a table from make_layout.py
(layouts/<name>.json) into /batch steps: each stroke is one key with its
modifiers, dead-key characters take two strokes. Strokes in a row with the same
modifiers (capitals, digits on a Czech keyboard, AltGr symbols) share one press
of them: 2 key events per character instead of 4, and every event keeps the
firmware's gap, so typing gets faster without getting less safe.
"""
import json
from pathlib import Path

LAYOUT_DIR = Path(__file__).resolve().parent.parent / "layouts"
SPECIAL = {"\n": "return", "\r": "return", "\t": "tab", "\b": "backspace"}
MAX_STEPS = 200  # firmware limit per /batch request

# Firmware key name -> PC/AT scan code (set 1) of the same physical key.
CHAR_KEYS = ([("backquote", 0x29)]
             + [(str(d % 10), 0x02 + (d - 1)) for d in range(1, 11)]
             + [("minus", 0x0C), ("equals", 0x0D)]
             + [(c, 0x10 + i) for i, c in enumerate("qwertyuiop")]
             + [("leftbracket", 0x1A), ("rightbracket", 0x1B)]
             + [(c, 0x1E + i) for i, c in enumerate("asdfghjkl")]
             + [("semicolon", 0x27), ("quote", 0x28), ("backslash", 0x2B)]
             + [(c, 0x2C + i) for i, c in enumerate("zxcvbnm")]
             + [("comma", 0x33), ("period", 0x34), ("slash", 0x35), ("space", 0x39)])
SCANCODE = dict(CHAR_KEYS, lshift=0x2A, ralt=0x38, capslock=0x3A, tab=0x0F, backspace=0x0E,
                **{"return": 0x1C})


def available():
    return sorted(p.stem for p in LAYOUT_DIR.glob("*.json"))


def load(name):
    path = LAYOUT_DIR / f"{name}.json"
    if not path.is_file():
        raise ValueError(f"no layout table {path.name}; have: {', '.join(available())} "
                         f"(make one with make_layout.py <KLID> {name})")
    return json.loads(path.read_text(encoding="utf-8"))


def strokes(text, table):
    """List of strokes ('lshift+ralt+x' style), or ValueError naming every
    character the layout cannot produce (nothing is sent then)."""
    chars = table["chars"]
    out, bad = [], []
    for i, ch in enumerate(text):
        if ch in SPECIAL:
            out.append(SPECIAL[ch])
        elif ch in chars:
            out.extend(chars[ch])
        else:
            bad.append(f"{ch!r} at {i}")
    if bad:
        raise ValueError(f"layout {table['name']} cannot type: " + ", ".join(bad[:10])
                         + (" ..." if len(bad) > 10 else ""))
    return out


def stroke_step(stroke):
    keys = stroke.split("+")
    if len(keys) == 1:
        return {"act": "kb_tap", "key": keys[0]}
    return {"act": "hotkey", "keys": keys, "hold_ms": 0}


def _split(stroke):
    keys = stroke.split("+")
    return tuple(keys[:-1]), keys[-1]


def _runs(stroke_list):
    """[(modifiers, [keys])]: strokes in a row with the same modifiers."""
    out = []
    for s in stroke_list:
        mods, key = _split(s)
        if out and mods and out[-1][0] == mods:
            out[-1][1].append(key)
        else:
            out.append((mods, [key]))
    return out


def dead_strokes(table):
    """Strokes that are dead keys in this layout (an accent that waits for the next key)."""
    return {d["stroke"] for d in table.get("dead_keys", [])}


def batches(stroke_list, char_delay_ms=0, caps_on=False, max_steps=MAX_STEPS, dead=(), dead_delay_ms=0):
    """/batch step lists of at most max_steps each. A run of strokes with the same modifiers
    presses them once (kb_down, the keys tapped, kb_up); every list releases what it pressed,
    so a list that is cut off or whose answer is lost leaves no key held. An active Caps Lock is
    switched off for the text and on again afterwards. Strokes in `dead` (dead keys) and the
    stroke after each of them wait dead_delay_ms (or char_delay_ms if that is longer): some
    programs (Windows 11 Paint) garble fast input from the first composed character on."""
    groups = []
    after_dead = False

    def pause(stroke):
        nonlocal after_dead
        ms = char_delay_ms
        if dead_delay_ms and (stroke in dead or after_dead):
            ms = max(ms, dead_delay_ms)
        after_dead = stroke in dead
        return [{"act": "delay", "ms": ms}] if ms else []

    for mods, keys in _runs(stroke_list):
        if not mods:
            for k in keys:
                groups.append([{"act": "kb_tap", "key": k}] + pause(k))
            continue
        room = max(1, (max_steps - 2 * len(mods)) // 2)  # keys per group that fit one list (tap + delay)
        for i in range(0, len(keys), room):
            g = [{"act": "kb_down", "key": m} for m in mods]
            for k in keys[i:i + room]:
                g.append({"act": "kb_tap", "key": k})
                g += pause("+".join(mods + (k,)))
            groups.append(g + [{"act": "kb_up", "key": m} for m in reversed(mods)])
    if caps_on:
        groups = [[{"act": "kb_tap", "key": "capslock"}]] + groups + [[{"act": "kb_tap", "key": "capslock"}]]
    out, cur = [], []
    for g in groups:
        if cur and len(cur) + len(g) > max_steps:
            out.append(cur)
            cur = []
        cur += g
    if cur:
        out.append(cur)
    return out

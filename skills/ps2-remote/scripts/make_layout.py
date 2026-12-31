# SPDX-License-Identifier: GPL-3.0-or-later
"""Build a character -> keystroke table for one Windows keyboard layout.

The table says which physical key (by the firmware's US key name) and which
modifiers produce each character on a PC that uses that layout, including
dead-key sequences (e.g. Czech 'ó' = dead acute, then 'o'). It is read from
Windows itself (MapVirtualKeyEx + ToUnicodeEx), not typed in by hand.

usage: make_layout.py <KLID> <name>        e.g. make_layout.py 00000405 cz
Writes ../layouts/<name>.json. Windows only. A layout that is not installed
is loaded for the run and unloaded again (it is never activated).
"""
import ctypes
import ctypes.wintypes as wt
import datetime
import json
import sys
import unicodedata
import winreg
from pathlib import Path

user32 = ctypes.WinDLL("user32", use_last_error=True)
user32.LoadKeyboardLayoutW.restype = ctypes.c_void_p
user32.LoadKeyboardLayoutW.argtypes = [wt.LPCWSTR, wt.UINT]
user32.UnloadKeyboardLayout.argtypes = [ctypes.c_void_p]
user32.MapVirtualKeyExW.argtypes = [wt.UINT, wt.UINT, ctypes.c_void_p]
user32.MapVirtualKeyExW.restype = wt.UINT
user32.ToUnicodeEx.argtypes = [wt.UINT, wt.UINT, ctypes.POINTER(ctypes.c_ubyte), wt.LPWSTR, ctypes.c_int,
                               wt.UINT, ctypes.c_void_p]
user32.GetKeyboardLayoutList.argtypes = [ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)]

sys.path.insert(0, str(Path(__file__).resolve().parent))
from layout import CHAR_KEYS as KEYS  # noqa: E402
# Simplest first: a character keeps the first way found.
MODS = [(), ("lshift",), ("ralt",), ("lshift", "ralt")]

VK_SHIFT, VK_CONTROL, VK_MENU, VK_LSHIFT, VK_LCONTROL, VK_RMENU, VK_SPACE = 0x10, 0x11, 0x12, 0xA0, 0xA2, 0xA5, 0x20


def keystate(mods):
    st = (ctypes.c_ubyte * 256)()
    if "lshift" in mods:
        st[VK_SHIFT] = st[VK_LSHIFT] = 0x80
    if "ralt" in mods:  # AltGr reaches Windows as Ctrl + right Alt
        st[VK_CONTROL] = st[VK_LCONTROL] = st[VK_MENU] = st[VK_RMENU] = 0x80
    return st


def press(hkl, sc, mods):
    """(count, text): count < 0 = dead key, as ToUnicodeEx reports it."""
    vk = user32.MapVirtualKeyExW(sc, 1, hkl)  # MAPVK_VSC_TO_VK
    buf = ctypes.create_unicode_buffer(8)
    n = user32.ToUnicodeEx(vk, sc, keystate(mods), buf, 8, 0, hkl)
    return n, buf.value[: abs(n)] if n else ""


def clear_dead(hkl):
    for _ in range(4):
        if press(hkl, 0x39, ())[0] >= 0:
            return


def printable(s):
    return len(s) == 1 and unicodedata.category(s)[0] not in "CZ" or s == " "


def stroke(key, mods):
    return "+".join(list(mods) + [key])


def layout_name(klid):
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            rf"SYSTEM\CurrentControlSet\Control\Keyboard Layouts\{klid}") as k:
            return winreg.QueryValueEx(k, "Layout Text")[0]
    except OSError:
        return klid


def installed():
    n = user32.GetKeyboardLayoutList(0, None)
    arr = (ctypes.c_void_p * n)()
    user32.GetKeyboardLayoutList(n, arr)
    return {a for a in arr}


def build(hkl):
    chars, dead = {}, []
    for mods in MODS:
        for key, sc in KEYS:
            n, text = press(hkl, sc, mods)
            if n < 0:
                dead.append((key, sc, mods, text))
                clear_dead(hkl)
            elif n == 1 and printable(text) and text not in chars:
                chars[text] = [stroke(key, mods)]
    for dkey, dsc, dmods, dtext in dead:
        for mods in MODS:
            for key, sc in KEYS:
                if press(hkl, dsc, dmods)[0] >= 0:
                    continue
                n, text = press(hkl, sc, mods)
                if n < 0:
                    clear_dead(hkl)
                elif n == 1 and printable(text) and text not in chars:
                    chars[text] = [stroke(dkey, dmods), stroke(key, mods)]
    return chars, [{"stroke": stroke(k, m), "accent": t} for k, _, m, t in dead]


def main():
    if len(sys.argv) != 3:
        print(__doc__)
        return 2
    klid, name = sys.argv[1].upper(), sys.argv[2]
    before = installed()
    hkl = user32.LoadKeyboardLayoutW(klid, 0x80)  # KLF_NOTELLSHELL, not activated
    if not hkl:
        print(f"layout {klid} not available on this Windows", file=sys.stderr)
        return 1
    try:
        chars, dead = build(hkl)
    finally:
        if hkl not in before:
            user32.UnloadKeyboardLayout(hkl)
    out = {
        "klid": klid,
        "name": layout_name(klid),
        "source": "Windows ToUnicodeEx, scripts/make_layout.py",
        "generated": datetime.date.today().isoformat(),
        "dead_keys": dead,
        "chars": dict(sorted(chars.items())),
    }
    path = Path(__file__).resolve().parent.parent / "layouts" / f"{name}.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(out, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(f"{path}: {len(chars)} characters, {len(dead)} dead keys ({out['name']})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

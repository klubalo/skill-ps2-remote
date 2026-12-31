# SPDX-License-Identifier: GPL-3.0-or-later
"""Windows Raw Input listener: what this PC receives from ONE device (the
PS/2->USB converter, matched by USB vendor ID), independent of other
keyboards/mice, of the focus and of pointer acceleration. Read-only."""
import ctypes
import ctypes.wintypes as wt
import threading
import time

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)
user32.DefWindowProcW.restype = LRESULT
user32.DefWindowProcW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
user32.CreateWindowExW.restype = wt.HWND
user32.CreateWindowExW.argtypes = [wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD, ctypes.c_int, ctypes.c_int,
                                   ctypes.c_int, ctypes.c_int, wt.HWND, wt.HMENU, wt.HINSTANCE, wt.LPVOID]
kernel32.GetModuleHandleW.restype = wt.HMODULE  # a 64-bit handle: the default c_int cuts it off
kernel32.GetModuleHandleW.argtypes = [wt.LPCWSTR]
user32.GetRawInputData.argtypes = [wt.HANDLE, wt.UINT, ctypes.c_void_p, ctypes.POINTER(wt.UINT), wt.UINT]
user32.GetRawInputDeviceInfoW.argtypes = [wt.HANDLE, wt.UINT, ctypes.c_void_p, ctypes.POINTER(wt.UINT)]


class WNDCLASSW(ctypes.Structure):
    _fields_ = [("style", wt.UINT), ("lpfnWndProc", WNDPROC), ("cbClsExtra", ctypes.c_int),
                ("cbWndExtra", ctypes.c_int), ("hInstance", wt.HINSTANCE), ("hIcon", wt.HICON),
                ("hCursor", wt.HANDLE), ("hbrBackground", wt.HBRUSH), ("lpszMenuName", wt.LPCWSTR),
                ("lpszClassName", wt.LPCWSTR)]


class RAWINPUTDEVICE(ctypes.Structure):
    _fields_ = [("usUsagePage", wt.USHORT), ("usUsage", wt.USHORT), ("dwFlags", wt.DWORD), ("hwndTarget", wt.HWND)]


class RAWINPUTHEADER(ctypes.Structure):
    _fields_ = [("dwType", wt.DWORD), ("dwSize", wt.DWORD), ("hDevice", wt.HANDLE), ("wParam", wt.WPARAM)]


class RAWKEYBOARD(ctypes.Structure):
    _fields_ = [("MakeCode", wt.USHORT), ("Flags", wt.USHORT), ("Reserved", wt.USHORT),
                ("VKey", wt.USHORT), ("Message", wt.UINT), ("ExtraInformation", wt.ULONG)]


class RAWMOUSE(ctypes.Structure):
    _fields_ = [("usFlags", wt.USHORT), ("_pad", wt.USHORT), ("usButtonFlags", wt.USHORT),
                ("usButtonData", wt.USHORT), ("ulRawButtons", wt.ULONG), ("lLastX", wt.LONG),
                ("lLastY", wt.LONG), ("ulExtraInformation", wt.ULONG)]


class _DATA(ctypes.Union):
    _fields_ = [("keyboard", RAWKEYBOARD), ("mouse", RAWMOUSE)]


class RAWINPUT(ctypes.Structure):
    _fields_ = [("header", RAWINPUTHEADER), ("data", _DATA)]


class Listener:
    """kind 'keyboard' -> events (t, vkey, makecode, up); 'mouse' -> (t, dx, dy, buttonflags).
    per_device counts every device of that kind (to see a converter that is silent)."""

    def __init__(self, kind, vid):
        self.kind, self.vid = kind, f"VID_{vid.upper()}"
        self.events, self.per_device, self._names = [], {}, {}
        self._ready = threading.Event()
        self._proc = WNDPROC(self._wndproc)  # keep a reference
        threading.Thread(target=self._pump, daemon=True).start()
        if not self._ready.wait(5):
            raise RuntimeError("Raw Input window did not start")

    def _name(self, h):
        if h not in self._names:
            n = wt.UINT(0)
            user32.GetRawInputDeviceInfoW(h, 0x20000007, None, ctypes.byref(n))  # RIDI_DEVICENAME
            buf = ctypes.create_unicode_buffer(n.value + 1)
            user32.GetRawInputDeviceInfoW(h, 0x20000007, buf, ctypes.byref(n))
            self._names[h] = buf.value.upper()
        return self._names[h]

    def _wndproc(self, hwnd, msg, wparam, lparam):
        if msg == 0x00FF:  # WM_INPUT
            ri = RAWINPUT()
            size = wt.UINT(ctypes.sizeof(ri))
            if user32.GetRawInputData(lparam, 0x10000003, ctypes.byref(ri), ctypes.byref(size),
                                      ctypes.sizeof(RAWINPUTHEADER)) != 0xFFFFFFFF:
                want = 1 if self.kind == "keyboard" else 0
                if ri.header.dwType == want:
                    name = self._name(ri.header.hDevice)
                    self.per_device[name] = self.per_device.get(name, 0) + 1
                    if self.vid in name:
                        t = time.perf_counter()
                        if want == 1:
                            k = ri.data.keyboard
                            self.events.append((t, k.VKey, k.MakeCode, bool(k.Flags & 1)))
                        else:
                            m = ri.data.mouse
                            self.events.append((t, m.lLastX, m.lLastY, m.usButtonFlags))
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def _pump(self):
        wc = WNDCLASSW()
        wc.lpfnWndProc = self._proc
        wc.lpszClassName = f"ps2remote_{self.kind}"
        wc.hInstance = kernel32.GetModuleHandleW(None)
        user32.RegisterClassW(ctypes.byref(wc))
        hwnd = user32.CreateWindowExW(0, wc.lpszClassName, wc.lpszClassName, 0, 0, 0, 0, 0, wt.HWND(-3),
                                      None, wc.hInstance, None)  # message-only window
        usage = 6 if self.kind == "keyboard" else 2
        rid = RAWINPUTDEVICE(1, usage, 0x00000100, hwnd)  # RIDEV_INPUTSINK: also without focus
        user32.RegisterRawInputDevices(ctypes.byref(rid), 1, ctypes.sizeof(rid))
        self._ready.set()
        msg = wt.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))

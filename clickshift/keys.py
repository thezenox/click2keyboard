"""Keyboard injection through the Win32 ``SendInput`` API.

This replaces the ``keyboard`` package. Three reasons:

* ``keyboard.send()`` releases a key in the same millisecond it pressed it.
  Frame-sampled applications -- TrainingPeaks Virtual is a Unity app and polls
  input roughly once per 16 ms frame -- can miss such a key entirely. Here the
  hold time is explicit and configurable.
* Keys are injected as scan codes, which is what applications reading
  DirectInput or Raw Input expect.
* No global keyboard hook, no admin requirement, no unmaintained dependency.
"""
from __future__ import annotations

import ctypes
import logging
import queue
import threading
import time
from ctypes import wintypes
from typing import Callable, List, Optional, Tuple

log = logging.getLogger(__name__)

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

# --------------------------------------------------------------------------
# Win32 plumbing
# --------------------------------------------------------------------------
ULONG_PTR = wintypes.WPARAM

INPUT_KEYBOARD = 1
KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_SCANCODE = 0x0008

MAPVK_VK_TO_VSC = 0
MAPVK_VK_TO_VSC_EX = 4

ERROR_ACCESS_DENIED = 5


class MOUSEINPUT(ctypes.Structure):
    _fields_ = (
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    )


class KEYBDINPUT(ctypes.Structure):
    _fields_ = (
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    )


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = (
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    )


class _INPUTUNION(ctypes.Union):
    _fields_ = (("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT))


class INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = (("type", wintypes.DWORD), ("u", _INPUTUNION))


user32.SendInput.argtypes = (wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int)
user32.SendInput.restype = wintypes.UINT
user32.MapVirtualKeyW.argtypes = (wintypes.UINT, wintypes.UINT)
user32.MapVirtualKeyW.restype = wintypes.UINT
user32.GetForegroundWindow.argtypes = ()
user32.GetForegroundWindow.restype = wintypes.HWND
user32.GetWindowTextW.argtypes = (wintypes.HWND, wintypes.LPWSTR, ctypes.c_int)
user32.GetWindowTextW.restype = ctypes.c_int
user32.GetWindowThreadProcessId.argtypes = (
    wintypes.HWND,
    ctypes.POINTER(wintypes.DWORD),
)
user32.GetWindowThreadProcessId.restype = wintypes.DWORD

kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
kernel32.OpenProcess.restype = wintypes.HANDLE
kernel32.QueryFullProcessImageNameW.argtypes = (
    wintypes.HANDLE,
    wintypes.DWORD,
    wintypes.LPWSTR,
    ctypes.POINTER(wintypes.DWORD),
)
kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
kernel32.CloseHandle.restype = wintypes.BOOL

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

# --------------------------------------------------------------------------
# Key names -> virtual key codes
# --------------------------------------------------------------------------
_VK = {
    "num plus": 0x6B,
    "num minus": 0x6D,
    "num multiply": 0x6A,
    "num divide": 0x6F,
    "num decimal": 0x6E,
    "up": 0x26,
    "down": 0x28,
    "left": 0x25,
    "right": 0x27,
    "page up": 0x21,
    "page down": 0x22,
    "home": 0x24,
    "end": 0x23,
    "insert": 0x2D,
    "delete": 0x2E,
    "space": 0x20,
    "enter": 0x0D,
    "tab": 0x09,
    "esc": 0x1B,
    "backspace": 0x08,
    "shift": 0x10,
    "ctrl": 0x11,
    "alt": 0x12,
    "plus": 0xBB,
    "minus": 0xBD,
    "comma": 0xBC,
    "period": 0xBE,
}
for _i in range(10):
    _VK[str(_i)] = 0x30 + _i
    _VK["num " + str(_i)] = 0x60 + _i
for _c in "abcdefghijklmnopqrstuvwxyz":
    _VK[_c] = ord(_c.upper())
for _i in range(1, 25):
    _VK["f" + str(_i)] = 0x6F + _i  # F1 = 0x70

#: Spellings people reasonably type, folded onto the canonical names above.
_ALIASES = {
    "numpad +": "num plus",
    "numpad plus": "num plus",
    "num add": "num plus",
    "add": "num plus",
    "numpad -": "num minus",
    "numpad minus": "num minus",
    "num subtract": "num minus",
    "subtract": "num minus",
    "pageup": "page up",
    "pgup": "page up",
    "pagedown": "page down",
    "pgdn": "page down",
    "arrow up": "up",
    "arrow down": "down",
    "escape": "esc",
    "return": "enter",
    "del": "delete",
    "ins": "insert",
    "control": "ctrl",
}

#: Keys that need the extended-key flag, or their scan code is
#: indistinguishable from a numpad key (arrow up vs. numpad 8, for instance).
_EXTENDED = {
    0x26, 0x28, 0x25, 0x27,  # arrows
    0x21, 0x22, 0x24, 0x23,  # page up/down, home, end
    0x2D, 0x2E,              # insert, delete
    0x6F,                    # numpad divide
    0x90,                    # num lock
    0x2C,                    # print screen
    0xA3, 0xA5,              # right ctrl, right alt
}

#: Sensible choices for a dropdown, most useful first.
SUGGESTED_KEYS = [
    "num plus", "num minus", "up", "down", "left", "right",
    "page up", "page down", "plus", "minus", "a", "z",
    "f1", "f2", "1", "2", "num 8", "num 2", "space", "enter",
]


class UnknownKeyError(ValueError):
    pass


class KeyInjectionError(RuntimeError):
    """``SendInput`` refused the event."""

    def __init__(self, win_error: int) -> None:
        self.win_error = win_error
        if win_error == ERROR_ACCESS_DENIED:
            message = (
                "SendInput was blocked (access denied). The foreground window "
                "runs with higher privileges than this program -- start this "
                "program as administrator as well."
            )
        else:
            message = "SendInput failed (Windows error " + str(win_error) + ")"
        super().__init__(message)


def normalise(name: str) -> str:
    """Fold a user-typed key name into its canonical spelling."""
    cleaned = " ".join(str(name).strip().lower().split())
    return _ALIASES.get(cleaned, cleaned)


def resolve(name: str) -> int:
    """Key name -> virtual key code."""
    canonical = normalise(name)
    try:
        return _VK[canonical]
    except KeyError:
        raise UnknownKeyError("unknown key name: " + repr(name)) from None


def key_names() -> List[str]:
    return sorted(_VK)


def _scan_code(vk: int) -> Tuple[int, bool]:
    """Virtual key -> (scan code, needs the extended flag)."""
    mapped = user32.MapVirtualKeyW(vk, MAPVK_VK_TO_VSC_EX)
    scan = mapped & 0xFF
    extended = (mapped >> 8) in (0xE0, 0xE1) or vk in _EXTENDED
    if not scan:
        scan = user32.MapVirtualKeyW(vk, MAPVK_VK_TO_VSC) & 0xFF
    return scan, extended


def _send(vk: int, scan: int, extended: bool, keyup: bool) -> None:
    flags = KEYEVENTF_EXTENDEDKEY if extended else 0
    if keyup:
        flags |= KEYEVENTF_KEYUP
    if scan:
        # Prefer the scan code: that is what DirectInput and Raw Input read.
        flags |= KEYEVENTF_SCANCODE
        event = KEYBDINPUT(wVk=0, wScan=scan, dwFlags=flags, time=0, dwExtraInfo=0)
    else:
        event = KEYBDINPUT(wVk=vk, wScan=0, dwFlags=flags, time=0, dwExtraInfo=0)
    payload = INPUT(type=INPUT_KEYBOARD)
    payload.ki = event
    ctypes.set_last_error(0)
    if user32.SendInput(1, ctypes.byref(payload), ctypes.sizeof(INPUT)) != 1:
        raise KeyInjectionError(ctypes.get_last_error())


def tap(name: str, hold_ms: int = 50) -> None:
    """Press ``name``, hold it for ``hold_ms``, release it.

    The hold is the whole point: a key that goes down and up inside a single
    rendered frame can be dropped by the receiving application.
    """
    vk = resolve(name)
    scan, extended = _scan_code(vk)
    _send(vk, scan, extended, keyup=False)
    try:
        time.sleep(max(0, hold_ms) / 1000.0)
    finally:
        # Never leave a key stuck down, whatever happened above.
        _send(vk, scan, extended, keyup=True)


# --------------------------------------------------------------------------
# Diagnostics: who actually receives our keys?
# --------------------------------------------------------------------------
def foreground_window_title() -> str:
    """Title of the window that will receive injected keys."""
    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return ""
    buffer = ctypes.create_unicode_buffer(512)
    user32.GetWindowTextW(hwnd, buffer, len(buffer))
    return buffer.value


def foreground_process_name() -> str:
    """Executable name behind the foreground window, best effort."""
    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return ""
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    if not pid.value:
        return ""
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
    if not handle:
        return ""
    try:
        size = wintypes.DWORD(512)
        buffer = ctypes.create_unicode_buffer(size.value)
        if kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
            return buffer.value.rsplit("\\", 1)[-1]
    finally:
        kernel32.CloseHandle(handle)
    return ""


def is_elevated() -> bool:
    try:
        return bool(ctypes.WinDLL("shell32", use_last_error=True).IsUserAnAdmin())
    except OSError:
        return False


# --------------------------------------------------------------------------
# Sending off the BLE thread
# --------------------------------------------------------------------------
class KeySender:
    """Sends key taps on a worker thread.

    A tap blocks for its hold time, so it must never run inside a BLE
    notification callback -- that callback runs on the event loop that also
    keeps the connection alive.
    """

    def __init__(
        self,
        on_error: Optional[Callable[[Exception], None]] = None,
        queue_limit: int = 32,
    ) -> None:
        self._queue: "queue.Queue[Optional[Tuple[str, int]]]" = queue.Queue(
            maxsize=queue_limit
        )
        self._on_error = on_error
        self._thread: Optional[threading.Thread] = None
        self._dropped = 0

    @property
    def dropped(self) -> int:
        """How many taps were discarded because the queue was full."""
        return self._dropped

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, name="keys", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        if self._thread is None:
            return
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            pass
        self._thread.join(timeout)
        self._thread = None

    def tap(self, name: str, hold_ms: int) -> None:
        """Queue a tap. Never blocks and never raises."""
        try:
            self._queue.put_nowait((name, hold_ms))
        except queue.Full:
            self._dropped += 1
            log.warning("key queue full, dropped a %r tap", name)

    def _run(self) -> None:
        while True:
            item = self._queue.get()
            if item is None:
                return
            name, hold_ms = item
            try:
                tap(name, hold_ms)
            except Exception as exc:  # noqa: BLE001 -- must never kill the thread
                log.error("could not send key %r: %s", name, exc)
                if self._on_error is not None:
                    try:
                        self._on_error(exc)
                    except Exception:  # noqa: BLE001
                        log.exception("key error handler raised")

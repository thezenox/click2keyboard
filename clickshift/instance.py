"""Single-instance guard.

Two copies running at once fight over the Click and produce exactly the kind of
intermittent nonsense that is impossible to debug, so the second one refuses to
start.
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
from typing import Optional

ERROR_ALREADY_EXISTS = 183

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
kernel32.CreateMutexW.argtypes = (wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR)
kernel32.CreateMutexW.restype = wintypes.HANDLE

#: Keep a reference for the lifetime of the process; the mutex is released when
#: the handle is closed, which happens when we exit.
_handle: Optional[int] = None


def acquire(name: str = "ZwiftClickKeys.SingleInstance") -> bool:
    """Return True if this process is the first instance."""
    global _handle
    ctypes.set_last_error(0)
    handle = kernel32.CreateMutexW(None, False, name)
    if not handle:
        return True  # cannot tell; do not block the user
    if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
        return False
    _handle = handle
    return True

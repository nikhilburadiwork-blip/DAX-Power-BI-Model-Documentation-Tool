"""Close the Microsoft sign-in window that can stop Power BI Desktop from opening a file.

Reading a local file does not need an account, so the window can simply be closed.
"""
from __future__ import annotations

import ctypes
from collections.abc import Callable
from ctypes import wintypes

import psutil

_user32 = ctypes.WinDLL("user32")
_Visit = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
_user32.EnumWindows.argtypes = [_Visit, wintypes.LPARAM]
_user32.EnumChildWindows.argtypes = [wintypes.HWND, _Visit, wintypes.LPARAM]
_user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
_user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
_user32.GetWindow.argtypes, _user32.GetWindow.restype = [wintypes.HWND, wintypes.UINT], wintypes.HWND
_user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
_GW_OWNER, _WM_CLOSE = 4, 0x0010


def _class_name(window: int) -> str:
    text = ctypes.create_unicode_buffer(256)
    _user32.GetClassNameW(window, text, 256)
    return text.value


def _process_id(window: int) -> int:
    pid = wintypes.DWORD()
    _user32.GetWindowThreadProcessId(window, ctypes.byref(pid))
    return pid.value


def _collect(enumerate_windows: Callable) -> list[int]:
    found: list[int] = []

    @_Visit
    def visit(window, _):
        found.append(window)
        return True

    enumerate_windows(visit)
    return found


def _is_sign_in(window: int) -> bool:
    if _class_name(window) != "ApplicationFrameWindow":
        return False
    for child in _collect(lambda visit: _user32.EnumChildWindows(window, visit, 0)):
        try:
            if psutil.Process(_process_id(child)).name() == "Microsoft.AAD.BrokerPlugin.exe":
                return True
        except psutil.Error:
            continue
    return False


def open_sign_ins() -> set[int]:
    """Sign-in windows on screen now, for any app."""
    return {w for w in _collect(lambda visit: _user32.EnumWindows(visit, 0)) if _is_sign_in(w)}


def is_blocked(pid: int) -> bool:
    """Whether a sign-in window is holding up this process."""
    for window in _collect(lambda visit: _user32.EnumWindows(visit, 0)):
        if _class_name(window) == "ProxyModalWindow":
            owner = _user32.GetWindow(window, _GW_OWNER)
            if owner and _process_id(owner) == pid:
                return True
    return False


def dismiss(pid: int, already_open: set[int]) -> None:
    """Close sign-in windows that opened since, but only while one is blocking this process."""
    if is_blocked(pid):
        for window in open_sign_ins() - already_open:
            _user32.PostMessageW(window, _WM_CLOSE, 0, 0)

"""Narrow callout banner along the bottom of the ND windows.

Frameless, topmost, click-through, no activation. It is not parented to
WASMINSTRUMENT or to the ND window, so it cannot steal focus or flicker
the mouse. Position follows the ND rectangle.
"""
from __future__ import annotations

import ctypes
import threading
import time
from ctypes import wintypes
from typing import Callable

ND_TITLES = {
    "nd": "Fenix Display — ND",
    "ndf": "Fenix Display — ND FO",
}
HOLD_INFO_SEC = 6.0
HOLD_WARN_SEC = 4.0
BAR_H = 36
BAR_MARGIN_X = 10
BAR_MARGIN_BOTTOM = 14

class _PAINTSTRUCT(ctypes.Structure):
    _fields_ = [
        ("hdc", ctypes.c_void_p),
        ("fErase", ctypes.c_int),
        ("rcPaint", wintypes.RECT),
        ("fRestore", ctypes.c_int),
        ("fIncUpdate", ctypes.c_int),
        ("rgbReserved", ctypes.c_byte * 32),
    ]


_started = False
_lock = threading.Lock()
_paint: dict[int, tuple[str, str]] = {}


def banner_frame(
    previous: tuple[str, float, str, str] | None,
    status: dict,
    enabled: bool,
    now: float,
) -> tuple[tuple[str, float, str, str] | None, str, str]:
    """Decide the text currently on the banner.

    A new callout replaces the text and color immediately. The previous
    callout stays up until its own hold ends, including across samples that
    carry no new callout id.
    """
    if not enabled:
        return None, "", "info"
    phase = str(status.get("phase") or "STANDBY")
    message = str(status.get("message") or "")
    kind = str(status.get("callout_kind") or "info")
    ident = str(status.get("callout_id") or "")
    if kind not in ("warn", "info"):
        kind = "info"
    live = bool(ident) and message not in ("", "No runway advisory") and phase != ""
    if live:
        if previous is None or previous[0] != ident:
            active = (ident, now, message, kind)
        else:
            active = (ident, previous[1], message, kind)
    else:
        active = previous
    if active is None:
        return None, "", "info"
    hold = HOLD_WARN_SEC if active[3] == "warn" else HOLD_INFO_SEC
    if now - active[1] <= hold and active[2]:
        return active, active[2], active[3]
    if live:
        return active, "", active[3]
    return None, "", "info"


def start_nd_banners(status_fn: Callable[[], dict], enabled_fn: Callable[[], bool]) -> None:
    global _started
    with _lock:
        if _started:
            return
        _started = True
    threading.Thread(
        target=_thread_main,
        args=(status_fn, enabled_fn),
        name="vraas-nd-banner",
        daemon=True,
    ).start()


def _thread_main(status_fn: Callable[[], dict], enabled_fn: Callable[[], bool]) -> None:
    user32 = ctypes.windll.user32
    gdi32 = ctypes.windll.gdi32
    kernel32 = ctypes.windll.kernel32

    WM_DESTROY = 0x0002
    WM_PAINT = 0x000F
    WM_ERASEBKGND = 0x0014
    WM_MOUSEACTIVATE = 0x0021
    MA_NOACTIVATE = 3
    WS_POPUP = 0x80000000
    WS_EX_TOPMOST = 0x00000008
    WS_EX_TOOLWINDOW = 0x00000080
    WS_EX_NOACTIVATE = 0x08000000
    WS_EX_TRANSPARENT = 0x00000020
    SWP_NOACTIVATE = 0x0010
    SWP_SHOWWINDOW = 0x0040
    SWP_HIDEWINDOW = 0x0080
    PM_REMOVE = 0x0001
    HWND_TOPMOST = ctypes.c_void_p(-1)

    WNDPROC = ctypes.WINFUNCTYPE(
        ctypes.c_ssize_t, ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t, ctypes.c_ssize_t
    )

    def _proc(hwnd, msg, wparam, lparam):
        hwnd_i = int(hwnd)
        if msg == WM_MOUSEACTIVATE or msg == 0x0084:
            return MA_NOACTIVATE if msg == WM_MOUSEACTIVATE else -1
        if msg == WM_ERASEBKGND:
            return 1
        if msg == WM_PAINT:
            ps = _PAINTSTRUCT()
            hdc = user32.BeginPaint(hwnd, ctypes.byref(ps))
            text, kind = _paint.get(hwnd_i, ("", "info"))
            if kind == "warn":
                bg, fg = 0x0008142A, 0x0046A0FF
            else:
                bg, fg = 0x001C2806, 0x00D6FF78
            rect = wintypes.RECT()
            user32.GetClientRect(hwnd, ctypes.byref(rect))
            brush = gdi32.CreateSolidBrush(bg)
            user32.FillRect(hdc, ctypes.byref(rect), brush)
            gdi32.DeleteObject(brush)
            gdi32.SetBkMode(hdc, 1)
            gdi32.SetTextColor(hdc, fg)
            font = gdi32.CreateFontW(
                -20, 0, 0, 0, 700, 0, 0, 0, 0, 0, 0, 0, 0, "Segoe UI"
            )
            old = gdi32.SelectObject(hdc, font)
            user32.DrawTextW(hdc, text, -1, ctypes.byref(rect), 0x0025)
            gdi32.SelectObject(hdc, old)
            gdi32.DeleteObject(font)
            user32.EndPaint(hwnd, ctypes.byref(ps))
            return 0
        if msg == WM_DESTROY:
            return 0
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    proc = WNDPROC(_proc)

    class WNDCLASSW(ctypes.Structure):
        _fields_ = [
            ("style", ctypes.c_uint),
            ("lpfnWndProc", ctypes.c_void_p),
            ("cbClsExtra", ctypes.c_int),
            ("cbWndExtra", ctypes.c_int),
            ("hInstance", ctypes.c_void_p),
            ("hIcon", ctypes.c_void_p),
            ("hCursor", ctypes.c_void_p),
            ("hbrBackground", ctypes.c_void_p),
            ("lpszMenuName", ctypes.c_wchar_p),
            ("lpszClassName", ctypes.c_wchar_p),
        ]

    user32.CreateWindowExW.restype = ctypes.c_void_p
    user32.CreateWindowExW.argtypes = [
        ctypes.c_uint, ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
    ]
    user32.DefWindowProcW.restype = ctypes.c_ssize_t
    user32.DefWindowProcW.argtypes = [
        ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t, ctypes.c_ssize_t,
    ]
    user32.RegisterClassW.restype = ctypes.c_ushort
    user32.SetWindowPos.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_uint,
    ]
    user32.FindWindowW.restype = ctypes.c_void_p
    user32.FindWindowW.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p]
    user32.GetWindowRect.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.RECT)]
    user32.GetClientRect.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.RECT)]
    user32.ClientToScreen.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.POINT)]
    user32.IsWindow.argtypes = [ctypes.c_void_p]
    user32.IsWindowVisible.argtypes = [ctypes.c_void_p]
    user32.IsIconic.argtypes = [ctypes.c_void_p]
    user32.InvalidateRect.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int]
    user32.BeginPaint.restype = ctypes.c_void_p
    user32.BeginPaint.argtypes = [ctypes.c_void_p, ctypes.POINTER(_PAINTSTRUCT)]
    user32.EndPaint.argtypes = [ctypes.c_void_p, ctypes.POINTER(_PAINTSTRUCT)]
    user32.FillRect.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
    user32.DrawTextW.argtypes = [
        ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint,
    ]
    gdi32.CreateSolidBrush.restype = ctypes.c_void_p
    gdi32.CreateSolidBrush.argtypes = [ctypes.c_uint]
    gdi32.CreateFontW.restype = ctypes.c_void_p
    gdi32.CreateFontW.argtypes = [
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        ctypes.c_uint, ctypes.c_uint, ctypes.c_uint, ctypes.c_uint,
        ctypes.c_uint, ctypes.c_uint, ctypes.c_uint, ctypes.c_uint, ctypes.c_wchar_p,
    ]
    gdi32.SelectObject.restype = ctypes.c_void_p
    gdi32.SelectObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    gdi32.DeleteObject.argtypes = [ctypes.c_void_p]
    gdi32.SetTextColor.argtypes = [ctypes.c_void_p, ctypes.c_uint]
    gdi32.SetBkMode.argtypes = [ctypes.c_void_p, ctypes.c_int]

    instance = kernel32.GetModuleHandleW(None)
    cls = WNDCLASSW()
    cls.lpfnWndProc = ctypes.cast(proc, ctypes.c_void_p)
    cls.hInstance = instance
    cls.lpszClassName = "MyOwnA320VraasBanner"
    user32.RegisterClassW.argtypes = [ctypes.POINTER(WNDCLASSW)]
    user32.RegisterClassW(ctypes.byref(cls))

    banners: dict[str, int] = {}
    for key in ND_TITLES:
        hwnd = user32.CreateWindowExW(
            WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE | WS_EX_TRANSPARENT,
            "MyOwnA320VraasBanner",
            "",
            WS_POPUP,
            0, 0, 200, BAR_H,
            None, None, instance, None,
        )
        banners[key] = int(hwnd or 0)

    seen: dict[str, tuple[str, float, str, str]] = {}
    last_draw: dict[str, tuple[str, str]] = {}
    last_pos: dict[str, tuple[int, int, int, int]] = {}
    msg = wintypes.MSG()
    user32.PeekMessageW.argtypes = [
        ctypes.POINTER(wintypes.MSG), ctypes.c_void_p,
        ctypes.c_uint, ctypes.c_uint, ctypes.c_uint,
    ]

    while True:
        while user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, PM_REMOVE):
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
        try:
            enabled = bool(enabled_fn())
            status = status_fn() or {}
        except Exception:
            enabled = False
            status = {}
        now = time.time()
        active, visible_text, kind = banner_frame(seen.get("active"), status, enabled, now)
        if active is None:
            seen.pop("active", None)
        else:
            seen["active"] = active
        for key, title in ND_TITLES.items():
            banner = banners.get(key) or 0
            if not banner:
                continue
            target = int(user32.FindWindowW(None, title) or 0)
            show = bool(visible_text) and target and user32.IsWindow(target) and user32.IsWindowVisible(target) and not user32.IsIconic(target)
            if not show:
                if last_pos.get(key) is not None:
                    user32.SetWindowPos(banner, HWND_TOPMOST, 0, 0, 0, 0, SWP_NOACTIVATE | SWP_HIDEWINDOW)
                    last_pos.pop(key, None)
                    last_draw.pop(key, None)
                continue
            client = wintypes.RECT()
            origin = wintypes.POINT(0, 0)
            user32.GetClientRect(target, ctypes.byref(client))
            user32.ClientToScreen(target, ctypes.byref(origin))
            client_w = int(client.right - client.left)
            client_h = int(client.bottom - client.top)
            width = max(80, client_w - BAR_MARGIN_X * 2)
            x = int(origin.x) + BAR_MARGIN_X
            y = int(origin.y) + client_h - BAR_MARGIN_BOTTOM - BAR_H
            tone = "warn" if kind == "warn" else "info"
            _paint[banner] = (visible_text, tone)
            pos = (x, y, width, BAR_H)
            signature = (visible_text, tone)
            if last_pos.get(key) == pos and last_draw.get(key) == signature:
                continue
            last_pos[key] = pos
            user32.SetWindowPos(
                banner, HWND_TOPMOST, x, y, width, BAR_H,
                SWP_NOACTIVATE | SWP_SHOWWINDOW,
            )
            if last_draw.get(key) != signature:
                last_draw[key] = signature
                user32.InvalidateRect(banner, None, 1)
        time.sleep(0.05)

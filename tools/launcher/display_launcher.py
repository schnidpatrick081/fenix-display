#!/usr/bin/env python3
"""
MyOwnA320 desktop display launcher — additive, uses :8765.

DUs open in real Edge --app windows (GPU). Launcher panel stays pywebview.
Fallback: --webview for embedded WebView2 (slower SVG).

Host, on this PC only. The address is detected here and is never stored for other PCs:
  python tools/launcher/display_launcher.py
Layout and Edge profiles: %LOCALAPPDATA%\\MyOwnA320
"""
from __future__ import annotations

import argparse
import ctypes
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

def _bundle_root() -> Path:
    if getattr(sys, "frozen", False):
        return Path(getattr(sys, "_MEIPASS"))
    return Path(__file__).resolve().parents[2]


PROJECT = _bundle_root()
TOOLS = PROJECT / "tools"
LAUNCHER_DIR = TOOLS / "launcher"
if str(LAUNCHER_DIR) not in sys.path:
    sys.path.insert(0, str(LAUNCHER_DIR))
# Installer (Program Files) is read-only. Each PC keeps its own layout here.
DATA_DIR = Path(os.environ.get("LOCALAPPDATA") or str(LAUNCHER_DIR)) / "MyOwnA320"
try:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
except Exception:
    DATA_DIR = LAUNCHER_DIR
LAYOUT_PATH = DATA_DIR / "display_launcher_layout.json"
_BUNDLED_LAYOUT = LAUNCHER_DIR / "layout.json"
if not LAYOUT_PATH.is_file() and _BUNDLED_LAYOUT.is_file() and LAYOUT_PATH != _BUNDLED_LAYOUT:
    try:
        shutil.copy2(_BUNDLED_LAYOUT, LAYOUT_PATH)
    except Exception:
        pass
UI_PATH = LAUNCHER_DIR / "ui.html"
DEFAULT_ORIGIN = "http://127.0.0.1:8765"


def _lan_ipv4() -> list[str]:
    found: list[str] = []

    def add(ip: str) -> None:
        if not ip or ip.startswith("127.") or ip in found:
            return
        found.append(ip)

    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.connect(("8.8.8.8", 80))
            add(sock.getsockname()[0])
        finally:
            sock.close()
    except Exception:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            add(info[4][0])
    except Exception:
        pass
    return found


def _own_origin() -> str:
    ips = _lan_ipv4()
    if ips:
        return f"http://{ips[0]}:8765"
    return DEFAULT_ORIGIN


def _url_host(url: str) -> str:
    try:
        return (urlparse(_normalize_origin(url)).hostname or "").lower()
    except Exception:
        return ""


def _belongs_to_this_pc(url: str) -> bool:
    host = _url_host(url)
    if host in ("", "127.0.0.1", "localhost", "::1"):
        return True
    return host in {ip.lower() for ip in _lan_ipv4()}


def _firewall_allows_8765() -> bool:
    """True when an enabled inbound rule already allows TCP 8765."""
    try:
        out = subprocess.check_output(
            ["netsh", "advfirewall", "firewall", "show", "rule", "name=all"],
            text=True,
            errors="replace",
            timeout=25,
        )
    except Exception:
        return False
    for block in out.split("----------------------------------------------------------------------"):
        low = block.lower()
        if "8765" not in block:
            continue
        if "tcp" not in low:
            continue
        if "eingehend" not in low:
            continue
        if "zulassen" not in low:
            continue
        if "aktiviert:" in low and "nein" in low.split("aktiviert:", 1)[1][:24]:
            continue
        return True
    return False


def _open_firewall_8765() -> dict:
    if _firewall_allows_8765():
        return {"ok": True, "already": True, "message": "Port 8765 ist bereits freigegeben."}
    cmd = Path(tempfile.gettempdir()) / "MyOwnA320_open_port_8765.cmd"
    cmd.write_text(
        "@echo off\r\n"
        "netsh advfirewall firewall add rule "
        "name=\"MyOwnA320 Preview 8765\" dir=in action=allow protocol=TCP "
        "localport=8765 profile=private,domain\r\n",
        encoding="ascii",
    )
    try:
        subprocess.run(
            [
                "powershell", "-NoProfile", "-Command",
                "Start-Process -FilePath '%s' -Verb RunAs -Wait" % str(cmd),
            ],
            timeout=120,
            check=False,
        )
    except Exception as exc:
        return {"ok": False, "message": "Freigabe fehlgeschlagen: %s" % exc}
    finally:
        try:
            cmd.unlink()
        except Exception:
            pass
    if _firewall_allows_8765():
        return {"ok": True, "already": False, "message": "Port 8765 ist freigegeben. Andere PCs können die Displays laden."}
    return {"ok": False, "message": "Freigabe abgebrochen. Die Windows-Abfrage muss mit Ja bestätigt werden."}
DEFAULT_BASE = DEFAULT_ORIGIN + "/pfd/pfd.html"
PREVIEW_HTML = TOOLS / "pfd" / "pfd.html"
EDGE_PROFILES = DATA_DIR / "edge_profiles"


def _cache_bust() -> str:
    """Strong cache-buster so Edge/WebView2 cannot keep a stale DU build."""
    now = int(time.time() * 1000)
    mt = int(PREVIEW_HTML.stat().st_mtime) if PREVIEW_HTML.is_file() else now
    extras = 0
    for rel in (
        "tools/pfd/pfd.html",
        "tools/nd/nd.html",
        "tools/ewd/ewd.html",
        "tools/sd/sd.html",
        "tools/pfd_fo/pfd.html",
        "tools/nd_fo/nd.html",
        "tools/isis/isis.html",
    ):
        p = PROJECT / rel
        if p.is_file():
            extras ^= int(p.stat().st_mtime)
    return f"t={now}&v={mt}&src={extras & 0xFFFFFFFF}&nocache={now}"


DU_TITLES = {
    "pfd": "Fenix Display — PFD",
    "nd": "Fenix Display — ND",
    "ewd": "Fenix Display — Upper ECAM",
    "sd": "Fenix Display — Lower ECAM",
    "isis": "Fenix Display — ISIS",
    "pfdf": "Fenix Display — PFD FO",
    "ndf": "Fenix Display — ND FO",
    "efbc": "Fenix Display — EFB Captain",
}

DU_PATH_OVERRIDES = {
    "pfd": "/pfd/pfd.html",
    "nd": "/nd/nd.html",
    "ewd": "/ewd/ewd.html",
    "sd": "/sd/sd.html",
    "isis": "/isis/isis.html",
    "pfdf": "/pfd_fo/pfd.html",
    "ndf": "/nd_fo/nd.html",
    "efbc": "/efb/",
}


def _normalize_origin(url: str) -> str:
    u = (url or "").strip().rstrip("/")
    if not u:
        return DEFAULT_ORIGIN
    if "://" not in u:
        u = "http://" + u
    p = urlparse(u)
    if p.path and p.path not in ("", "/"):
        return f"{p.scheme}://{p.netloc}"
    return f"{p.scheme}://{p.netloc}"


def _load_layout() -> dict:
    if LAYOUT_PATH.is_file():
        try:
            cfg = json.loads(LAYOUT_PATH.read_text(encoding="utf-8"))
            if "showChrome" not in cfg:
                any_frame = any(
                    isinstance(g, dict) and not g.get("frameless", False)
                    for g in (cfg.get("displays") or {}).values()
                )
                cfg["showChrome"] = bool(any_frame if (cfg.get("displays") or {}) else True)
            if "duEngine" not in cfg:
                cfg["duEngine"] = "edge"  # real Edge --app (fast); "webview" = embedded
            return cfg
        except Exception:
            pass
    return {
        "autoStart": True,
        "showChrome": True,
        "duEngine": "edge",
        "selected": ["pfd", "nd", "ewd", "sd", "isis"],
        "baseUrl": DEFAULT_BASE,
        "serverUrl": DEFAULT_ORIGIN,
        "liveMode": "live_fenix",
        "displays": {
            k: {"x": 40 + i * 40, "y": 40 + i * 40, "width": 720, "height": 720, "scale": 1.0, "frameless": False}
            for i, k in enumerate(("pfd", "nd", "ewd", "sd", "isis"))
        },
    }


def _save_layout(cfg: dict) -> None:
    LAYOUT_PATH.write_text(json.dumps(cfg, indent=2), encoding="utf-8")


def _server_up(origin: str, timeout: float = 0.8) -> bool:
    try:
        base = _normalize_origin(origin)
        urllib.request.urlopen(base + "/api/live/status", timeout=timeout)
        return True
    except Exception:
        return False


def _port_open(host: str, port: int, timeout: float = 0.3) -> bool:
    try:
        with socket.create_connection((host, port), timeout):
            return True
    except Exception:
        return False


def _server_log_tail(path: Path) -> str:
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except Exception:
        return ""
    for line in reversed(lines):
        text = line.strip()
        if text:
            return text[:180]
    return ""


def _stop_preview_processes() -> None:
    """Stop only preview_server.py. The launcher and the panels stay up."""
    script = (
        "Get-CimInstance Win32_Process -Filter \"Name = 'python.exe'\" | "
        "Where-Object { $_.CommandLine -and $_.CommandLine.Contains('preview_server.py') } | "
        "ForEach-Object { Stop-Process -Id $_.ProcessId -Force }"
    )
    try:
        subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=8,
            check=False,
        )
    except Exception:
        pass


def _find_edge() -> str | None:
    for base in (
        os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"),
        os.environ.get("PROGRAMFILES", r"C:\Program Files"),
        os.environ.get("LOCALAPPDATA", ""),
    ):
        if not base:
            continue
        for rel in (
            r"Microsoft\Edge\Application\msedge.exe",
            r"Microsoft\Edge Beta\Application\msedge.exe",
            r"Microsoft\Edge Dev\Application\msedge.exe",
        ):
            p = Path(base) / rel
            if p.is_file():
                return str(p)
    return None


def _as_bool(value, default: bool = True) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() not in ("0", "false", "no", "off", "")
    if value is None:
        return default
    return bool(value)


WM_NCCALCSIZE = 0x0083
WM_NCHITTEST = 0x0084
_SUBCLASS_ID = 0xA320C1
_HOOKED_CAPTION: set[int] = set()


@ctypes.WINFUNCTYPE(
    ctypes.c_ssize_t,
    ctypes.c_void_p,
    ctypes.c_uint,
    ctypes.c_size_t,
    ctypes.c_ssize_t,
    ctypes.c_size_t,
    ctypes.c_void_p,
)
def _edge_caption_proc(hwnd, msg, wparam, lparam, uid, refdata):
    """Drop Edge's caption. The top edge still drags, the outer edge still resizes."""
    if msg == WM_NCCALCSIZE:
        return 0
    if msg == WM_NCHITTEST:
        user32 = ctypes.windll.user32
        x = ctypes.c_short(int(lparam) & 0xFFFF).value
        y = ctypes.c_short((int(lparam) >> 16) & 0xFFFF).value
        rect = ctypes.wintypes.RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(rect))
        edge = 8
        left = x < rect.left + edge
        right = x >= rect.right - edge
        top = y < rect.top + edge
        bottom = y >= rect.bottom - edge
        if top and left:
            return 13
        if top and right:
            return 14
        if bottom and left:
            return 16
        if bottom and right:
            return 17
        if left:
            return 10
        if right:
            return 11
        if bottom:
            return 15
        if top or y < rect.top + 28:
            return 2
        return 1
    return ctypes.windll.comctl32.DefSubclassProc(hwnd, msg, wparam, lparam)


def _edge_caption_hook(hwnd: int, hide: bool) -> None:
    lib = ctypes.windll.comctl32
    if not getattr(_edge_caption_hook, "_ready", False):
        class INITCOMMONCONTROLSEX(ctypes.Structure):
            _fields_ = [("dwSize", ctypes.c_uint), ("dwICC", ctypes.c_uint)]
        icc = INITCOMMONCONTROLSEX(ctypes.sizeof(INITCOMMONCONTROLSEX), 0x00004000)
        try:
            lib.InitCommonControlsEx(ctypes.byref(icc))
        except Exception:
            pass
        lib.SetWindowSubclass.argtypes = [
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_size_t
        ]
        lib.SetWindowSubclass.restype = ctypes.c_bool
        lib.RemoveWindowSubclass.argtypes = [
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t
        ]
        lib.RemoveWindowSubclass.restype = ctypes.c_bool
        lib.DefSubclassProc.argtypes = [
            ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t, ctypes.c_ssize_t
        ]
        lib.DefSubclassProc.restype = ctypes.c_ssize_t
        _edge_caption_hook._ready = True
    hwnd = int(hwnd)
    if hide:
        if hwnd not in _HOOKED_CAPTION and lib.SetWindowSubclass(hwnd, _edge_caption_proc, _SUBCLASS_ID, 0):
            _HOOKED_CAPTION.add(hwnd)
    elif hwnd in _HOOKED_CAPTION:
        lib.RemoveWindowSubclass(hwnd, _edge_caption_proc, _SUBCLASS_ID)
        _HOOKED_CAPTION.discard(hwnd)


def _set_edge_chrome(hwnd: int, show: bool, title: str) -> None:
    """Edge draws its own caption. WS_POPUP removes that bar and the MyOwnA320 title."""
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    GWL_STYLE = -16
    GWL_EXSTYLE = -20
    WS_CAPTION = 0x00C00000
    WS_THICKFRAME = 0x00040000
    WS_BORDER = 0x00800000
    WS_DLGFRAME = 0x00400000
    WS_SYSMENU = 0x00080000
    WS_MINIMIZEBOX = 0x00020000
    WS_MAXIMIZEBOX = 0x00010000
    WS_POPUP = 0x80000000
    WS_OVERLAPPEDWINDOW = 0x00CF0000
    WS_VISIBLE = 0x10000000
    WS_CLIPSIBLINGS = 0x04000000
    WS_CLIPCHILDREN = 0x02000000
    WS_EX_DLGMODALFRAME = 0x00000001
    WS_EX_WINDOWEDGE = 0x00000100
    WS_EX_CLIENTEDGE = 0x00000200
    WS_EX_STATICEDGE = 0x00020000
    SWP_FRAMECHANGED = 0x0020
    SWP_NOZORDER = 0x0004
    SWP_NOACTIVATE = 0x0010
    CAPTION_BITS = (
        WS_CAPTION | WS_THICKFRAME | WS_BORDER | WS_DLGFRAME
        | WS_SYSMENU | WS_MINIMIZEBOX | WS_MAXIMIZEBOX
    )
    user32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
    user32.GetWindowLongPtrW.argtypes = [ctypes.c_void_p, ctypes.c_int]
    user32.SetWindowLongPtrW.restype = ctypes.c_ssize_t
    user32.SetWindowLongPtrW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_ssize_t]
    if not user32.IsWindow(hwnd):
        return
    _edge_caption_hook(hwnd, not show)
    cur = int(user32.GetWindowLongPtrW(hwnd, GWL_STYLE)) & 0xFFFFFFFF
    nlen = int(user32.GetWindowTextLengthW(hwnd))
    shown = WS_OVERLAPPEDWINDOW | WS_VISIBLE | WS_CLIPSIBLINGS | WS_CLIPCHILDREN
    if show:
        if cur == shown and nlen > 0:
            return
    elif (cur & CAPTION_BITS) == 0 and (cur & WS_POPUP) and nlen == 0:
        return
    rect = wintypes.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(rect))
    if show:
        style = shown
        text = title
        ex_clear = 0
    else:
        style = (cur & ~CAPTION_BITS) | WS_POPUP | WS_VISIBLE | WS_CLIPSIBLINGS | WS_CLIPCHILDREN
        text = ""
        ex_clear = WS_EX_DLGMODALFRAME | WS_EX_WINDOWEDGE | WS_EX_CLIENTEDGE | WS_EX_STATICEDGE
    user32.SetWindowLongPtrW(hwnd, GWL_STYLE, style)
    if ex_clear:
        ex = int(user32.GetWindowLongPtrW(hwnd, GWL_EXSTYLE)) & 0xFFFFFFFF
        user32.SetWindowLongPtrW(hwnd, GWL_EXSTYLE, ex & ~ex_clear)
    user32.SetWindowTextW(hwnd, text)
    try:
        dwmapi = ctypes.windll.dwmapi
        policy = ctypes.c_int(0 if show else 1)
        dwmapi.DwmSetWindowAttribute(hwnd, 2, ctypes.byref(policy), ctypes.sizeof(policy))
    except Exception:
        pass
    user32.SetWindowPos(
        hwnd, 0,
        int(rect.left), int(rect.top),
        int(max(80, rect.right - rect.left)), int(max(80, rect.bottom - rect.top)),
        SWP_FRAMECHANGED | SWP_NOZORDER | SWP_NOACTIVATE,
    )


def _find_titled_hwnd(titles: tuple[str, ...] | set[str]) -> int | None:
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    wanted = set(titles)
    found = []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    def _enum(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        buf = ctypes.create_unicode_buffer(512)
        user32.GetWindowTextW(hwnd, buf, 512)
        title = buf.value or ""
        if title in wanted and "Cursor" not in title:
            found.append(int(hwnd))
            return False
        return True

    user32.EnumWindows(_enum, 0)
    return found[0] if found else None


def _du_window_titles(du: str) -> tuple[str, ...]:
    base = DU_TITLES.get(du) or du
    legacy = {
        "pfd": ("MyOwnA320 — PFD", "MyOwnA320 — PFD FAST"),
        "nd": ("MyOwnA320 — ND", "MyOwnA320 — ND FAST"),
        "ewd": ("MyOwnA320 — Upper ECAM", "MyOwnA320 — EWD FAST", "MyOwnA320 — EWD"),
        "sd": ("MyOwnA320 — Lower ECAM", "MyOwnA320 — SD FAST", "MyOwnA320 — SD"),
        "isis": ("MyOwnA320 — ISIS",),
        "pfdf": ("MyOwnA320 — PFD FO",),
        "ndf": ("MyOwnA320 — ND FO",),
        "efbc": ("MyOwnA320 — EFB Captain",),
    }.get(du, ())
    titles = (base,) + tuple(t for t in legacy if t != base)
    if du == "efbc":
        return titles + ("FenixSim EFB",)
    return titles


def _is_display_title(title: str) -> bool:
    if not title or "Cursor" in title:
        return False
    return title.startswith("MyOwnA320 —") or title.startswith("Fenix Display —")


_CHROME_MEMORY: dict[int, str] = {}


def _display_title(title: str) -> str | None:
    if not title or "Cursor" in title or "Launcher" in title:
        return None
    if _is_display_title(title):
        return title
    return None


def _sync_edge_chrome(show: bool, remembered: dict[int, str]) -> None:
    """Re-apply the title bar on the open display windows. Does not hide or close them."""
    import ctypes

    user32 = ctypes.windll.user32
    found: dict[int, str] = {}

    @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    def _enum(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        buf = ctypes.create_unicode_buffer(512)
        user32.GetWindowTextW(hwnd, buf, 512)
        hwnd_i = int(hwnd)
        label = _display_title(buf.value or "")
        if label:
            found[hwnd_i] = label
            remembered[hwnd_i] = label
        elif hwnd_i in remembered:
            found[hwnd_i] = remembered[hwnd_i]
        return True

    user32.EnumWindows(_enum, 0)
    for hwnd in list(remembered):
        if not user32.IsWindow(hwnd):
            remembered.pop(hwnd, None)
    for hwnd, label in found.items():
        _set_edge_chrome(hwnd, show, label if show else "")


def _chrome_keeper_loop() -> None:
    """Keep the checkbox result. Edge puts the caption back; this puts it away again."""
    import ctypes

    kernel32 = ctypes.windll.kernel32
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    kernel32.SetLastError.argtypes = [ctypes.c_uint]
    handle = None
    while True:
        kernel32.SetLastError(0)
        handle = kernel32.CreateMutexW(None, False, "Local\\MyOwnA320ChromeKeeper")
        if handle and kernel32.GetLastError() != 183:
            break
        time.sleep(0.5)
    remembered: dict[int, str] = {}
    while True:
        try:
            cfg = _load_layout()
            _sync_edge_chrome(_as_bool(cfg.get("showChrome", True), True), remembered)
        except Exception:
            pass
        time.sleep(0.35)


def _title_du_map() -> dict[str, str]:
    out = {}
    for du in DU_TITLES:
        for title in _du_window_titles(du):
            out[title] = du
    return out


def _strip_edge_caption(titles: tuple[str, ...], x: int, y: int, w: int, h: int, tries: int = 24) -> bool:
    """Drop the Edge title bar and put the window back on the saved outer rect."""
    import ctypes

    user32 = ctypes.windll.user32
    dwmapi = ctypes.windll.dwmapi
    GWL_STYLE = -16
    WS_CAPTION = 0x00C00000
    WS_THICKFRAME = 0x00040000
    WS_BORDER = 0x00800000
    WS_DLGFRAME = 0x00400000
    WS_SYSMENU = 0x00080000
    SWP_FRAMECHANGED = 0x0020
    SWP_NOZORDER = 0x0004
    SWP_NOACTIVATE = 0x0010
    wanted = set(titles)
    user32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
    user32.GetWindowLongPtrW.argtypes = [ctypes.c_void_p, ctypes.c_int]
    user32.SetWindowLongPtrW.restype = ctypes.c_ssize_t
    user32.SetWindowLongPtrW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_ssize_t]

    found = []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    def _enum(hwnd, _lparam):
        buf = ctypes.create_unicode_buffer(512)
        user32.GetWindowTextW(hwnd, buf, 512)
        title = buf.value or ""
        if title not in wanted or not user32.IsWindowVisible(hwnd):
            return True
        style = user32.GetWindowLongPtrW(hwnd, GWL_STYLE)
        style &= ~(WS_CAPTION | WS_THICKFRAME | WS_BORDER | WS_DLGFRAME | WS_SYSMENU)
        user32.SetWindowLongPtrW(hwnd, GWL_STYLE, style)
        user32.SetWindowPos(
            hwnd, 0, int(x), int(y), int(w), int(h),
            SWP_FRAMECHANGED | SWP_NOZORDER | SWP_NOACTIVATE,
        )
        black = ctypes.c_uint(0x000000)
        dwmapi.DwmSetWindowAttribute(hwnd, 34, ctypes.byref(black), ctypes.sizeof(black))
        found.append(int(hwnd))
        return True

    for _ in range(max(1, tries)):
        found.clear()
        user32.EnumWindows(_enum, 0)
        if found:
            return True
        time.sleep(0.15)
    return False


def _settle_edge_window(pid: int, titles: tuple[str, ...], x: int, y: int, w: int, h: int, strip_caption: bool) -> None:
    """Keep a new Edge window hidden until its real title exists, then show it once."""
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    dwmapi = ctypes.windll.dwmapi
    SW_HIDE = 0
    SW_SHOWNA = 8
    GWL_STYLE = -16
    WS_CAPTION = 0x00C00000
    WS_THICKFRAME = 0x00040000
    WS_BORDER = 0x00800000
    WS_DLGFRAME = 0x00400000
    WS_SYSMENU = 0x00080000
    SWP_FRAMECHANGED = 0x0020
    SWP_NOZORDER = 0x0004
    SWP_NOACTIVATE = 0x0010
    wanted = set(titles)
    user32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
    user32.GetWindowLongPtrW.argtypes = [ctypes.c_void_p, ctypes.c_int]
    user32.SetWindowLongPtrW.restype = ctypes.c_ssize_t
    user32.SetWindowLongPtrW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_ssize_t]
    kernel32 = ctypes.windll.kernel32
    TH32CS_SNAPPROCESS = 0x00000002

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", ctypes.c_wchar * 260),
        ]

    def _tree() -> set[int]:
        pids = {int(pid)}
        snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
        if not snap:
            return pids
        pe = PROCESSENTRY32W()
        pe.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        rows = []
        try:
            if kernel32.Process32FirstW(snap, ctypes.byref(pe)):
                while True:
                    rows.append((int(pe.th32ProcessID), int(pe.th32ParentProcessID)))
                    if not kernel32.Process32NextW(snap, ctypes.byref(pe)):
                        break
        finally:
            kernel32.CloseHandle(snap)
        changed = True
        while changed:
            changed = False
            for child, parent in rows:
                if parent in pids and child not in pids:
                    pids.add(child)
                    changed = True
        return pids

    tracked: dict[int, str] = {}
    deadline = time.time() + 6.0

    def _title_ok(title: str) -> bool:
        return title in wanted or _is_display_title(title)

    @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    def _enum(hwnd, _lparam):
        proc = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(proc))
        if int(proc.value) not in pids:
            return True
        buf = ctypes.create_unicode_buffer(512)
        user32.GetWindowTextW(hwnd, buf, 512)
        title = buf.value or ""
        if "Cursor" in title:
            return True
        tracked[int(hwnd)] = title
        return True

    def _place(hwnd: int) -> None:
        if strip_caption:
            _set_edge_chrome(hwnd, False, "")
            return
        rect = wintypes.RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(rect))
        if abs(int(rect.left) - int(x)) > 12 or abs(int(rect.top) - int(y)) > 12:
            user32.SetWindowPos(
                hwnd, 0, int(x), int(y), int(w), int(h),
                SWP_NOZORDER | SWP_NOACTIVATE,
            )

    while time.time() < deadline:
        pids = _tree()
        user32.EnumWindows(_enum, 0)
        ready = [hwnd for hwnd, title in tracked.items() if title in wanted and user32.IsWindow(hwnd)]
        if ready:
            for hwnd in ready:
                _place(hwnd)
            return
        time.sleep(0.03)
    for hwnd, title in list(tracked.items()):
        if user32.IsWindow(hwnd) and _title_ok(title):
            _place(hwnd)


def _close_display_windows() -> None:
    """Close every display Edge window. The Main and the Fenix EFB stay."""
    import ctypes

    user32 = ctypes.windll.user32

    @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    def _enum(hwnd, _lparam):
        buf = ctypes.create_unicode_buffer(512)
        user32.GetWindowTextW(hwnd, buf, 512)
        title = buf.value or ""
        if _is_display_title(title):
            user32.PostMessageW(int(hwnd), 0x0010, 0, 0)
        return True

    user32.EnumWindows(_enum, 0)
    try:
        raw = subprocess.check_output(
            [
                "powershell", "-NoProfile", "-Command",
                "Get-CimInstance Win32_Process -Filter \"Name='msedge.exe'\" | "
                "Where-Object { $_.CommandLine -like '*edge_profiles*' } | "
                "Select-Object -ExpandProperty ProcessId",
            ],
            text=True,
            timeout=8,
            stderr=subprocess.DEVNULL,
        )
    except Exception:
        return
    for line in raw.splitlines():
        pid = line.strip()
        if not pid.isdigit():
            continue
        subprocess.run(
            ["taskkill", "/PID", pid, "/T", "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
        )


class LauncherApi:
    def __init__(self, client_mode: bool = False, server_override: str | None = None, force_webview: bool = False):
        self.cfg = _load_layout()
        self.client_mode = client_mode
        self._closing = False
        self._skip_display_close = False
        self._main = None
        self.windows: dict = {}  # du -> webview window OR {"kind":"edge","proc":Popen}
        self._edge_wait: dict = {}  # du -> live url, opened before :8765 answered
        if server_override:
            self.cfg["serverUrl"] = _normalize_origin(server_override)
        if force_webview:
            self.cfg["duEngine"] = "webview"
        if "duEngine" not in self.cfg:
            self.cfg["duEngine"] = "edge"
        seat = str(self.cfg.get("seat") or "sim")
        if seat not in ("sim", "captain", "fo"):
            seat = "sim"
            self.cfg["seat"] = seat
        # Sim-PC stays on itself. Captain and FO keep the address they typed.
        if seat == "sim" and not self.client_mode and not _belongs_to_this_pc(str(self.cfg.get("serverUrl") or "")):
            self.cfg["serverUrl"] = DEFAULT_ORIGIN
            _save_layout(self.cfg)
        threading.Thread(target=_chrome_keeper_loop, daemon=True).start()
        threading.Thread(target=self._seat_heartbeat, daemon=True).start()
        threading.Thread(target=self._promote_when_server_up, daemon=True).start()
        threading.Thread(target=self._push_network, daemon=True).start()

    def _origin(self) -> str:
        return _normalize_origin(self.cfg.get("serverUrl") or DEFAULT_ORIGIN)

    def get_config(self):
        cfg = dict(self.cfg)
        seat = str(cfg.get("seat") or "sim")
        if seat not in ("sim", "captain", "fo"):
            seat = "sim"
        cfg["seat"] = seat
        cfg["clientMode"] = bool(self.client_mode) or seat in ("captain", "fo")
        network = str(cfg.get("network") or "msfs").lower()
        if network == "off":
            network = "msfs"
        cfg["network"] = network if network in ("msfs", "vatsim", "ivao") else "msfs"
        if seat == "sim" and not self.client_mode:
            cfg["serverUrl"] = DEFAULT_ORIGIN
        return cfg

    def set_network(self, mode: str):
        mode = str(mode or "msfs").lower()
        if mode == "off":
            mode = "msfs"
        if mode not in ("msfs", "vatsim", "ivao"):
            mode = "msfs"
        self.cfg["network"] = mode
        _save_layout(self.cfg)
        err = ""
        try:
            body = json.dumps({"mode": mode}).encode("utf-8")
            req = urllib.request.Request(
                self._origin() + "/api/traffic/network",
                data=body,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            urllib.request.urlopen(req, timeout=1.5).read()
        except Exception as exc:
            err = str(exc)
        return {"ok": not err, "mode": mode, "error": err}

    def _push_network(self):
        mode = str(self.cfg.get("network") or "msfs")
        for _ in range(40):
            if self._closing:
                return
            time.sleep(0.5)
            try:
                if not _server_up(self._origin(), timeout=0.4):
                    continue
            except Exception:
                continue
            self.set_network(mode)
            return

    def set_seat(self, role: str):
        role = str(role or "sim").lower()
        if role not in ("sim", "captain", "fo"):
            role = "sim"
        self.cfg["seat"] = role
        if role == "sim" and not self.client_mode:
            self.cfg["serverUrl"] = DEFAULT_ORIGIN
        _save_layout(self.cfg)
        return {"ok": True, "seat": role, "serverUrl": self._origin()}

    def link_status(self):
        try:
            raw = urllib.request.urlopen(self._origin() + "/api/live/links", timeout=0.8).read()
            data = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            data = {"ok": False, "seats": [], "error": str(exc)}
        data["seat"] = str(self.cfg.get("seat") or "sim")
        return data

    def _seat_heartbeat(self):
        while not self._closing:
            try:
                role = str(self.cfg.get("seat") or "sim")
                if role not in ("sim", "captain", "fo"):
                    role = "sim"
                panels = [str(x).lower() for x in (self.cfg.get("selected") or [])]
                body = json.dumps({
                    "role": role,
                    "name": socket.gethostname(),
                    "panels": panels,
                }).encode("utf-8")
                req = urllib.request.Request(
                    self._origin() + "/api/live/presence",
                    data=body,
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                urllib.request.urlopen(req, timeout=0.8).read()
            except Exception:
                pass
            time.sleep(2.0)

    def _promote_when_server_up(self):
        """Open the real display as soon as :8765 answers. Edge does not leave the error page by itself."""
        while not self._closing:
            time.sleep(0.25)
            web = []
            for du, win in list(self.windows.items()):
                if getattr(win, "_await_server", False):
                    web.append((du, win))
            edge = dict(getattr(self, "_edge_wait", {}) or {})
            if not web and not edge:
                continue
            origin = self._origin()
            if not _server_up(origin, timeout=0.4):
                continue
            mode = self.cfg.get("liveMode") or "live_fenix"
            for du, win in web:
                geo = (self.cfg.get("displays") or {}).get(du) or {}
                scale = float(geo.get("scale", 1.0) or 1.0)
                url = getattr(win, "_live_url", None) or self._du_url(du, mode, scale, origin)
                try:
                    win.load_url(url)
                    win._await_server = False
                except Exception:
                    pass
            for du, live_url in edge.items():
                if self._closing or not _server_up(origin, timeout=0.3):
                    break
                geo = (self.cfg.get("displays") or {}).get(du) or {}
                try:
                    x = int(geo.get("x", 40))
                    y = int(geo.get("y", 40))
                    w = int(geo.get("width", 900))
                    h = int(geo.get("height", 700))
                except (TypeError, ValueError):
                    x, y, w, h = 40, 40, 900, 700
                if self._open_edge_du(du, live_url, x, y, w, h):
                    self._edge_wait.pop(du, None)

    def start_server(self):
        """Start tools/server/preview_server.py when :8765 is down."""
        if _server_up(DEFAULT_ORIGIN):
            return {"ok": True, "running": True, "message": "Server läuft"}
        # A process can hold the port and still drop every /api/ reply.
        # Starting a second one cannot bind, so replace that process first.
        if _port_open("127.0.0.1", 8765):
            _stop_preview_processes()
            time.sleep(0.6)
        script = TOOLS / "server" / "preview_server.py"
        if not script.is_file():
            return {"ok": False, "running": False, "message": "preview_server.py fehlt"}
        if getattr(sys, "frozen", False):
            import preview_server
            threading.Thread(target=preview_server.main, name="fenix-server", daemon=True).start()
            for _ in range(25):
                time.sleep(0.2)
                if _server_up(DEFAULT_ORIGIN, timeout=0.5):
                    return {"ok": True, "running": True, "message": "Server läuft"}
            return {"ok": False, "running": False, "message": "Server startet nicht"}
        flags = subprocess.CREATE_NEW_PROCESS_GROUP | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        log_path = DATA_DIR / "preview_server.log"
        try:
            prev = getattr(self, "_server_log", None)
            if prev is not None:
                prev.close()
            self._server_log = open(log_path, "w", encoding="utf-8", errors="replace")
            proc = subprocess.Popen(
                [sys.executable, "-u", str(script)],
                cwd=str(PROJECT),
                creationflags=flags,
                stdout=self._server_log,
                stderr=subprocess.STDOUT,
            )
            self._server_proc = proc
        except Exception as exc:
            return {"ok": False, "running": False, "message": "Server startet nicht: " + str(exc)}
        # The process needs a moment before it accepts. Keep the log open.
        for _ in range(25):
            time.sleep(0.2)
            if _server_up(DEFAULT_ORIGIN, timeout=0.5):
                return {"ok": True, "running": True, "message": "Server läuft"}
            if proc.poll() is not None:
                break
        detail = _server_log_tail(log_path)
        if proc.poll() is not None:
            return {
                "ok": False,
                "running": False,
                "message": detail or "Server beendet, Port antwortet nicht",
            }
        return {
            "ok": False,
            "running": True,
            "message": "Server startet noch — Anzeige gleich neu öffnen",
        }

    def open_lan_port(self):
        """Windows-Firewall: TCP 8765 für andere PCs im privaten Netz freigeben."""
        return _open_firewall_8765()

    def save_config(self, patch: dict | None = None):
        if isinstance(patch, dict):
            self.cfg.update(patch)
        _save_layout(self.cfg)
        return self.cfg

    def _snapshot_edge_geos(self) -> None:
        """Remember the size the user dragged, including Edge windows."""
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        wanted = _title_du_map()
        rect = wintypes.RECT()

        @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
        def _enum(hwnd, _lparam):
            if not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd):
                return True
            buf = ctypes.create_unicode_buffer(512)
            user32.GetWindowTextW(hwnd, buf, 512)
            du = wanted.get(buf.value or "")
            if not du:
                return True
            user32.GetWindowRect(hwnd, ctypes.byref(rect))
            w = int(rect.right - rect.left)
            h = int(rect.bottom - rect.top)
            if w < 80 or h < 80:
                return True
            geo = self.cfg.setdefault("displays", {}).setdefault(du, {})
            geo["x"] = int(rect.left)
            geo["y"] = int(rect.top)
            geo["width"] = w
            geo["height"] = h
            return True

        user32.EnumWindows(_enum, 0)

    def save_selection(self, ids, auto_start=None, live_mode=None, show_chrome=None, server_url=None):
        """UI „Auswahl starten“ / Haken. Ohne diese Methode öffnet der Launcher nur PFD und ND."""
        self._snapshot_edge_geos()
        wanted = [str(x).lower() for x in (ids or []) if str(x).lower() in DU_TITLES]
        self.cfg["selected"] = wanted
        if auto_start is not None:
            self.cfg["autoStart"] = bool(auto_start)
        if live_mode:
            self.cfg["liveMode"] = str(live_mode)
        if show_chrome is not None:
            show = _as_bool(show_chrome, True)
            self.cfg["showChrome"] = show
            frameless = not show
            for geo in (self.cfg.get("displays") or {}).values():
                if isinstance(geo, dict):
                    geo["frameless"] = frameless
        seat = str(self.cfg.get("seat") or "sim")
        if server_url and seat == "sim" and not self.client_mode:
            self.cfg["serverUrl"] = DEFAULT_ORIGIN
        elif server_url:
            self.cfg["serverUrl"] = _normalize_origin(str(server_url))
        _save_layout(self.cfg)
        return self.cfg

    def set_show_chrome(self, show: bool, recreate: bool = True):
        return self.set_chrome(show, recreate)

    def set_chrome(self, show: bool, recreate: bool = True):
        self._snapshot_edge_geos()
        show = _as_bool(show, True)
        self.cfg["showChrome"] = show
        frameless = not show
        for geo in (self.cfg.get("displays") or {}).values():
            if isinstance(geo, dict):
                geo["frameless"] = frameless
        _save_layout(self.cfg)
        if recreate:
            self._apply_chrome(show)
        return {"ok": True, "showChrome": show, "frameless": frameless}

    def _apply_chrome(self, show: bool) -> None:
        """Show or hide the Edge title bar without closing or hiding the displays."""
        import ctypes

        user32 = ctypes.windll.user32
        wanted = _title_du_map()
        pairs: list[tuple[int, str]] = []
        seen: set[int] = set()

        def add(hwnd: int, du: str) -> None:
            hwnd = int(hwnd)
            if hwnd in seen or not user32.IsWindow(hwnd) or du not in DU_TITLES:
                return
            seen.add(hwnd)
            pairs.append((hwnd, du))
            entry = self.windows.get(du)
            if isinstance(entry, dict):
                entry["hwnd"] = hwnd

        @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
        def _enum(hwnd, _lparam):
            if not user32.IsWindowVisible(hwnd):
                return True
            buf = ctypes.create_unicode_buffer(512)
            user32.GetWindowTextW(hwnd, buf, 512)
            title = buf.value or ""
            if "Cursor" in title:
                return True
            du = wanted.get(title)
            if du:
                add(int(hwnd), du)
            return True

        user32.EnumWindows(_enum, 0)
        for du, entry in list(self.windows.items()):
            if isinstance(entry, dict) and entry.get("hwnd"):
                add(int(entry["hwnd"]), du)

        _sync_edge_chrome(show, _CHROME_MEMORY)
        threading.Timer(0.45, lambda: _sync_edge_chrome(show, _CHROME_MEMORY)).start()

    def sync_displays(self, ids, live_mode=None):
        wanted = [str(x).lower() for x in (ids or []) if str(x).lower() in DU_TITLES]
        opened = self.open_displays(wanted, live_mode)
        for du in list(self.windows.keys()):
            if du in wanted:
                continue
            self._close_one(du)
        return opened

    def _du_url(self, du: str, mode: str, scale: float, origin: str) -> str:
        bust = _cache_bust()
        if du in DU_PATH_OVERRIDES:
            path = DU_PATH_OVERRIDES[du]
            if path.startswith("http://") or path.startswith("https://"):
                return path
            return (
                f"{origin}{path}"
                f"?du={du}&src={mode}&scale={scale:.3f}&server={origin}&{bust}"
            )
        return (
            f"{origin}/pfd/pfd.html"
            f"?du={du}&src={mode}&scale={scale:.3f}&server={origin}&{bust}"
        )

    def _open_edge_du(self, du: str, url: str, x: int, y: int, w: int, h: int) -> bool:
        edge = _find_edge()
        if not edge:
            print("Edge nicht gefunden — fallback WebView2")
            return False
        profile = EDGE_PROFILES / du
        profile.mkdir(parents=True, exist_ok=True)
        # Kill previous Edge for this DU profile if still around
        self._close_one(du)
        args = [
            edge,
            f"--user-data-dir={profile}",
            f"--app={url}",
            f"--window-size={max(200, int(w))},{max(200, int(h))}",
            f"--window-position={int(x)},{int(y)}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-extensions",
            "--disable-features=TranslateUI,CalculateNativeWinOcclusion,Windows10CustomTitlebar",
            "--enable-gpu-rasterization",
            "--ignore-gpu-blocklist",
        ]
        try:
            proc = subprocess.Popen(
                args,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
            )
            self.windows[du] = {"kind": "edge", "proc": proc, "url": url}
            print(f"[edge] {du} pid={proc.pid} {w}x{h}@{x},{y}")
            threading.Thread(
                target=_settle_edge_window,
                args=(
                    proc.pid,
                    _du_window_titles(du),
                    x,
                    y,
                    w,
                    h,
                    not bool(self.cfg.get("showChrome", True)),
                ),
                daemon=True,
            ).start()
            return True
        except Exception as exc:
            print("edge open failed:", exc)
            return False

    def _open_webview_du(self, du: str, url: str, x: int, y: int, w: int, h: int, frameless: bool):
        import webview

        self._close_one(du)
        win = webview.create_window(
            DU_TITLES[du],
            url,
            x=x,
            y=y,
            width=w,
            height=h,
            frameless=frameless,
            easy_drag=False,
            resizable=True,
            on_top=False,
            background_color="#000000",
        )
        self.windows[du] = win

        def _bind(d=du, window=win):
            def on_moved():
                try:
                    self._persist_geo(d, window)
                except Exception:
                    pass

            try:
                window.events.moved += on_moved
                window.events.resized += on_moved
            except Exception:
                pass

        _bind()

    def open_displays(self, ids, live_mode=None):
        if live_mode:
            self.cfg["liveMode"] = live_mode
        origin = self._origin()
        mode = self.cfg.get("liveMode") or "live_fenix"
        show_chrome = bool(self.cfg.get("showChrome", True))
        # Edge --app paints its own title bar inside the page. Our window can actually drop it.
        use_edge = False
        opened = []
        for du in ids or []:
            du = str(du).lower()
            if du not in DU_TITLES:
                continue
            geo = dict(self.cfg.get("displays", {}).get(du) or {})
            x = int(geo.get("x", 60))
            y = int(geo.get("y", 60))
            w = int(geo.get("width", 720))
            h = int(geo.get("height", 720))
            # Only pull a window onto the primary when it is outside the whole
            # desktop. A left monitor has negative x and must keep its place.
            try:
                import ctypes
                u32 = ctypes.windll.user32
                vx = int(u32.GetSystemMetrics(76))
                vy = int(u32.GetSystemMetrics(77))
                vw = int(u32.GetSystemMetrics(78))
                vh = int(u32.GetSystemMetrics(79))
                pw = int(u32.GetSystemMetrics(0))
                ph = int(u32.GetSystemMetrics(1))
            except Exception:
                vx, vy, vw, vh, pw, ph = 0, 0, 1920, 1080, 1920, 1080
            if vw < 100 or vh < 100:
                vx, vy, vw, vh = 0, 0, pw, ph
            if x < vx or y < vy or x > vx + vw - 80 or y > vy + vh - 80:
                x = 40 + (len(opened) % 2) * min(960, max(480, pw // 2))
                y = 40
                w = min(max(w, 480), max(200, pw - 80))
                h = min(max(h, 360), max(200, ph - 80))
            scale = float(geo.get("scale", 1.0) or 1.0)
            already = _find_titled_hwnd(_du_window_titles(du))
            entry = self.windows.get(du)
            proc_alive = False
            if isinstance(entry, dict) and entry.get("kind") == "edge":
                proc = entry.get("proc")
                proc_alive = proc is not None and proc.poll() is None
            elif entry is not None:
                proc_alive = True
            if already or proc_alive:
                if already and isinstance(self.windows.get(du), dict):
                    self.windows[du]["hwnd"] = already
                opened.append(du)
                continue
            frameless = not show_chrome
            geo["frameless"] = frameless
            self.cfg.setdefault("displays", {})[du] = {
                **geo, "x": x, "y": y, "width": w, "height": h, "scale": scale
            }
            live_url = self._du_url(du, mode, scale, origin)
            up = _server_up(origin, timeout=0.2)
            wait = (LAUNCHER_DIR / "connecting.html").resolve().as_uri()
            url = live_url if up else wait + "?next=" + urllib.parse.quote(live_url, safe="")
            if use_edge and not up:
                self._edge_wait[du] = live_url
            elif use_edge:
                self._edge_wait.pop(du, None)
            ok = False
            if use_edge:
                ok = self._open_edge_du(du, url, x, y, w, h)
            if not ok:
                self._open_webview_du(du, url, x, y, w, h, frameless)
            win = self.windows.get(du)
            if win is not None and not up:
                try:
                    win._await_server = True
                    win._live_url = live_url
                except Exception:
                    pass
            opened.append(du)
        _save_layout(self.cfg)
        return opened

    def _persist_geo(self, du, window):
        try:
            x, y = window.x, window.y
            w, h = window.width, window.height
        except Exception:
            return
        if w is None or h is None or w < 80 or h < 80:
            return
        disp = self.cfg.setdefault("displays", {}).setdefault(du, {})
        disp["x"] = int(x) if x is not None else disp.get("x", 60)
        disp["y"] = int(y) if y is not None else disp.get("y", 60)
        disp["width"] = int(w)
        disp["height"] = int(h)
        _save_layout(self.cfg)

    def _close_one(self, du: str):
        entry = self.windows.pop(du, None)
        titles = _du_window_titles(du)
        hwnd = None
        if isinstance(entry, dict):
            hwnd = entry.get("hwnd")
            proc = entry.get("proc")
            if proc is not None:
                try:
                    proc.terminate()
                except Exception:
                    pass
        if not hwnd:
            hwnd = _find_titled_hwnd(titles)
        if hwnd:
            import ctypes
            ctypes.windll.user32.PostMessageW(int(hwnd), 0x0010, 0, 0)
        if not isinstance(entry, dict) and entry is not None:
            try:
                self._persist_geo(du, entry)
            except Exception:
                pass
            try:
                entry.hide()
            except Exception:
                pass
            try:
                entry.destroy()
            except Exception:
                pass

    def close_displays(self):
        if getattr(self, "_skip_display_close", False):
            return True
        self._snapshot_edge_geos()
        _save_layout(self.cfg)
        for du in list(self.windows.keys()):
            self._close_one(du)
        _close_display_windows()
        return True

    def resize_main(self, width, height):
        win = getattr(self, "_main", None)
        if win is None:
            return False
        try:
            win.resize(int(width), int(height))
            return True
        except Exception:
            return False

    def get_app_info(self):
        try:
            from updater import load_cfg
            version = str(load_cfg().get("currentVersion") or "0.1.0")
        except Exception:
            version = "0.1.0"
        return {"name": "Fenix Display", "version": version}

    def _public_update(self, info: dict) -> dict:
        out = dict(info or {})
        out.pop("assetUrl", None)
        out.pop("assetName", None)
        out.pop("htmlUrl", None)
        return out

    def get_changelog(self):
        try:
            from updater import changelog_view
            return changelog_view()
        except Exception:
            return {"ok": False, "entries": [], "error": "Änderungsprotokoll nicht lesbar."}

    def check_updates(self):
        try:
            from updater import check_latest
            return self._public_update(check_latest())
        except Exception:
            return {"ok": False, "error": "Update-Server nicht erreichbar."}

    def _relaunch_main(self):
        """Close only this main window and open a new one on the installed files."""
        self._skip_display_close = True
        launcher = str(PROJECT / "tools" / "display_launcher.py")
        py = sys.executable
        # The pause lets this process release the window before the new one opens.
        command = f'ping -n 3 127.0.0.1 >nul & start "" "{py}" "{launcher}"'
        flags = 0x08000000 | 0x00000008 | 0x01000000
        try:
            subprocess.Popen(
                ["cmd", "/c", command],
                cwd=str(PROJECT),
                creationflags=flags,
                close_fds=True,
            )
        except Exception:
            pass
        win = getattr(self, "_main", None)
        if win is not None:
            try:
                win.destroy()
            except Exception:
                pass

    def apply_update(self):
        try:
            from updater import check_latest, apply_update
            info = check_latest()
            if not info.get("ok"):
                return self._public_update(info)
            if not info.get("newer"):
                return {"ok": True, "message": "up to date", "version": info.get("current")}
            if not info.get("assetUrl"):
                return {"ok": False, "error": "Installation fehlgeschlagen."}
            result = apply_update(info["assetUrl"], version=info.get("latest"))
            if result.get("ok") and result.get("installed"):
                self._relaunch_main()
                result["restarting"] = True
            return self._public_update(result)
        except Exception:
            return {"ok": False, "error": "Installation fehlgeschlagen."}


def main():
    if "--chrome-keeper" in sys.argv:
        _chrome_keeper_loop()
        return
    try:
        import webview
    except ImportError:
        print("pywebview fehlt — installiere mit: pip install pywebview")
        print("Fallback: pip install -r tools/launcher/requirements.txt")
        sys.exit(1)

    ap = argparse.ArgumentParser(description="MyOwnA320 Display Launcher")
    ap.add_argument(
        "--server",
        default=None,
        help="Client-Modus: Host-URL z.B. http://192.168.1.50:8765",
    )
    ap.add_argument(
        "--webview",
        action="store_true",
        help="DUs in eingebettetem WebView2 (langsamer) statt Edge --app",
    )
    args, _unknown = ap.parse_known_args()

    client_mode = bool(args.server)
    api = LauncherApi(
        client_mode=client_mode,
        server_override=args.server,
        force_webview=bool(args.webview),
    )
    cfg = api.cfg
    origin = api._origin()

    if client_mode:
        print(f"CLIENT-Modus → {origin}")
        if not _server_up(origin):
            print(f"WARNUNG: Host {origin} nicht erreichbar. Firewall / IP prüfen.")
    else:
        if not _server_up(origin):
            print("WARNUNG: :8765 nicht erreichbar. Starte zuerst tools/server/preview_server.py")
            print("Launcher öffnet trotzdem — Displays laden, sobald der Server läuft.")

    try:
        from updater import warm_auth
        warm_auth()
    except Exception:
        pass

    engine = str(cfg.get("duEngine") or "edge")
    print(f"DU engine: {engine}" + (" (Edge --app, GPU)" if engine != "webview" else " (WebView2)"))
    if engine != "webview" and not _find_edge():
        print("WARNUNG: msedge.exe nicht gefunden — DUs fallen auf WebView2 zurück")

    title = "Fenix Display" + (" [CLIENT]" if client_mode else "")
    api._main = None
    main_win = webview.create_window(
        title,
        UI_PATH.as_uri(),
        js_api=api,
        width=560,
        height=600,
        x=20,
        y=20,
        frameless=False,
        resizable=True,
        on_top=True,
        background_color="#0c1018",
    )
    api._main = main_win

    def _autostart():
        if not cfg.get("autoStart"):
            return
        ids = cfg.get("selected") or list(DU_TITLES.keys())
        try:
            api.open_displays(ids, cfg.get("liveMode"))
        except Exception as exc:
            print("autostart failed:", exc)

    def _on_closed():
        api._closing = True
        try:
            api.close_displays()
        except Exception:
            pass

    try:
        main_win.events.loaded += lambda: threading.Timer(0.3, _autostart).start()
    except Exception:
        threading.Timer(1.0, _autostart).start()
    try:
        main_win.events.closed += _on_closed
    except Exception:
        pass

    os.environ.setdefault(
        "WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS",
        "--enable-gpu-rasterization --ignore-gpu-blocklist --disable-features=CalculateNativeWinOcclusion",
    )
    try:
        try:
            webview.start(debug=False, gui="edgechromium")
        except TypeError:
            webview.start(debug=False)
        except Exception:
            webview.start(debug=False)
    finally:
        api._closing = True
        try:
            api.close_displays()
        except Exception:
            pass


if __name__ == "__main__":
    main()

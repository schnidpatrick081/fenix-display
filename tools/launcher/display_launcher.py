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

def _installed_package() -> Path | None:
    """Files from the last update. The program file itself stays where it is."""
    base = os.environ.get("LOCALAPPDATA") or str(Path.home())
    root = Path(base) / "MyOwnA320" / "package"
    if (root / "tools" / "server" / "preview_server.py").is_file():
        return root
    return None


def _bundle_root() -> Path:
    if getattr(sys, "frozen", False):
        installed = _installed_package()
        if installed is not None:
            return installed
        return Path(getattr(sys, "_MEIPASS"))
    return Path(__file__).resolve().parents[2]


def _hidden_subprocess():
    """No console window for helper programs."""
    info = subprocess.STARTUPINFO()
    info.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    info.wShowWindow = 0
    return {"startupinfo": info, "creationflags": 0x08000000}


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
_ICON_HANDLES: list[int] = []


def _logo_ico() -> Path | None:
    """Scheibe logo. The installer stores it beside the program."""
    candidates = []
    local = os.environ.get("LOCALAPPDATA")
    if local:
        candidates.append(Path(local) / "MyOwnA320" / "scheibe.ico")
    if getattr(sys, "frozen", False):
        candidates.append(Path(sys.executable).resolve().parent / "scheibe.ico")
    candidates.append(Path(__file__).resolve().parents[1] / "installer" / "scheibe.ico")
    for path in candidates:
        if path.is_file():
            return path
    return None


def _set_window_icon(hwnd: int) -> None:
    """Put the Scheibe logo on a window. Pywebview otherwise keeps the Python mark."""
    ico = _logo_ico()
    hwnd = int(hwnd or 0)
    if not ico or not hwnd or os.name != "nt":
        return
    import ctypes

    user32 = ctypes.windll.user32
    user32.LoadImageW.argtypes = [
        ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_uint,
        ctypes.c_int, ctypes.c_int, ctypes.c_uint,
    ]
    user32.LoadImageW.restype = ctypes.c_void_p
    user32.SendMessageW.argtypes = [
        ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.c_void_p,
    ]
    user32.SendMessageW.restype = ctypes.c_ssize_t
    image_icon = 1
    load_file = 0x10
    big = user32.LoadImageW(None, str(ico), image_icon, 32, 32, load_file)
    small = user32.LoadImageW(None, str(ico), image_icon, 16, 16, load_file)
    if big:
        user32.SendMessageW(hwnd, 0x0080, 1, big)
        _ICON_HANDLES.append(int(big))
    if small:
        user32.SendMessageW(hwnd, 0x0080, 0, small)
        _ICON_HANDLES.append(int(small))


def _known_folder(guid: str) -> Path | None:
    if os.name != "nt":
        return None
    import ctypes

    class GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", ctypes.c_uint32),
            ("Data2", ctypes.c_uint16),
            ("Data3", ctypes.c_uint16),
            ("Data4", ctypes.c_ubyte * 8),
        ]

    shell32 = ctypes.windll.shell32
    ole32 = ctypes.windll.ole32
    g = GUID()
    ole32.CLSIDFromString.argtypes = [ctypes.c_wchar_p, ctypes.POINTER(GUID)]
    if ole32.CLSIDFromString(guid, ctypes.byref(g)) != 0:
        return None
    shell32.SHGetKnownFolderPath.argtypes = [
        ctypes.POINTER(GUID), ctypes.c_uint32, ctypes.c_void_p, ctypes.POINTER(ctypes.c_wchar_p),
    ]
    shell32.SHGetKnownFolderPath.restype = ctypes.c_long
    ptr = ctypes.c_wchar_p()
    if shell32.SHGetKnownFolderPath(ctypes.byref(g), 0, None, ctypes.byref(ptr)) != 0 or not ptr.value:
        return None
    path = Path(ptr.value)
    ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
    ole32.CoTaskMemFree(ptr)
    return path


def _rename_shortcuts() -> None:
    """The desktop and Start menu entry is A320 Display."""
    folders = [
        _known_folder("{B4BFCC3A-DB2C-424C-B029-7FE99A87C641}"),
        _known_folder("{A77F5D77-2E2B-44C3-A6A2-ABA601054A51}"),
    ]
    for folder in folders:
        if folder is None:
            continue
        old = folder / "Fenix Display.lnk"
        new = folder / "A320 Display.lnk"
        try:
            if old.is_file() and not new.exists():
                old.rename(new)
            elif old.is_file() and new.exists():
                old.unlink()
        except OSError:
            pass


def _release_frozen_temp() -> None:
    """Close WebView2 children that keep the PyInstaller temp folder open.

    The update starts the program again. If those children still hold the
    folder, Windows shows "Failed to remove temporary directory".
    """
    if os.name != "nt" or not getattr(sys, "frozen", False):
        return
    mei = str(getattr(sys, "_MEIPASS", "") or "")
    if not mei:
        return
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.windll.kernel32
    TH32CS_SNAPPROCESS = 0x00000002

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", ctypes.c_wchar * 260),
        ]

    snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not snap:
        return
    pe = PROCESSENTRY32W()
    pe.dwSize = ctypes.sizeof(PROCESSENTRY32W)
    rows = []
    try:
        if kernel32.Process32FirstW(snap, ctypes.byref(pe)):
            while True:
                rows.append((int(pe.th32ProcessID), int(pe.th32ParentProcessID), pe.szExeFile))
                if not kernel32.Process32NextW(snap, ctypes.byref(pe)):
                    break
    finally:
        kernel32.CloseHandle(snap)
    mine = {os.getpid()}
    changed = True
    while changed:
        changed = False
        for pid, parent, _name in rows:
            if parent in mine and pid not in mine:
                mine.add(pid)
                changed = True
    for pid, _parent, name in rows:
        if pid not in mine or pid == os.getpid():
            continue
        low = name.lower()
        if low not in ("msedgewebview2.exe", "webview2.exe"):
            continue
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=4,
            **_hidden_subprocess(),
        )
    time.sleep(0.3)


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


def _local_sim_connected() -> bool:
    """True when this PC already serves live simulator data."""
    try:
        req = urllib.request.Request(
            DEFAULT_ORIGIN + "/api/live/status",
            headers={"User-Agent": "A320Display"},
        )
        with urllib.request.urlopen(req, timeout=0.4) as resp:
            data = json.loads(resp.read().decode("utf-8", "ignore"))
    except Exception:
        return False
    return bool(data.get("connected"))


def _discover_sim_origin() -> str:
    """Find the PC that is actually connected to the simulator.

    Another PC used to keep 127.0.0.1, so its displays stayed dark.
    """
    ips = _lan_ipv4()
    if not ips:
        return ""
    parts = ips[0].split(".")
    if len(parts) != 4:
        return ""
    prefix = ".".join(parts[:3])
    own = {ip.lower() for ip in ips}
    found: list[str] = []
    lock = threading.Lock()

    def probe(host: str) -> None:
        if host.lower() in own:
            return
        url = f"http://{host}:8765/api/live/status"
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "A320Display"})
            with urllib.request.urlopen(req, timeout=0.4) as resp:
                data = json.loads(resp.read().decode("utf-8", "ignore"))
        except Exception:
            return
        if data.get("connected"):
            with lock:
                found.append(f"http://{host}:8765")

    threads = []
    for n in range(1, 255):
        host = f"{prefix}.{n}"
        if host.lower() in own:
            continue
        thread = threading.Thread(target=probe, args=(host,), daemon=True)
        thread.start()
        threads.append(thread)
    for thread in threads:
        thread.join(0.7)
    return found[0] if found else ""


def _firewall_allows_8765() -> bool:
    """True when an enabled inbound rule already allows TCP 8765."""
    try:
        out = subprocess.check_output(
            ["netsh", "advfirewall", "firewall", "show", "rule", "name=all"],
            text=True,
            errors="replace",
            timeout=25,
            **_hidden_subprocess(),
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
        "localport=8765 profile=any\r\n",
        encoding="ascii",
    )
    try:
        subprocess.run(
            [
                "powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command",
                "Start-Process -FilePath '%s' -Verb RunAs -Wait" % str(cmd),
            ],
            timeout=120,
            check=False,
            **_hidden_subprocess(),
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
        "tools/dcdu/dcdu.html",
        "tools/dcdu_fo/dcdu.html",
        "tools/efb_fo/index.html",
        "tools/du_mip.css",
        "tools/du_mip.js",
        "tools/vraas/vraas.html",
        "tools/vraas/vraas_engine.py",
        "tools/launcher/ui.html",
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
    "efbf": "Fenix Display — EFB FO",
    "dcdu": "Fenix Display — DCDU",
    "dcduf": "Fenix Display — DCDU FO",
    "vraas": "Fenix Display — VRAAS",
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
    "efbf": "/efb/?fo=1",
    "dcdu": "/dcdu/dcdu.html",
    "dcduf": "/dcdu_fo/dcdu.html",
    "vraas": "/vraas/vraas.html",
}

MAIN_TITLE_PREFIXES = ("Fenix Display", "Fenix Display [")
POPOUT_PRESETS_PATH = Path(os.environ.get("LOCALAPPDATA", str(PROJECT))) / "MyOwnA320" / "popout_presets.json"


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
        "selected": [],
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


def _package_stamp() -> str:
    path = PROJECT / "tools" / "launcher" / "build_stamp.txt"
    try:
        return path.read_text(encoding="utf-8").strip()
    except Exception:
        return ""


def _running_build(origin: str) -> str:
    try:
        with urllib.request.urlopen(_normalize_origin(origin) + "/api/live/status", timeout=0.8) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
        return str(data.get("build") or "")
    except Exception:
        return ""


def _port_owner(port: int) -> int | None:
    try:
        out = subprocess.check_output(
            ["netstat", "-ano", "-p", "tcp"],
            text=True,
            errors="replace",
            timeout=5,
            **_hidden_subprocess(),
        )
    except Exception:
        return None
    needle = ":" + str(port)
    for line in out.splitlines():
        parts = line.split()
        if len(parts) < 5 or parts[0].upper() != "TCP":
            continue
        if parts[3].upper() != "LISTENING" or not parts[1].endswith(needle):
            continue
        try:
            return int(parts[-1])
        except ValueError:
            return None
    return None


def _stop_other_listener(port: int) -> None:
    """An older program can keep port 8765. The new install must take that port."""
    owner = _port_owner(port)
    me = os.getpid()
    if owner and owner != me:
        try:
            subprocess.run(
                ["taskkill", "/PID", str(owner), "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=8,
                check=False,
                **_hidden_subprocess(),
            )
        except Exception:
            pass
    _stop_preview_processes()


def _load_package_server(script: Path):
    """The exe also contains an older copy. The installed file is the one that runs."""
    import importlib.util
    sys.modules.pop("preview_server", None)
    spec = importlib.util.spec_from_file_location("preview_server", script)
    if spec is None or spec.loader is None:
        raise ImportError(str(script))
    mod = importlib.util.module_from_spec(spec)
    sys.modules["preview_server"] = mod
    spec.loader.exec_module(mod)
    return mod


def _stop_preview_processes() -> None:
    """Stop only preview_server.py. The launcher and the panels stay up."""
    script = (
        "Get-CimInstance Win32_Process -Filter \"Name = 'python.exe'\" | "
        "Where-Object { $_.CommandLine -and $_.CommandLine.Contains('preview_server.py') } | "
        "ForEach-Object { Stop-Process -Id $_.ProcessId -Force }"
    )
    try:
        subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", script],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=8,
            check=False,
            **_hidden_subprocess(),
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
_CAPTION_OFF: set[int] = set()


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
    """Eat the non-client strip only while that display's caption is off.

    Returning 0 from WM_NCCALCSIZE removes the white leftover title band.
    Hit-testing stays with Windows so the mouse does not flicker.
    """
    if msg == WM_NCCALCSIZE and int(hwnd) in _CAPTION_OFF:
        return 0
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
        _CAPTION_OFF.add(hwnd)
    else:
        _CAPTION_OFF.discard(hwnd)
    if hwnd not in _HOOKED_CAPTION and lib.SetWindowSubclass(hwnd, _edge_caption_proc, _SUBCLASS_ID, 0):
        _HOOKED_CAPTION.add(hwnd)


# Mild MIP LCD radius in pixels (not deep into the glass).
_MIP_CORNER_PX = 28
# Form.TransparencyKey — rare magenta-ish; WebView2 content pixels are NOT keyed,
# only the Form background that shows through transparent CSS corners.
_MIP_TRANSPARENCY_RGB = (255, 0, 254)  # #FF00FE
_MIP_KEY_STATE: dict[int, bool] = {}
_MAIN_HWNDS: set[int] = set()


def _is_main_window(win) -> bool:
    title = str(getattr(win, "title", "") or "")
    if title == "Fenix Display" or title.startswith("Fenix Display ["):
        return True
    try:
        nt = str(getattr(getattr(win, "native", None), "Text", "") or "")
        if nt == "Fenix Display" or nt.startswith("Fenix Display ["):
            return True
    except Exception:
        pass
    return False


def _register_main_hwnd(hwnd: int | None) -> None:
    if hwnd:
        _MAIN_HWNDS.add(int(hwnd))


def _is_main_hwnd(hwnd: int) -> bool:
    hwnd = int(hwnd)
    if hwnd in _MAIN_HWNDS:
        return True
    import ctypes

    user32 = ctypes.windll.user32
    buf = ctypes.create_unicode_buffer(512)
    user32.GetWindowTextW(hwnd, buf, 512)
    title = buf.value or ""
    if title == "Fenix Display" or title.startswith("Fenix Display ["):
        _MAIN_HWNDS.add(hwnd)
        return True
    return False


def _set_form_mip_key(native, enable: bool) -> None:
    """Punch real rounded corners via WinForms TransparencyKey + transparent WebView2."""
    try:
        from System.Drawing import Color
    except Exception:
        return
    try:
        hwnd = int(native.Handle.ToInt32())
        if _is_main_hwnd(hwnd):
            # Never round / key the launcher Main.
            native.TransparencyKey = Color.Empty
            return
        if enable:
            key = Color.FromArgb(
                255,
                int(_MIP_TRANSPARENCY_RGB[0]),
                int(_MIP_TRANSPARENCY_RGB[1]),
                int(_MIP_TRANSPARENCY_RGB[2]),
            )
            native.BackColor = key
            native.TransparencyKey = key
        else:
            native.TransparencyKey = Color.Empty
            native.BackColor = Color.Black
        _MIP_KEY_STATE[hwnd] = bool(enable)
    except Exception:
        pass


def _ui_invoke(native, fn) -> None:
    """Run on the WinForms UI thread only. Never touch a Form off that thread."""
    try:
        from System import Action

        native.BeginInvoke(Action(fn))
        return
    except Exception:
        pass
    try:
        from System.Windows.Forms import MethodInvoker

        native.BeginInvoke(MethodInvoker(fn))
    except Exception:
        pass


def _toggle_caption_bit(hwnd: int, show: bool) -> bool:
    """Show or hide the caption on an existing overlapped window.

    FormBorderStyle / UpdateStyles flip WS_POPUP and recreate the frame.
    WebView2 is parented to that frame, so the whole process dies.
    This only adds or removes WS_CAPTION and leaves the HWND alone.
    Popup windows are left untouched.
    """
    import ctypes

    user32 = ctypes.windll.user32
    hwnd = int(hwnd)
    if not hwnd or not user32.IsWindow(hwnd) or _is_main_hwnd(hwnd):
        return False
    GWL_STYLE = -16
    WS_CAPTION = 0x00C00000
    WS_SYSMENU = 0x00080000
    WS_THICKFRAME = 0x00040000
    WS_MINIMIZEBOX = 0x00020000
    WS_MAXIMIZEBOX = 0x00010000
    WS_POPUP = 0x80000000
    CAPTION = WS_CAPTION | WS_SYSMENU | WS_MINIMIZEBOX | WS_MAXIMIZEBOX
    SWP_NOSIZE = 0x0001
    SWP_NOMOVE = 0x0002
    SWP_NOZORDER = 0x0004
    SWP_NOACTIVATE = 0x0010
    SWP_FRAMECHANGED = 0x0020
    user32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
    user32.GetWindowLongPtrW.argtypes = [ctypes.c_void_p, ctypes.c_int]
    user32.SetWindowLongPtrW.restype = ctypes.c_ssize_t
    user32.SetWindowLongPtrW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_ssize_t]
    cur = int(user32.GetWindowLongPtrW(hwnd, GWL_STYLE)) & 0xFFFFFFFF
    if cur & WS_POPUP:
        return False
    # The thick frame is the white band that stays after the caption bit is gone.
    style = (cur | CAPTION | WS_THICKFRAME) if show else (cur & ~(CAPTION | WS_THICKFRAME))
    try:
        dwmapi = ctypes.windll.dwmapi
        # Default caption is white. Hidden state paints any leftover edge black.
        color = ctypes.c_uint(0xFFFFFFFF if show else 0x000000)
        dwmapi.DwmSetWindowAttribute(hwnd, 34, ctypes.byref(color), ctypes.sizeof(color))
        dwmapi.DwmSetWindowAttribute(hwnd, 35, ctypes.byref(color), ctypes.sizeof(color))
    except Exception:
        pass
    if style != cur:
        user32.SetWindowLongPtrW(hwnd, GWL_STYLE, style)
    user32.SetWindowPos(
        hwnd,
        0,
        0,
        0,
        0,
        0,
        SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED,
    )
    return True


def _apply_display_captions(show: bool) -> None:
    """Hide or show display captions from a background thread.

    The Main window is never included. No WinForms call, no new HWND.
    """
    import ctypes

    user32 = ctypes.windll.user32
    found: list[int] = []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    def _enum(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        hwnd_i = int(hwnd)
        if _is_main_hwnd(hwnd_i):
            return True
        buf = ctypes.create_unicode_buffer(512)
        user32.GetWindowTextW(hwnd, buf, 512)
        if _is_display_title(buf.value or ""):
            found.append(hwnd_i)
        return True

    try:
        user32.EnumWindows(_enum, 0)
        for hwnd in found:
            _toggle_caption_bit(hwnd, show)
            _set_window_icon(hwnd)
    except Exception as exc:
        print("Titelleiste:", exc, flush=True)


def _sync_webview_mip_keys(enable: bool) -> None:
    """Apply / clear TransparencyKey on DU windows only — never the Main."""
    try:
        import webview
    except Exception:
        return
    for win in list(getattr(webview, "windows", []) or []):
        if _is_main_window(win):
            native = getattr(win, "native", None)
            if native is not None:
                try:
                    from System.Drawing import Color

                    native.TransparencyKey = Color.Empty
                except Exception:
                    pass
            continue
        native = getattr(win, "native", None)
        if native is None:
            continue
        _set_form_mip_key(native, enable)


def _bind_mip_transparency(window, enable: bool) -> None:
    """Set TransparencyKey and force-show on the WinForms UI thread (DUs only)."""
    if _is_main_window(window):
        return

    def apply(_enable=enable, win=window):
        native = getattr(win, "native", None)
        if native is None:
            return

        def _ui():
            _set_form_mip_key(native, _enable)

        _ui_invoke(native, _ui)

    try:
        window.events.shown += lambda: apply()
    except Exception:
        pass
    try:
        window.events.loaded += lambda: apply()
    except Exception:
        pass
    threading.Timer(0.3, apply).start()
    threading.Timer(1.0, apply).start()


def _set_edge_chrome(hwnd: int, show: bool, title: str) -> None:
    """Edge caption only. Never touch the Main or WinForms DUs (those use FormBorderStyle)."""
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    if not user32.IsWindow(hwnd) or _is_main_hwnd(hwnd):
        return
    cls = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, cls, 256)
    # WinForms / pywebview DUs: chrome is toggled via FormBorderStyle — leave HWND alone.
    if "WindowsForms" in (cls.value or ""):
        if show and title:
            user32.SetWindowTextW(hwnd, title)
        return
    if "Chrome_WidgetWin" not in (cls.value or ""):
        return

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
    try:
        _edge_caption_hook(hwnd, not show)
    except Exception:
        pass
    cur = int(user32.GetWindowLongPtrW(hwnd, GWL_STYLE)) & 0xFFFFFFFF
    nlen = int(user32.GetWindowTextLengthW(hwnd))
    shown = WS_OVERLAPPEDWINDOW | WS_VISIBLE | WS_CLIPSIBLINGS | WS_CLIPCHILDREN
    style_ok = False
    if show:
        style_ok = cur == shown and nlen > 0
    else:
        hidden_bits = CAPTION_BITS & ~WS_SYSMENU
        style_ok = (cur & hidden_bits) == 0 and (cur & WS_POPUP) and (cur & WS_SYSMENU) and nlen == 0
    rect = wintypes.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(rect))
    outer_w = int(max(80, rect.right - rect.left))
    outer_h = int(max(80, rect.bottom - rect.top))
    if not style_ok:
        if show:
            style = shown
            text = title
            ex_clear = 0
        else:
            # Keep the title text so layout snapshot / DCDU tracking still works.
            # Keep the system menu so Alt+F4 still closes a borderless EFB.
            style = (cur & ~CAPTION_BITS) | WS_POPUP | WS_SYSMENU | WS_VISIBLE | WS_CLIPSIBLINGS | WS_CLIPCHILDREN
            text = title or ""
            ex_clear = WS_EX_DLGMODALFRAME | WS_EX_WINDOWEDGE | WS_EX_CLIENTEDGE | WS_EX_STATICEDGE
        user32.SetWindowLongPtrW(hwnd, GWL_STYLE, style)
        if ex_clear:
            ex = int(user32.GetWindowLongPtrW(hwnd, GWL_EXSTYLE)) & 0xFFFFFFFF
            user32.SetWindowLongPtrW(hwnd, GWL_EXSTYLE, ex & ~ex_clear)
        if text:
            user32.SetWindowTextW(hwnd, text)
        try:
            dwmapi = ctypes.windll.dwmapi
            policy = ctypes.c_int(0 if show else 1)
            dwmapi.DwmSetWindowAttribute(hwnd, 2, ctypes.byref(policy), ctypes.sizeof(policy))
            corner = ctypes.c_int(0 if show else 2)
            dwmapi.DwmSetWindowAttribute(hwnd, 33, ctypes.byref(corner), ctypes.sizeof(corner))
            if not show:
                black = ctypes.c_uint(0x000000)
                dwmapi.DwmSetWindowAttribute(hwnd, 34, ctypes.byref(black), ctypes.sizeof(black))
        except Exception:
            pass
        # Preserve outer size exactly — do not shrink when the caption goes away.
        user32.SetWindowPos(
            hwnd, 0,
            int(rect.left), int(rect.top),
            outer_w, outer_h,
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
        "efbf": ("MyOwnA320 — EFB FO",),
        "dcdu": ("MyOwnA320 — DCDU", "DCDU"),
        "dcduf": ("MyOwnA320 — DCDU FO", "DCDU FO"),
        "vraas": ("MyOwnA320 — VRAAS", "VRAAS"),
    }.get(du, ())
    titles = (base,) + tuple(t for t in legacy if t != base)
    if du == "efbc":
        return titles + ("FenixSim EFB",)
    if du == "efbf":
        return titles + ("Fenix Display — EFB FO",)
    return titles


def _is_display_title(title: str) -> bool:
    if not title or "Cursor" in title:
        return False
    # Exact Main title is NOT a display.
    if title == "Fenix Display" or title.startswith("Fenix Display ["):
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
    """Re-apply chrome on Edge DUs only. Main and WinForms use other paths."""
    import ctypes

    user32 = ctypes.windll.user32
    found: dict[int, str] = {}

    @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    def _enum(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        hwnd_i = int(hwnd)
        if _is_main_hwnd(hwnd_i):
            remembered.pop(hwnd_i, None)
            return True
        buf = ctypes.create_unicode_buffer(512)
        user32.GetWindowTextW(hwnd, buf, 512)
        label = _display_title(buf.value or "")
        if label:
            found[hwnd_i] = label
            remembered[hwnd_i] = label
        elif hwnd_i in remembered:
            found[hwnd_i] = remembered[hwnd_i]
        return True

    user32.EnumWindows(_enum, 0)
    for hwnd in list(remembered):
        if not user32.IsWindow(hwnd) or _is_main_hwnd(hwnd):
            remembered.pop(hwnd, None)
    for hwnd, label in found.items():
        _set_edge_chrome(hwnd, show, label)
    _sync_webview_mip_keys(enable=not show)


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
                _set_window_icon(hwnd)
            return
        time.sleep(0.03)
    for hwnd, title in list(tracked.items()):
        if user32.IsWindow(hwnd) and _title_ok(title):
            _place(hwnd)
            _set_window_icon(hwnd)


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
                "powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command",
                "Get-CimInstance Win32_Process -Filter \"Name='msedge.exe'\" | "
                "Where-Object { $_.CommandLine -like '*edge_profiles*' } | "
                "Select-Object -ExpandProperty ProcessId",
            ],
            text=True,
            timeout=8,
            stderr=subprocess.DEVNULL,
            **_hidden_subprocess(),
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
            **_hidden_subprocess(),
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
        # Another PC finds the simulator on the network. A typed address is kept.
        self._remote_sim = False
        if not self.client_mode and not _local_sim_connected():
            found = _discover_sim_origin()
            if found:
                self.cfg["serverUrl"] = found
                self.cfg["seat"] = seat if seat in ("captain", "fo") else "fo"
                self._remote_sim = True
                _save_layout(self.cfg)
        elif seat == "sim" and not self.client_mode and not _belongs_to_this_pc(str(self.cfg.get("serverUrl") or "")):
            self.cfg["serverUrl"] = DEFAULT_ORIGIN
            _save_layout(self.cfg)
        # Chrome-keeper calls SetWindowPos while the UI thread is in Show()
        # and deadlocks the Main. DUs are WinForms, so the keeper is not required.
        threading.Thread(target=self._seat_heartbeat, daemon=True).start()
        threading.Thread(target=self._promote_when_server_up, daemon=True).start()
        threading.Thread(target=self._push_network, daemon=True).start()
        self._load_popout_presets_into_layout()

    def _origin(self) -> str:
        return _normalize_origin(self.cfg.get("serverUrl") or DEFAULT_ORIGIN)

    def _load_popout_presets(self) -> dict:
        default = {
            "vraas": {
                "x": 80,
                "y": 80,
                "width": 520,
                "height": 340,
                "enabled": False,
                "hud_visible": True,
                "host": "127.0.0.1",
                "port": 8765,
                "protocol": "http",
                "path": "/api/live/state",
            }
        }
        try:
            if POPOUT_PRESETS_PATH.is_file():
                raw = json.loads(POPOUT_PRESETS_PATH.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    out = dict(default)
                    for k, v in raw.items():
                        if isinstance(v, dict):
                            out[k] = {**default.get(k, {}), **v}
                    return out
        except Exception:
            pass
        return default

    def _save_popout_presets(self, data: dict) -> None:
        try:
            POPOUT_PRESETS_PATH.parent.mkdir(parents=True, exist_ok=True)
            POPOUT_PRESETS_PATH.write_text(
                json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8"
            )
        except Exception:
            pass

    def _load_popout_presets_into_layout(self) -> None:
        presets = self._load_popout_presets()
        disp = self.cfg.setdefault("displays", {})
        for du, geo in presets.items():
            if du not in DU_TITLES or not isinstance(geo, dict):
                continue
            cur = disp.setdefault(du, {})
            for key in ("x", "y", "width", "height"):
                if key in geo:
                    cur[key] = int(geo[key])
            if geo.get("enabled") and du not in (self.cfg.get("selected") or []):
                pass  # user enables via checkbox; don't auto-select

    def _sync_popout_presets_from_layout(self) -> None:
        presets = self._load_popout_presets()
        disp = self.cfg.get("displays") or {}
        selected = set(self.cfg.get("selected") or [])
        for du in DU_TITLES:
            geo = disp.get(du) if isinstance(disp.get(du), dict) else {}
            slot = dict(presets.get(du) or {})
            if geo:
                slot["x"] = int(geo.get("x", slot.get("x", 80)))
                slot["y"] = int(geo.get("y", slot.get("y", 80)))
                slot["width"] = int(geo.get("width", slot.get("width", 720)))
                slot["height"] = int(geo.get("height", slot.get("height", 720)))
            slot["enabled"] = du in selected
            if "hud_visible" not in slot:
                slot["hud_visible"] = True
            presets[du] = slot
        # Keep vraas defaults present even if never opened.
        presets.setdefault(
            "vraas",
            {
                "x": 80, "y": 80, "width": 520, "height": 340,
                "enabled": False, "hud_visible": True,
                "host": "127.0.0.1", "port": 8765,
                "protocol": "http", "path": "/api/live/state",
            },
        )
        vraas = presets["vraas"]
        vraas.setdefault("host", "127.0.0.1")
        vraas.setdefault("port", 8765)
        vraas.setdefault("protocol", "http")
        vraas.setdefault("path", "/api/live/state")
        if "vraas" in disp and isinstance(disp["vraas"], dict):
            g = disp["vraas"]
            vraas.update(
                {
                    "x": int(g.get("x", 80)),
                    "y": int(g.get("y", 80)),
                    "width": int(g.get("width", 520)),
                    "height": int(g.get("height", 340)),
                    "enabled": "vraas" in selected,
                }
            )
        self._save_popout_presets(presets)

    def get_popout_presets(self):
        return self._load_popout_presets()

    def save_popout_preset(self, du: str, geo: dict | None = None):
        du = str(du or "").lower()
        if du not in DU_TITLES:
            return {"ok": False, "error": "unknown du"}
        presets = self._load_popout_presets()
        slot = dict(presets.get(du) or {})
        src = geo if isinstance(geo, dict) else (self.cfg.get("displays") or {}).get(du) or {}
        for key in ("x", "y", "width", "height"):
            if key in src:
                slot[key] = int(src[key])
        if isinstance(geo, dict) and "hud_visible" in geo:
            slot["hud_visible"] = bool(geo["hud_visible"])
        slot["enabled"] = du in set(self.cfg.get("selected") or [])
        presets[du] = slot
        self._save_popout_presets(presets)
        return {"ok": True, "preset": slot}

    def _ensure_vraas_engine(self) -> None:
        # Held back until a later update. The checkbox must not start it.
        return
        if getattr(self, "_vraas", None) is not None:
            return
        slot = (self._load_popout_presets().get("vraas") or {})
        if not slot.get("enabled"):
            return
        try:
            sys.path.insert(0, str(PROJECT / "tools" / "vraas"))
            from vraas_engine import VraasEngine  # type: ignore

            self._vraas = VraasEngine()
            self._vraas.configure_from_presets(self._load_popout_presets())
            self._vraas.start()
            if not getattr(self, "_vraas_banner", False):
                from nd_banner import start_nd_banners  # type: ignore

                start_nd_banners(self.vraas_status, self._vraas_overlay_enabled)
                self._vraas_banner = True
        except Exception as exc:
            print("VRAAS engine:", exc, flush=True)
            self._vraas = None

    def _vraas_overlay_enabled(self) -> bool:
        slot = (self._load_popout_presets().get("vraas") or {})
        return bool(slot.get("hud_visible", True))

    def vraas_status(self):
        self._ensure_vraas_engine()
        eng = getattr(self, "_vraas", None)
        if eng is None:
            return {"ok": False, "phase": "STANDBY", "message": "engine offline"}
        return eng.status()

    def vraas_test_callout(self):
        self._ensure_vraas_engine()
        eng = getattr(self, "_vraas", None)
        if eng is None:
            return {"ok": False, "error": "engine offline"}
        return eng.test_callout()

    def vraas_set_hud(self, visible: bool = True):
        presets = self._load_popout_presets()
        slot = dict(presets.get("vraas") or {})
        slot["hud_visible"] = bool(visible)
        presets["vraas"] = slot
        self._save_popout_presets(presets)
        return {"ok": True, "hud_visible": bool(visible)}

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
        cfg["popoutPresets"] = self._load_popout_presets()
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

    def dcdu_status(self):
        try:
            raw = urllib.request.urlopen(self._origin() + "/api/dcdu", timeout=1.5).read()
            data = json.loads(raw.decode("utf-8", "replace"))
            return data if isinstance(data, dict) else {"ok": False}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def set_dcdu_network(self, mode: str):
        mode = str(mode or "").lower()
        if mode not in ("vatsim", "ivao"):
            return {"ok": False, "error": "network"}
        try:
            body = json.dumps({"network": mode}).encode("utf-8")
            req = urllib.request.Request(
                self._origin() + "/api/dcdu/network",
                data=body,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            raw = urllib.request.urlopen(req, timeout=1.5).read()
            data = json.loads(raw.decode("utf-8", "replace"))
            return data if isinstance(data, dict) else {"ok": True, "network": mode}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def set_dcdu_logon(self, callsign: str, logon: str, network: str = ""):
        payload = {
            "callsign": str(callsign or ""),
            "logon": str(logon or ""),
        }
        net = str(network or "").lower()
        if net in ("vatsim", "ivao"):
            payload["network"] = net
        try:
            body = json.dumps(payload).encode("utf-8")
            req = urllib.request.Request(
                self._origin() + "/api/dcdu/logon",
                data=body,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            raw = urllib.request.urlopen(req, timeout=1.5).read()
            data = json.loads(raw.decode("utf-8", "replace"))
            return data if isinstance(data, dict) else {"ok": False}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def dcdu_check(self):
        try:
            req = urllib.request.Request(
                self._origin() + "/api/dcdu/check",
                data=b"{}",
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            raw = urllib.request.urlopen(req, timeout=12).read()
            data = json.loads(raw.decode("utf-8", "replace"))
            return data if isinstance(data, dict) else {"ok": False}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def dcdu_test(self, on: bool = True):
        try:
            body = json.dumps({"on": bool(on)}).encode("utf-8")
            req = urllib.request.Request(
                self._origin() + "/api/dcdu/test",
                data=body,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            raw = urllib.request.urlopen(req, timeout=2).read()
            data = json.loads(raw.decode("utf-8", "replace"))
            return data if isinstance(data, dict) else {"ok": False}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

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

    def set_seat(self, role: str, server_url: str | None = None):
        role = str(role or "sim").lower()
        if role not in ("sim", "captain", "fo"):
            role = "sim"
        self.cfg["seat"] = role
        if role == "sim" and not self.client_mode:
            self.cfg["serverUrl"] = DEFAULT_ORIGIN
        elif server_url:
            self.cfg["serverUrl"] = _normalize_origin(str(server_url))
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
        stamp = _package_stamp()
        if _server_up(DEFAULT_ORIGIN) and _running_build(DEFAULT_ORIGIN) == stamp and stamp:
            return {"ok": True, "running": True, "message": "Server läuft"}
        # The port can open a moment before the first reply. An older server
        # answers too, so a matching build is the only reason to leave it.
        if _port_open("127.0.0.1", 8765):
            for _ in range(8):
                time.sleep(0.2)
                if _server_up(DEFAULT_ORIGIN, timeout=0.4) and _running_build(DEFAULT_ORIGIN) == stamp and stamp:
                    return {"ok": True, "running": True, "message": "Server läuft"}
            _stop_other_listener(8765)
            time.sleep(0.4)
        script = TOOLS / "server" / "preview_server.py"
        if not script.is_file():
            return {"ok": False, "running": False, "message": "preview_server.py fehlt"}
        if getattr(sys, "frozen", False):
            _plant_simconnect_dll()
            preview_server = _load_package_server(script)
            threading.Thread(target=preview_server.main, name="fenix-server", daemon=True).start()
            for _ in range(25):
                time.sleep(0.2)
                if _server_up(DEFAULT_ORIGIN, timeout=0.5):
                    return {"ok": True, "running": True, "message": "Server läuft"}
            return {"ok": False, "running": False, "message": "Server startet nicht"}
        flags = subprocess.CREATE_NEW_PROCESS_GROUP | 0x08000000
        log_path = DATA_DIR / "preview_server.log"
        try:
            prev = getattr(self, "_server_log", None)
            if prev is not None:
                prev.close()
            self._server_log = open(log_path, "w", encoding="utf-8", errors="replace")
            hidden = _hidden_subprocess()
            hidden["creationflags"] = flags | hidden["creationflags"]
            proc = subprocess.Popen(
                [sys.executable, "-u", str(script)],
                cwd=str(PROJECT),
                stdout=self._server_log,
                stderr=subprocess.STDOUT,
                **hidden,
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
        """Remember outer size/position. Prefer live window handles so empty titles still work."""
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        wanted = _title_du_map()
        rect = wintypes.RECT()

        def _store(du: str, hwnd: int) -> None:
            if not du or not user32.IsWindow(hwnd) or user32.IsIconic(hwnd):
                return
            if _is_main_hwnd(hwnd):
                return
            user32.GetWindowRect(hwnd, ctypes.byref(rect))
            w = int(rect.right - rect.left)
            h = int(rect.bottom - rect.top)
            if w < 80 or h < 80:
                return
            geo = self.cfg.setdefault("displays", {}).setdefault(du, {})
            geo["x"] = int(rect.left)
            geo["y"] = int(rect.top)
            geo["width"] = w
            geo["height"] = h

        for du, entry in list(self.windows.items()):
            hwnd = None
            if isinstance(entry, dict):
                hwnd = entry.get("hwnd")
            else:
                native = getattr(entry, "native", None)
                if native is not None:
                    try:
                        hwnd = int(native.Handle.ToInt32())
                    except Exception:
                        hwnd = None
            if hwnd:
                _store(du, int(hwnd))

        @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
        def _enum(hwnd, _lparam):
            if not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd):
                return True
            if _is_main_hwnd(int(hwnd)):
                return True
            buf = ctypes.create_unicode_buffer(512)
            user32.GetWindowTextW(hwnd, buf, 512)
            du = wanted.get(buf.value or "")
            if du:
                _store(du, int(hwnd))
            return True

        user32.EnumWindows(_enum, 0)
        self._sync_popout_presets_from_layout()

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
        if server_url:
            url = _normalize_origin(str(server_url))
            remote = not _belongs_to_this_pc(url)
            if seat == "sim" and not self.client_mode and not remote and not getattr(self, "_remote_sim", False):
                self.cfg["serverUrl"] = DEFAULT_ORIGIN
            else:
                self.cfg["serverUrl"] = url
        _save_layout(self.cfg)
        return self.cfg

    def set_show_chrome(self, show: bool, recreate: bool = False):
        return self.set_chrome(show, recreate)

    def set_chrome(self, show: bool, recreate: bool = False):
        """Show or hide display captions without recreating the window."""
        del recreate
        show = _as_bool(show, True)
        self.cfg["showChrome"] = show
        for geo in (self.cfg.get("displays") or {}).values():
            if isinstance(geo, dict):
                geo["frameless"] = not show
        _save_layout(self.cfg)
        threading.Thread(
            target=_apply_display_captions, args=(show,), name="du-caption", daemon=True
        ).start()
        print(f"Titelleiste {'an' if show else 'aus'}", flush=True)
        return {"ok": True, "showChrome": show}

    def _apply_chrome_inplace(self, show: bool) -> None:
        threading.Thread(
            target=_apply_display_captions, args=(bool(show),), name="du-caption", daemon=True
        ).start()

    def _apply_chrome(self, show: bool) -> None:
        self._apply_chrome_inplace(show)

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
        chrome = "1" if bool(self.cfg.get("showChrome", True)) else "0"
        extra = f"du={du}&src={mode}&scale={scale:.3f}&server={origin}&chrome={chrome}&{bust}"
        if du in DU_PATH_OVERRIDES:
            path = DU_PATH_OVERRIDES[du]
            if path.startswith("http://") or path.startswith("https://"):
                return path
            join = "&" if "?" in path else "?"
            return f"{origin}{path}{join}{extra}"
        return f"{origin}/pfd/pfd.html?{extra}"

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
            hidden = _hidden_subprocess()
            hidden["creationflags"] |= getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            proc = subprocess.Popen(
                args,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                **hidden,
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

    def _open_webview_du(self, du: str, url: str, x: int, y: int, w: int, h: int, show_chrome: bool):
        import webview

        self._close_one(du)
        # Stay an overlapped window. WS_POPUP cannot gain a caption later.
        win = webview.create_window(
            DU_TITLES[du],
            url,
            x=x,
            y=y,
            width=w,
            height=h,
            frameless=False,
            transparent=False,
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
                    self._sync_popout_presets_from_layout()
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
        remote = str(self.cfg.get("seat") or "sim") in ("captain", "fo") or not _belongs_to_this_pc(origin)
        # Edge --app paints its own title bar inside the page. Our window can actually drop it.
        use_edge = False
        opened = []
        for du in ids or []:
            du = str(du).lower()
            if du == "vraas":
                self._close_one("vraas")
                continue
            if du not in DU_TITLES:
                continue
            geo = dict(self.cfg.get("displays", {}).get(du) or {})
            x = int(geo.get("x", 60))
            y = int(geo.get("y", 60))
            w = int(geo.get("width", 820 if du in ("dcdu", "dcduf") else 720))
            h = int(geo.get("height", 480 if du in ("dcdu", "dcduf") else 720))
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
            if remote and (already or proc_alive):
                self._close_one(du)
                already = None
                proc_alive = False
            if already or proc_alive:
                if already and isinstance(self.windows.get(du), dict):
                    self.windows[du]["hwnd"] = already
                opened.append(du)
                continue
            geo["frameless"] = not show_chrome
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
                print(f"[du] open webview {du} chrome={show_chrome}", flush=True)
                self._open_webview_du(du, url, x, y, w, h, show_chrome)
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
        if getattr(self, "_chrome_busy", False):
            return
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
        version = "0.2.27"
        try:
            from updater import load_cfg, _publish_installed_version
            version = str(load_cfg().get("currentVersion") or "0.2.27")
            _publish_installed_version(version)
        except Exception:
            pass
        return {"name": "Fenix Display", "version": version}

    def _public_update(self, info: dict) -> dict:
        out = dict(info or {})
        out.pop("assetUrl", None)
        out.pop("assetName", None)
        out.pop("htmlUrl", None)
        return out

    def _ui_lang_lines(self):
        path = Path(__file__).resolve().parent / "ui-lang.txt"
        try:
            return path.read_text(encoding="utf-8").splitlines()
        except Exception:
            return []

    def get_ui_lang(self):
        lines = self._ui_lang_lines()
        if not lines:
            return ""
        text = lines[0].strip().lower()
        return text if text in ("de", "en") else ""

    def get_ui_lang_stamp(self):
        lines = self._ui_lang_lines()
        if len(lines) < 2:
            return ""
        return lines[1].strip()[:40]

    def get_changelog(self):
        try:
            from updater import changelog_view
            return changelog_view()
        except Exception:
            return {"ok": False, "entries": [], "error": "Änderungsprotokoll nicht lesbar."}

    def open_donate(self):
        import webbrowser
        webbrowser.open("https://a320-display.info/spenden")
        return True

    def check_updates(self):
        try:
            from updater import check_latest
            return self._public_update(check_latest())
        except Exception:
            return {"ok": False, "error": "Update nicht erreichbar."}

    def _relaunch_main(self):
        """Start the same program again, with no console, then close this window."""
        self._skip_display_close = True
        if getattr(sys, "frozen", False):
            args = [sys.executable]
            cwd = str(Path(sys.executable).resolve().parent)
        else:
            args = [sys.executable, str(PROJECT / "tools" / "display_launcher.py")]
            cwd = str(PROJECT)
        try:
            _release_frozen_temp()
            # A separate command starts the program after this one lets go of
            # the temporary folder. Inheriting that folder is what raises the warning.
            flags = 0x00000008 | 0x00000200 | 0x01000000 | 0x08000000
            subprocess.Popen(
                "cmd.exe /c ping -n 3 127.0.0.1 >nul & start \"\" " + subprocess.list2cmdline(args),
                cwd=cwd,
                close_fds=True,
                creationflags=flags,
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
            from updater import check_latest, stage_install
            info = check_latest()
            if not info.get("ok"):
                return self._public_update(info)
            if not info.get("newer"):
                return {"ok": True, "message": "up to date", "version": info.get("current")}
            if not info.get("assetUrl"):
                return {"ok": False, "error": "Installation fehlgeschlagen."}
            exe = Path(os.environ.get("LOCALAPPDATA") or "") / "MyOwnA320" / "Fenix Display.exe"
            if not exe.is_file():
                exe = Path(sys.executable)
            staged = stage_install(str(info["assetUrl"]), str(exe), info.get("latest"))
            if not staged.get("ok"):
                return self._public_update(staged)
            flags = 0x08000000 | 0x00000008 | 0x00000200
            subprocess.Popen(
                [
                    "powershell", "-NoProfile", "-WindowStyle", "Hidden",
                    "-ExecutionPolicy", "Bypass", "-File", str(staged["script"]),
                ],
                close_fds=True,
                creationflags=flags,
            )
            self._skip_display_close = False
            try:
                self.close_displays()
            except Exception:
                pass
            win = getattr(self, "_main", None)
            if win is not None:
                try:
                    win.destroy()
                except Exception:
                    pass
            return {"ok": True, "installing": True, "version": info.get("latest")}
        except Exception:
            return {"ok": False, "error": "Installation fehlgeschlagen."}

    def _spawn_install_window(self, url: str, version: str) -> None:
        if getattr(sys, "frozen", False):
            args = [sys.executable, "--install-update", url, version]
            cwd = str(Path(sys.executable).resolve().parent)
        else:
            args = [
                sys.executable,
                str(PROJECT / "tools" / "launcher" / "fenix_display_exe.py"),
                "--install-update",
                url,
                version,
            ]
            cwd = str(PROJECT)
        flags = 0x00000008 | 0x00000200 | 0x01000000 | 0x08000000
        subprocess.Popen(args, cwd=cwd, close_fds=True, creationflags=flags)


def _plant_simconnect_dll() -> None:
    """The frozen program looks for SimConnect.dll beside its extracted SimConnect.py."""
    mei = getattr(sys, "_MEIPASS", None)
    if not mei:
        return
    dest = Path(mei) / "SimConnect" / "SimConnect.dll"
    if dest.is_file():
        return
    local = os.environ.get("LOCALAPPDATA") or ""
    candidates = [
        Path(local) / "MyOwnA320" / "package" / "tools" / "server" / "SimConnect.dll" if local else None,
        Path(r"C:\MSFS 2024 SDK\SimConnect SDK\lib\SimConnect.dll"),
        Path(r"C:\MSFS SDK\SimConnect SDK\lib\SimConnect.dll"),
    ]
    src = next((p for p in candidates if p is not None and p.is_file()), None)
    if src is None:
        return
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dest)
    except Exception:
        pass


def _expose_webview_dlls() -> None:
    """The frozen program stores WebView2 under webview/lib. The loader looks beside the extract root."""
    mei = getattr(sys, "_MEIPASS", None)
    if not mei:
        return
    lib = Path(mei) / "webview" / "lib"
    if not lib.is_dir():
        return
    for name in (
        "Microsoft.Web.WebView2.Core.dll",
        "Microsoft.Web.WebView2.WinForms.dll",
        "WebBrowserInterop.x64.dll",
        "WebBrowserInterop.x86.dll",
    ):
        src = lib / name
        dest = Path(mei) / name
        if src.is_file() and not dest.exists():
            try:
                shutil.copy2(src, dest)
            except Exception:
                pass


def main():
    if "--chrome-keeper" in sys.argv:
        _chrome_keeper_loop()
        return
    _plant_simconnect_dll()
    _expose_webview_dlls()
    try:
        import faulthandler
        _crash_log = open(
            Path(os.environ.get("LOCALAPPDATA", ".")) / "MyOwnA320" / "main_crash.log",
            "a",
            encoding="utf-8",
        )
        _crash_log.write("\n--- main start ---\n")
        _crash_log.flush()
        faulthandler.enable(file=_crash_log, all_threads=True)
    except Exception:
        _crash_log = None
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
    _rename_shortcuts()
    api = LauncherApi(
        client_mode=client_mode,
        server_override=args.server,
        force_webview=bool(args.webview),
    )
    cfg = api.cfg
    origin = api._origin()

    if client_mode or getattr(api, "_remote_sim", False):
        print(f"CLIENT-Modus -> {origin}")
        if not _server_up(origin):
            print(f"WARNUNG: Host {origin} nicht erreichbar. Firewall / IP prüfen.")
    else:
        threading.Thread(target=api.start_server, name="boot-server", daemon=True).start()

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
        height=640,
        x=20,
        y=20,
        frameless=False,
        transparent=False,
        resizable=True,
        on_top=False,
        background_color="#0c1018",
    )
    api._main = main_win

    def _mark_main():
        native = getattr(main_win, "native", None)
        if native is None:
            return
        try:
            try:
                hwnd = int(native.Handle.ToInt64())
            except Exception:
                hwnd = int(native.Handle.ToInt32())
            _register_main_hwnd(hwnd)
            _set_window_icon(hwnd)
            native.Show()
            threading.Timer(0.4, lambda: _set_window_icon(hwnd)).start()
            threading.Timer(1.2, lambda: _set_window_icon(hwnd)).start()
        except Exception:
            pass

    try:
        main_win.events.shown += _mark_main
    except Exception:
        pass

    def _autostart():
        log_path = Path(os.environ.get("LOCALAPPDATA", "")) / "MyOwnA320" / "autostart.log"
        def _log(msg: str) -> None:
            try:
                log_path.parent.mkdir(parents=True, exist_ok=True)
                with open(log_path, "a", encoding="utf-8") as fh:
                    fh.write(msg + "\n")
            except Exception:
                pass
            print(msg, flush=True)

        if not cfg.get("autoStart"):
            _log("autostart skipped: autoStart false")
            return
        ids = [
            str(x).lower()
            for x in (cfg.get("selected") or [])
            if str(x).lower() in DU_TITLES and str(x).lower() != "vraas"
        ]
        try:
            api._close_one("vraas")
        except Exception:
            pass
        _log(f"autostart queue {ids} showChrome={cfg.get('showChrome')}")

        # One DU at a time, after the Main is up. Never block startup on a DU.
        def _open_one(remaining: list[str]) -> None:
            if not remaining:
                _log("autostart done")
                if not api.cfg.get("showChrome", True):
                    def _once():
                        time.sleep(0.4)
                        _apply_display_captions(False)

                    threading.Thread(target=_once, daemon=True).start()
                return
            du = remaining[0]
            try:
                _log(f"autostart open {du}")
                api.open_displays([du], api.cfg.get("liveMode"))
                _log(f"autostart ok {du}")
            except Exception as exc:
                _log(f"autostart fail {du}: {exc!r}")
            threading.Timer(0.35, lambda: _open_one(remaining[1:])).start()

        _open_one(ids)

    def _on_closed():
        api._closing = True
        try:
            api.close_displays()
        except Exception:
            pass

    try:
        main_win.events.loaded += lambda: threading.Timer(1.2, _autostart).start()
    except Exception:
        threading.Timer(1.0, _autostart).start()
    try:
        main_win.events.closed += _on_closed
    except Exception:
        pass

    os.environ.setdefault(
        "WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS",
        "--enable-gpu-rasterization --ignore-gpu-blocklist --disable-http-cache --disable-features=CalculateNativeWinOcclusion",
    )
    try:
        try:
            webview.start(debug=False, gui="edgechromium", private_mode=True)
        except TypeError:
            webview.start(debug=False)
        except Exception as exc:
            try:
                if _crash_log:
                    _crash_log.write(f"webview.start error: {exc!r}\n")
                    _crash_log.flush()
            except Exception:
                pass
            webview.start(debug=False, private_mode=True)
    finally:
        api._closing = True
        try:
            api.close_displays()
        except Exception:
            pass
        _release_frozen_temp()


if __name__ == "__main__":
    main()
